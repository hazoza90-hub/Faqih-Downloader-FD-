"""
Thread-safe SQLite persistent virtual queue store for massive batch downloads (3,000 - 50,000+ items).
"""
import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Set

from ..config import get_config_dir
from .batch_manifest import _norm_dedup_key

_VALID_STATUSES = ("pending", "active", "completed", "failed", "skipped", "cancelled")


class BatchQueueStore:
    """SQLite WAL-backed persistent queue store with fast bulk insert and indexed pagination."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or os.path.join(get_config_dir(), "batch_queue.db")
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS batch_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_id TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL,
                    destination_path TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    relative_folder TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    error_msg TEXT NOT NULL DEFAULT '',
                    bytes_downloaded INTEGER NOT NULL DEFAULT 0,
                    total_bytes INTEGER NOT NULL DEFAULT 0,
                    headers_json TEXT NOT NULL DEFAULT '{}',
                    max_conn INTEGER NOT NULL DEFAULT 8,
                    bytes_limit REAL NOT NULL DEFAULT 0.0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_batch_items_status_id ON batch_items (status, id)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_batch_items_batch_id ON batch_items (batch_id)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_batch_items_dest ON batch_items (destination_path)")
            self._conn.commit()

    def _row_to_dict(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        try:
            d["headers"] = json.loads(d.get("headers_json") or "{}")
        except Exception:
            d["headers"] = {}
        return d

    def enqueue_many(
        self,
        items: Iterable[Any],
        batch_id: str = "",
        max_conn: int = 8,
        bytes_limit: float = 0.0,
    ) -> int:
        """Inserts a batch of items in a single SQLite transaction."""
        now = time.time()
        rows = []
        for it in items:
            if isinstance(it, dict):
                url = str(it.get("url") or "")
                dest = str(it.get("destination_path") or "")
                fn = str(it.get("filename") or os.path.basename(dest))
                rel = str(it.get("relative_folder") or "")
                hdrs = it.get("headers") if isinstance(it.get("headers"), dict) else {}
                total_b = int(it.get("expected_size") or it.get("total_bytes") or 0)
                ic = int(it.get("max_conn") or max_conn)
                il = float(it.get("bytes_limit") if it.get("bytes_limit") is not None else bytes_limit)
            else:
                url = str(getattr(it, "url", ""))
                dest = str(getattr(it, "destination_path", ""))
                fn = str(getattr(it, "filename", "") or os.path.basename(dest))
                rel = str(getattr(it, "relative_folder", ""))
                hdrs = getattr(it, "headers", None) or {}
                total_b = int(getattr(it, "expected_size", 0) or 0)
                ic = int(max_conn)
                il = float(bytes_limit)
            if not url or not dest:
                continue
            rows.append((
                str(batch_id or ""),
                url,
                dest,
                fn,
                rel,
                "pending",
                "",
                0,
                max(0, total_b),
                json.dumps(hdrs, ensure_ascii=False) if hdrs else "{}",
                max(1, min(32, ic)),
                max(0.0, il),
                now,
                now,
            ))

        if not rows:
            return 0

        with self._lock:
            with self._conn:
                self._conn.executemany(
                    """
                    INSERT INTO batch_items (
                        batch_id, url, destination_path, filename, relative_folder,
                        status, error_msg, bytes_downloaded, total_bytes,
                        headers_json, max_conn, bytes_limit, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
        return len(rows)

    def claim_next_pending(self, limit: int = 1) -> List[Dict[str, Any]]:
        """Atomically claims up to `limit` pending items and marks them `active`."""
        lim = max(1, int(limit))
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM batch_items WHERE status = 'pending' ORDER BY id ASC LIMIT ?",
                (lim,),
            )
            picked = cur.fetchall()
            if not picked:
                return []
            ids = [int(r["id"]) for r in picked]
            placeholders = ",".join("?" for _ in ids)
            with self._conn:
                self._conn.execute(
                    f"UPDATE batch_items SET status = 'active', updated_at = ? WHERE id IN ({placeholders})",
                    [now, *ids],
                )
            items = [self._row_to_dict(r) for r in picked]
            for it in items:
                it["status"] = "active"
                it["updated_at"] = now
            return items

    def update_status(
        self,
        item_id: int,
        status: str,
        error_msg: str = "",
        bytes_downloaded: Optional[int] = None,
        total_bytes: Optional[int] = None,
    ) -> bool:
        """Updates an item's status, optional error message, and optional byte counters."""
        st = status if status in _VALID_STATUSES else "failed"
        now = time.time()
        sets = ["status = ?", "error_msg = ?", "updated_at = ?"]
        params: List[Any] = [st, str(error_msg or ""), now]
        if bytes_downloaded is not None:
            sets.append("bytes_downloaded = ?")
            params.append(max(0, int(bytes_downloaded)))
        if total_bytes is not None:
            sets.append("total_bytes = ?")
            params.append(max(0, int(total_bytes)))
        params.append(int(item_id))

        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    f"UPDATE batch_items SET {', '.join(sets)} WHERE id = ?",
                    params,
                )
                return cur.rowcount > 0

    def get_page(
        self,
        offset: int = 0,
        limit: int = 25,
        status_filter: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Returns a paginated slice of queue items ordered by active/id."""
        off = max(0, int(offset))
        lim = max(1, int(limit))
        flt = (status_filter or "").strip().lower()
        with self._lock:
            if flt and flt != "all":
                cur = self._conn.execute(
                    "SELECT * FROM batch_items WHERE status = ? ORDER BY id ASC LIMIT ? OFFSET ?",
                    (flt, lim, off),
                )
            else:
                cur = self._conn.execute(
                    "SELECT * FROM batch_items ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, id ASC LIMIT ? OFFSET ?",
                    (lim, off),
                )
            return [self._row_to_dict(r) for r in cur.fetchall()]

    def get_count(self, status_filter: Optional[str] = None) -> int:
        """Returns item count matching optional status filter."""
        flt = (status_filter or "").strip().lower()
        with self._lock:
            if flt and flt != "all":
                row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM batch_items WHERE status = ?", (flt,)
                ).fetchone()
            else:
                row = self._conn.execute("SELECT COUNT(*) AS cnt FROM batch_items").fetchone()
            return int(row["cnt"]) if row else 0

    def get_stats(self) -> Dict[str, int]:
        """Returns aggregate queue counts and byte totals via a single grouped SQL query."""
        stats = {
            "total": 0,
            "pending": 0,
            "active": 0,
            "completed": 0,
            "failed": 0,
            "skipped": 0,
            "cancelled": 0,
            "total_bytes": 0,
            "downloaded_bytes": 0,
        }
        with self._lock:
            cur = self._conn.execute(
                """
                SELECT status, COUNT(*) AS cnt,
                       COALESCE(SUM(total_bytes), 0) AS tb,
                       COALESCE(SUM(bytes_downloaded), 0) AS db
                FROM batch_items
                GROUP BY status
                """
            )
            for row in cur.fetchall():
                cnt = int(row["cnt"])
                st = str(row["status"])
                stats["total"] += cnt
                stats["total_bytes"] += int(row["tb"])
                stats["downloaded_bytes"] += int(row["db"])
                if st in stats:
                    stats[st] += cnt
        return stats

    def requeue_interrupted_active(self) -> int:
        """Resets any crashed/interrupted `active` items back to `pending`."""
        now = time.time()
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE batch_items SET status = 'pending', updated_at = ? WHERE status = 'active'",
                    (now,),
                )
                return cur.rowcount

    def retry_failed(self) -> int:
        """Resets all `failed` items back to `pending` and clears their error messages."""
        now = time.time()
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE batch_items SET status = 'pending', error_msg = '', updated_at = ? WHERE status = 'failed'",
                    (now,),
                )
                return cur.rowcount

    def clear_completed(self) -> int:
        """Removes completed (and skipped/cancelled) rows from the persistent queue."""
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM batch_items WHERE status IN ('completed', 'skipped', 'cancelled')"
                )
                return cur.rowcount

    def cancel_pending(self) -> int:
        """Marks all pending items as cancelled."""
        now = time.time()
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE batch_items SET status = 'cancelled', updated_at = ? WHERE status = 'pending'",
                    (now,),
                )
                return cur.rowcount

    def get_reserved_paths(self) -> Set[str]:
        """Returns normalized destination paths already queued (`pending` or `active`)."""
        with self._lock:
            cur = self._conn.execute(
                "SELECT destination_path FROM batch_items WHERE status IN ('pending', 'active')"
            )
            return {_norm_dedup_key(r["destination_path"]) for r in cur.fetchall()}

    def close(self) -> None:
        """Closes the underlying SQLite connection safely."""
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass
