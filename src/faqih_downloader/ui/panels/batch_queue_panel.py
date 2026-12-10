"""
Virtualized / Paginated Batch Queue Panel and headless view model.
Never instantiates more than PAGE_SIZE (25) visible row entries regardless of queue size.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

try:
    import tkinter as tk
    from tkinter import ttk
except Exception:
    tk = None  # type: ignore
    ttk = None  # type: ignore

from faqih_downloader.core.batch_queue_store import BatchQueueStore

BATCH_PAGE_SIZE = 25


def _fmt_bytes(num: int) -> str:
    val = max(0, int(num or 0))
    if val >= 1024 ** 3:
        return f"{val / (1024 ** 3):.2f} GB"
    if val >= 1024 ** 2:
        return f"{val / (1024 ** 2):.1f} MB"
    if val >= 1024:
        return f"{val / 1024:.1f} KB"
    return f"{val} B"


class VirtualizedBatchQueueView:
    """Headless pagination & filter controller bounding rendered items to <= page_size."""

    def __init__(self, store: BatchQueueStore, page_size: int = BATCH_PAGE_SIZE) -> None:
        self.store = store
        self.page_size = max(1, min(30, int(page_size)))
        self.page = 0
        self.status_filter = "all"

    def set_filter(self, status_filter: str) -> None:
        self.status_filter = (status_filter or "all").strip().lower()
        self.page = 0

    def next_page(self) -> int:
        total = self.store.get_count(self.status_filter)
        max_page = max(0, math.ceil(total / self.page_size) - 1)
        if self.page < max_page:
            self.page += 1
        return self.page

    def prev_page(self) -> int:
        if self.page > 0:
            self.page -= 1
        return self.page

    def get_snapshot(self) -> Dict[str, Any]:
        stats = self.store.get_stats()
        total_filtered = self.store.get_count(self.status_filter)
        total_pages = max(1, math.ceil(total_filtered / self.page_size))
        if self.page >= total_pages:
            self.page = total_pages - 1
        offset = self.page * self.page_size
        items: List[Dict[str, Any]] = self.store.get_page(
            offset=offset, limit=self.page_size, status_filter=self.status_filter
        )
        return {
            "items": items[: self.page_size],
            "page": self.page,
            "total_pages": total_pages,
            "total_filtered": total_filtered,
            "stats": stats,
            "visible_count": min(len(items), self.page_size),
        }


class BatchQueuePanelMixin:
    """Compact virtualized Tkinter panel showing aggregate batch stats and paginated items."""

    def _build_batch_queue_panel(self, parent: Any) -> None:
        if tk is None or ttk is None:
            return
        host = tk.Frame(parent, bg="#0b0e14", padx=10, pady=2)
        self.batch_queue_host = host

        card = tk.Frame(
            host,
            bg="#111827",
            padx=10,
            pady=6,
            highlightbackground="#1e293b",
            highlightthickness=1,
        )
        card.pack(fill=tk.X)

        top = tk.Frame(card, bg="#111827")
        top.pack(fill=tk.X, pady=(0, 4))

        self.lbl_batch_stats = tk.Label(
            top,
            text="Batch Queue: 0 items",
            font=("Segoe UI", 9, "bold"),
            bg="#111827",
            fg="#38bdf8",
        )
        self.lbl_batch_stats.pack(side=tk.LEFT)

        btn_cfg = dict(font=("Segoe UI", 8, "bold"), relief="flat", bd=0, padx=8, pady=2, cursor="hand2")
        self.btn_batch_stop = tk.Button(
            top, text="■ Stop", bg="#7f1d1d", fg="#fecaca",
            command=lambda: self.stop_batch_queue() if hasattr(self, "stop_batch_queue") else None,
            **btn_cfg,
        )
        self.btn_batch_stop.pack(side=tk.RIGHT, padx=(4, 0))

        self.btn_batch_clear = tk.Button(
            top, text="Clear Done", bg="#1e293b", fg="#cbd5e1",
            command=lambda: self.clear_completed_batch_items() if hasattr(self, "clear_completed_batch_items") else None,
            **btn_cfg,
        )
        self.btn_batch_clear.pack(side=tk.RIGHT, padx=(4, 0))

        self.btn_batch_retry = tk.Button(
            top, text="↻ Retry Failed", bg="#1e293b", fg="#fbbf24",
            command=lambda: self.retry_failed_batch_items() if hasattr(self, "retry_failed_batch_items") else None,
            **btn_cfg,
        )
        self.btn_batch_retry.pack(side=tk.RIGHT, padx=(4, 0))

        self.btn_batch_pause = tk.Button(
            top, text="⏸ Pause Batch", bg="#1e293b", fg="#f8fafc",
            command=lambda: self.toggle_pause_batch_queue() if hasattr(self, "toggle_pause_batch_queue") else None,
            **btn_cfg,
        )
        self.btn_batch_pause.pack(side=tk.RIGHT, padx=(4, 0))

        self.batch_filter_var = tk.StringVar(value="all")
        cb_filter = ttk.Combobox(
            top,
            textvariable=self.batch_filter_var,
            values=("all", "pending", "active", "completed", "failed"),
            width=10,
            state="readonly",
        )
        cb_filter.pack(side=tk.RIGHT, padx=(8, 6))
        cb_filter.bind("<<ComboboxSelected>>", self._on_batch_filter_changed)

        cols = ("idx", "status", "folder", "file", "detail")
        self.tree_batch_queue = ttk.Treeview(card, columns=cols, show="headings", height=5)
        for cid, heading, w in (
            ("idx", "#", 48),
            ("status", "Status", 86),
            ("folder", "Folder", 160),
            ("file", "File", 260),
            ("detail", "Size / Error", 200),
        ):
            self.tree_batch_queue.heading(cid, text=heading)
            self.tree_batch_queue.column(cid, width=w, anchor="w")
        self.tree_batch_queue.pack(fill=tk.X)

        pager = tk.Frame(card, bg="#111827")
        pager.pack(fill=tk.X, pady=(4, 0))

        self.btn_batch_prev = tk.Button(
            pager, text="◀ Prev", bg="#1e293b", fg="#cbd5e1", command=self._batch_prev_page, **btn_cfg
        )
        self.btn_batch_prev.pack(side=tk.LEFT)
        self.lbl_batch_page = tk.Label(
            pager, text="Page 1 / 1", font=("Segoe UI", 8), bg="#111827", fg="#94a3b8"
        )
        self.lbl_batch_page.pack(side=tk.LEFT, padx=8)
        self.btn_batch_next = tk.Button(
            pager, text="Next ▶", bg="#1e293b", fg="#cbd5e1", command=self._batch_next_page, **btn_cfg
        )
        self.btn_batch_next.pack(side=tk.LEFT)
        # Hidden until batch items are present
        host.pack_forget()

    def _on_batch_filter_changed(self, _event=None) -> None:
        view = getattr(self, "batch_queue_view", None)
        if view and hasattr(self, "batch_filter_var"):
            view.set_filter(self.batch_filter_var.get())
            self.refresh_batch_queue_panel()

    def _batch_prev_page(self) -> None:
        view = getattr(self, "batch_queue_view", None)
        if view:
            view.prev_page()
            self.refresh_batch_queue_panel()

    def _batch_next_page(self) -> None:
        view = getattr(self, "batch_queue_view", None)
        if view:
            view.next_page()
            self.refresh_batch_queue_panel()

    def refresh_batch_queue_panel(self) -> None:
        """Re-renders only the current page (<= 25 rows) and aggregate batch statistics."""
        view = getattr(self, "batch_queue_view", None)
        host = getattr(self, "batch_queue_host", None)
        if view is None:
            return
        snap = view.get_snapshot()
        stats = snap["stats"]
        if host is not None and host.winfo_exists():
            if stats["total"] <= 0:
                host.pack_forget()
                return
            if not host.winfo_manager():
                kanban = getattr(self, "kanban_container", None)
                if kanban is not None and kanban.winfo_exists():
                    host.pack(fill=tk.X, before=kanban)
                else:
                    host.pack(fill=tk.X)

        remaining = stats["pending"] + stats["active"]
        if hasattr(self, "lbl_batch_stats") and self.lbl_batch_stats.winfo_exists():
            self.lbl_batch_stats.configure(
                text=(
                    f"Batch: {stats['completed']}/{stats['total']} Done | "
                    f"{remaining} Remaining | {stats['failed']} Failed | "
                    f"{_fmt_bytes(stats['downloaded_bytes'])} / {_fmt_bytes(stats['total_bytes'])}"
                )
            )
        if hasattr(self, "lbl_batch_page") and self.lbl_batch_page.winfo_exists():
            self.lbl_batch_page.configure(
                text=f"Page {snap['page'] + 1} / {snap['total_pages']} ({snap['total_filtered']:,} items)"
            )
        if hasattr(self, "btn_batch_pause") and self.btn_batch_pause.winfo_exists():
            runner = getattr(self, "batch_queue_runner", None)
            is_running = bool(runner and getattr(runner, "is_running", False))
            paused = bool(runner and getattr(runner, "is_paused", False))
            if is_running and not paused:
                btn_txt = "⏸ Pause Batch"
            elif paused:
                btn_txt = "▶ Resume Batch"
            elif not is_running and remaining > 0:
                btn_txt = "▶ Start Batch"
            else:
                btn_txt = "▶ Resume Batch"
            self.btn_batch_pause.configure(text=btn_txt)

        tree = getattr(self, "tree_batch_queue", None)
        if tree is not None and tree.winfo_exists():
            for child in tree.get_children():
                tree.delete(child)
            for row in snap["items"][:BATCH_PAGE_SIZE]:
                err = row.get("error_msg") or ""
                tb = int(row.get("total_bytes") or 0)
                db = int(row.get("bytes_downloaded") or 0)
                detail = err[:60] if err else (f"{_fmt_bytes(db)} / {_fmt_bytes(tb)}" if tb > 0 else _fmt_bytes(db))
                tree.insert(
                    "",
                    tk.END,
                    values=(
                        row["id"],
                        str(row["status"]).upper(),
                        row.get("relative_folder") or ".",
                        row.get("filename") or "",
                        detail,
                    ),
                )
