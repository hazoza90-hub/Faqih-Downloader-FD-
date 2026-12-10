"""
Background runner pumping items from BatchQueueStore through TurboDownloadEngine
with lazy directory creation and shared per-host throttling.
"""
import os
import threading
import time
from typing import Any, Callable, Dict, Optional

from .batch_queue_store import BatchQueueStore
from .engine import TurboDownloadEngine
from .engine_parts import GLOBAL_HOST_THROTTLE, HostThrottleRegistry, extract_host, wait_for_host_cooldown


class BatchQueueRunner:
    """Headless-testable background worker pumping persistent BatchQueueStore items."""

    def __init__(
        self,
        store: BatchQueueStore,
        max_concurrent: int = 1,
        throttle_registry: Optional[HostThrottleRegistry] = None,
        engine_factory: Optional[Callable[..., Any]] = None,
        on_item_start: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_item_progress: Optional[Callable[[Dict[str, Any], int, int, float, str, int], None]] = None,
        on_item_complete: Optional[Callable[[Dict[str, Any], str, int, float], None]] = None,
        on_item_error: Optional[Callable[[Dict[str, Any], str], None]] = None,
        on_state_change: Optional[Callable[[], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.store = store
        self.max_concurrent = max(1, min(8, int(max_concurrent)))
        self.throttle_registry = throttle_registry if throttle_registry is not None else GLOBAL_HOST_THROTTLE
        self.engine_factory = engine_factory or TurboDownloadEngine
        self.on_item_start = on_item_start
        self.on_item_progress = on_item_progress
        self.on_item_complete = on_item_complete
        self.on_item_error = on_item_error
        self.on_state_change = on_state_change
        self.on_log = on_log

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._idle_event = threading.Event()
        self._idle_event.set()
        self._preserving_shutdown = False

        self.is_running = False
        self.is_paused = False
        self._pump_thread: Optional[threading.Thread] = None
        self._active_engines: Dict[int, Any] = {}
        self._worker_threads: Dict[int, threading.Thread] = {}

    def _log(self, msg: str) -> None:
        if self.on_log:
            try:
                self.on_log(msg)
            except Exception:
                pass

    def _notify_state(self) -> None:
        if self.on_state_change:
            try:
                self.on_state_change()
            except Exception:
                pass

    def start(self) -> None:
        """Starts pumping pending queue items in a background thread."""
        with self._lock:
            if self.is_running:
                if self.is_paused:
                    self.resume()
                return
            self._preserving_shutdown = False
            self._stop_event.clear()
            self._pause_event.clear()
            self.is_paused = False
            self.is_running = True
            self._idle_event.clear()
            self._pump_thread = threading.Thread(target=self._pump_loop, daemon=True)
            self._pump_thread.start()
        self._notify_state()

    def pause(self) -> None:
        """Pauses queue dispatching and pauses currently active engines."""
        with self._lock:
            if not self.is_running or self.is_paused:
                return
            self.is_paused = True
            self._pause_event.set()
            engines = list(self._active_engines.values())
        for eng in engines:
            try:
                eng.pause()
            except Exception:
                pass
        self._notify_state()

    def resume(self) -> None:
        """Resumes queue dispatching and paused engines."""
        with self._lock:
            if not self.is_paused:
                return
            self.is_paused = False
            self._pause_event.clear()
            engines = list(self._active_engines.values())
        for eng in engines:
            try:
                eng.resume()
            except Exception:
                pass
        self._notify_state()

    def stop(self) -> None:
        """Stops active batch items and marks remaining pending items cancelled."""
        with self._lock:
            self._preserving_shutdown = False
            self._stop_event.set()
            self._pause_event.clear()
            self.is_running = False
            self.is_paused = False
            engines = list(self._active_engines.values())
        for eng in engines:
            try:
                eng.cancel()
            except Exception:
                pass
        self.store.cancel_pending()
        self._notify_state()

    def shutdown_preserve_state(self) -> None:
        """Gracefully saves partial chunks and re-queues active items for restart survival."""
        with self._lock:
            self._preserving_shutdown = True
            self._stop_event.set()
            self._pause_event.clear()
            self.is_running = False
            self.is_paused = False
            engines = list(self._active_engines.values())
            threads = list(self._worker_threads.values())
        for eng in engines:
            try:
                if hasattr(eng, "stop_preserve_parts"):
                    eng.stop_preserve_parts()
                elif hasattr(eng, "safe_shutdown"):
                    eng.safe_shutdown()
                else:
                    eng.cancel()
            except Exception:
                pass
        for t in threads:
            if t.is_alive() and t != threading.current_thread():
                t.join(timeout=1.5)
        self.store.requeue_interrupted_active()
        self._idle_event.set()

    def wait_until_idle(self, timeout: Optional[float] = None) -> bool:
        """Blocks until the batch runner finishes all queued items or stops."""
        return self._idle_event.wait(timeout=timeout)

    def _pump_loop(self) -> None:
        try:
            while self.is_running and not self._stop_event.is_set():
                with self._lock:
                    done_ids = [iid for iid, t in self._worker_threads.items() if not t.is_alive()]
                    for iid in done_ids:
                        self._worker_threads.pop(iid, None)
                    active_slots = len(self._worker_threads)

                if self.is_paused:
                    time.sleep(0.08)
                    continue

                avail = max(0, self.max_concurrent - active_slots)
                if avail > 0:
                    claimed = self.store.claim_next_pending(limit=avail)
                    if claimed:
                        for item in claimed:
                            iid = int(item["id"])
                            t = threading.Thread(target=self._run_item, args=(item,), daemon=True)
                            with self._lock:
                                self._worker_threads[iid] = t
                            t.start()
                        self._notify_state()
                    elif active_slots == 0:
                        break
                time.sleep(0.04)

            with self._lock:
                remaining = list(self._worker_threads.values())
            for t in remaining:
                if t.is_alive() and t != threading.current_thread():
                    t.join(timeout=3.0)
        finally:
            with self._lock:
                self.is_running = False
                self._worker_threads.clear()
            self._idle_event.set()
            self._notify_state()

    def _run_item(self, item: Dict[str, Any]) -> None:
        item_id = int(item["id"])
        url = str(item["url"])
        dest = str(item["destination_path"])
        host = extract_host(url)

        if host and self.throttle_registry.remaining_cooldown(host) > 0.0:
            if not wait_for_host_cooldown(
                self.throttle_registry,
                host,
                lambda: self._stop_event.is_set() or not self.is_running,
                lambda: self.is_paused or self._pause_event.is_set(),
            ):
                if self._preserving_shutdown:
                    self.store.update_status(item_id, "pending")
                else:
                    self.store.update_status(item_id, "cancelled")
                return

        try:
            parent = os.path.dirname(os.path.abspath(dest))
            if parent:
                os.makedirs(parent, exist_ok=True)
        except Exception as dir_err:
            self.store.update_status(item_id, "failed", error_msg=str(dir_err))
            if self.on_item_error:
                try:
                    self.on_item_error(item, str(dir_err))
                except Exception:
                    pass
            self._notify_state()
            return

        if self.on_item_start:
            try:
                self.on_item_start(item)
            except Exception:
                pass

        done_evt = threading.Event()
        outcome: Dict[str, Any] = {"ok": False, "path": dest, "total": int(item.get("total_bytes") or 0), "elapsed": 0.0, "err": ""}
        last_db_sync = {"ts": 0.0}

        def _on_prog(dl: int, tot: int, spd: float, eta: str, act: int):
            now_m = time.monotonic()
            if (now_m - last_db_sync["ts"]) >= 0.5:
                last_db_sync["ts"] = now_m
                try:
                    self.store.update_status(item_id, "active", bytes_downloaded=dl, total_bytes=tot or None)
                    self._notify_state()
                except Exception:
                    pass
            if self.on_item_progress:
                try:
                    self.on_item_progress(item, dl, tot, spd, eta, act)
                except Exception:
                    pass

        def _on_done(path: str, total_b: int, elapsed: float):
            outcome["ok"] = True
            outcome["path"] = path
            outcome["total"] = int(total_b or 0)
            outcome["elapsed"] = float(elapsed or 0.0)
            done_evt.set()

        def _on_err(err_msg: str):
            outcome["ok"] = False
            outcome["err"] = str(err_msg or "Download error")
            done_evt.set()

        while self.is_paused and not self._stop_event.is_set():
            time.sleep(0.05)
        if self._stop_event.is_set():
            self.store.update_status(item_id, "pending" if self._preserving_shutdown else "cancelled")
            self._notify_state()
            return

        try:
            eng = self.engine_factory(
                url=url,
                destination_path=dest,
                max_connections=int(item.get("max_conn") or 8),
                rate_limit_bytes_per_sec=float(item.get("bytes_limit") or 0.0),
                headers=item.get("headers") or None,
                throttle_registry=self.throttle_registry,
                on_progress=_on_prog,
                on_log=self.on_log,
                on_complete=_on_done,
                on_error=_on_err,
            )
            with self._lock:
                self._active_engines[item_id] = eng
            eng.start()
            if self.is_paused and not self._stop_event.is_set():
                eng.pause()
            while not done_evt.wait(timeout=0.1):
                if self._stop_event.is_set():
                    break
        except Exception as exc:
            outcome["ok"] = False
            outcome["err"] = str(exc)
        finally:
            with self._lock:
                self._active_engines.pop(item_id, None)

        if self._preserving_shutdown:
            self.store.update_status(item_id, "pending")
            return
        if self._stop_event.is_set() and not outcome["ok"]:
            self.store.update_status(item_id, "cancelled")
            self._notify_state()
            return

        if outcome["ok"]:
            tot = int(outcome["total"] or 0)
            if tot <= 0 and os.path.isfile(outcome["path"]):
                try:
                    tot = os.path.getsize(outcome["path"])
                except Exception:
                    pass
            self.store.update_status(item_id, "completed", bytes_downloaded=tot, total_bytes=tot)
            if self.on_item_complete:
                try:
                    self.on_item_complete(item, outcome["path"], tot, outcome["elapsed"])
                except Exception:
                    pass
        else:
            err_msg = outcome["err"] or "Download failed"
            self.store.update_status(item_id, "failed", error_msg=err_msg)
            self._log(f"[BATCH ERROR] {item.get('filename')}: {err_msg}")
            if self.on_item_error:
                try:
                    self.on_item_error(item, err_msg)
                except Exception:
                    pass
        self._notify_state()
