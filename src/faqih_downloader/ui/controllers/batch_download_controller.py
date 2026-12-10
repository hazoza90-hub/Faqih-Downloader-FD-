"""
Batch, manifest import, and multiple download candidates controller mixin for Smart Download (SD).
"""
import os
import threading
import uuid
from typing import Any, Dict, List, Optional

try:
    from tkinter import filedialog
except Exception:
    filedialog = None  # type: ignore

from faqih_downloader.config import get_base_downloads_dir
from faqih_downloader.core.batch_manifest import deduplicate_destination_path, parse_manifest_file
from faqih_downloader.core.batch_queue_store import BatchQueueStore
from faqih_downloader.core.batch_runner import BatchQueueRunner
from faqih_downloader.ui.panels.batch_queue_panel import BATCH_PAGE_SIZE, VirtualizedBatchQueueView
from faqih_downloader.utils.file_ops import resolve_categorized_path
from faqih_downloader.utils.url_utils import derive_download_filename
from ..modals.candidates_modal import MultipleCandidatesModal

BATCH_VIRTUALIZE_THRESHOLD = 20


class BatchDownloadControllerMixin:
    """Handles multi-candidate selection, manifest import, and virtualized batch queue control."""

    def _ensure_batch_queue_services(self, db_path: Optional[str] = None) -> BatchQueueStore:
        store = getattr(self, "batch_queue_store", None)
        if store is None:
            store = BatchQueueStore(db_path=db_path)
            store.requeue_interrupted_active()
            self.batch_queue_store = store
        if getattr(self, "batch_queue_view", None) is None:
            self.batch_queue_view = VirtualizedBatchQueueView(store, page_size=BATCH_PAGE_SIZE)
        if getattr(self, "batch_queue_runner", None) is None:
            self.batch_queue_runner = BatchQueueRunner(
                store=store,
                max_concurrent=1,
                on_item_complete=self._on_batch_item_complete,
                on_state_change=self._schedule_batch_panel_refresh,
                on_log=self.log if hasattr(self, "log") else None,
            )
        return store

    def _schedule_batch_panel_refresh(self) -> None:
        if getattr(self, "_closing", False):
            return
        fn = lambda: self.refresh_batch_queue_panel() if hasattr(self, "refresh_batch_queue_panel") else None
        if hasattr(self, "dispatch_to_main_thread") and callable(self.dispatch_to_main_thread):
            self.dispatch_to_main_thread(fn)
        elif hasattr(self, "root") and self.root and hasattr(self.root, "after"):
            try:
                if self.root.winfo_exists():
                    self.root.after(0, fn)
            except Exception:
                pass
        else:
            fn()

    def _on_batch_item_complete(self, item: Dict[str, Any], path: str, total_bytes: int, elapsed: float) -> None:
        if hasattr(self, "history_manager") and self.history_manager:
            try:
                self.history_manager.add_or_update_entry(
                    url=item.get("url", ""), file_path=path, size_bytes=total_bytes, status="Completed", elapsed_sec=elapsed
                )
            except Exception:
                pass
        self._schedule_batch_panel_refresh()

    def _resolve_batch_conn_and_speed(self) -> tuple[int, float]:
        try:
            max_conn = int(self.conn_var.get())
        except Exception:
            max_conn = 8
        try:
            kb_limit = float(self.entry_custom_speed.get().strip())
        except Exception:
            kb_limit = 0.0
        return max_conn, (kb_limit * 1024.0 if kb_limit > 0 else 0.0)

    def enqueue_batch_items(
        self,
        items: List[Any],
        auto_start: bool = True,
        max_conn: Optional[int] = None,
        bytes_limit: Optional[float] = None,
        batch_id: Optional[str] = None,
    ) -> int:
        """Persists batch items into SQLite and optionally starts the background runner."""
        if not items:
            return 0
        store = self._ensure_batch_queue_services()
        def_conn, def_limit = self._resolve_batch_conn_and_speed()
        count = store.enqueue_many(
            items,
            batch_id=batch_id or uuid.uuid4().hex[:12],
            max_conn=max_conn if max_conn is not None else def_conn,
            bytes_limit=bytes_limit if bytes_limit is not None else def_limit,
        )
        if hasattr(self, "log") and callable(self.log):
            self.log(f"[BATCH] Enqueued {count:,} items into persistent virtual queue.")
        self._schedule_batch_panel_refresh()
        if auto_start and count > 0:
            self.batch_queue_runner.start()
        return count

    def import_batch_manifest(
        self,
        manifest_path: str,
        base_dir: Optional[str] = None,
        auto_start: bool = True,
        max_conn: Optional[int] = None,
        bytes_limit: Optional[float] = None,
    ) -> int:
        """Parses a JSON/CSV/TXT manifest, deduplicates against queue & disk, and enqueues items."""
        store = self._ensure_batch_queue_services()
        target_base = base_dir or (
            self._get_base_downloads_dir() if hasattr(self, "_get_base_downloads_dir") else get_base_downloads_dir()
        )
        reserved = store.get_reserved_paths()
        items = parse_manifest_file(manifest_path, base_dir=target_base, existing_reserved=reserved)
        if not items:
            return 0
        return self.enqueue_batch_items(items, auto_start=auto_start, max_conn=max_conn, bytes_limit=bytes_limit)

    def import_batch_manifest_dialog(self) -> None:
        """Opens file & optional folder pickers, confirms summary, and imports a batch manifest."""
        if filedialog is None:
            return
        manifest_path = filedialog.askopenfilename(
            title="Import Batch Manifest (JSON / CSV / TXT)",
            filetypes=[
                ("Batch Manifests", "*.json *.csv *.txt *.lst"),
                ("JSON Manifest", "*.json"),
                ("CSV Manifest", "*.csv"),
                ("Text URL List", "*.txt *.lst"),
                ("All Files", "*.*"),
            ],
        )
        if not manifest_path:
            return

        default_base = (
            self._get_base_downloads_dir() if hasattr(self, "_get_base_downloads_dir") else get_base_downloads_dir()
        )
        chosen_base = filedialog.askdirectory(
            title="Select Base Download Folder (Cancel to use default Downloads folder)",
            initialdir=default_base,
        )
        base_dir = chosen_base or default_base

        try:
            store = self._ensure_batch_queue_services()
            items = parse_manifest_file(manifest_path, base_dir=base_dir, existing_reserved=store.get_reserved_paths())
        except Exception as exc:
            if hasattr(self, "show_safe_error"):
                self.show_safe_error("Manifest Import Error", f"Failed to parse manifest:\n\n{exc}")
            return

        if not items:
            if hasattr(self, "show_safe_warning"):
                self.show_safe_warning("Empty Manifest", "No valid HTTP/HTTPS download items were found in this manifest.")
            return

        folders = {it.relative_folder for it in items if it.relative_folder}
        summary = (
            f"Manifest: {os.path.basename(manifest_path)}\n"
            f"Valid items: {len(items):,}\n"
            f"Subfolders preserved: {len(folders):,}\n"
            f"Base folder: {base_dir}\n\n"
            "Start downloading this batch now?"
        )
        if hasattr(self, "ask_safe_yesno"):
            self.ask_safe_yesno(
                "Confirm Batch Import",
                summary,
                on_yes=lambda: self.enqueue_batch_items(items, auto_start=True),
            )
        else:
            self.enqueue_batch_items(items, auto_start=True)

    def toggle_pause_batch_queue(self) -> None:
        runner = getattr(self, "batch_queue_runner", None)
        if runner is None:
            return
        if runner.is_paused:
            runner.resume()
        elif runner.is_running:
            runner.pause()
        else:
            runner.start()
        self._schedule_batch_panel_refresh()

    def retry_failed_batch_items(self) -> int:
        store = self._ensure_batch_queue_services()
        n = store.retry_failed()
        if n > 0 and not self.batch_queue_runner.is_running:
            self.batch_queue_runner.start()
        self._schedule_batch_panel_refresh()
        return n

    def clear_completed_batch_items(self) -> int:
        store = self._ensure_batch_queue_services()
        n = store.clear_completed()
        self._schedule_batch_panel_refresh()
        return n

    def stop_batch_queue(self) -> None:
        runner = getattr(self, "batch_queue_runner", None)
        if runner is not None:
            runner.stop()
        self._schedule_batch_panel_refresh()

    def _show_multiple_candidates_dialog(self, source_url: str, candidates: List[Dict[str, Any]], page_title: str = ""):
        """Displays modern dark-themed modal for choosing among multiple download links."""
        if threading.current_thread() != threading.main_thread():
            self.root.after(0, lambda: self._show_multiple_candidates_dialog(source_url, candidates, page_title))
            return

        if hasattr(self, "_close_fetching_toast") and callable(self._close_fetching_toast):
            self._close_fetching_toast()

        for attr in ("_candidates_modal", "_quality_modal"):
            m = getattr(self, attr, None)
            if m:
                try:
                    if m.winfo_exists():
                        m.destroy()
                except Exception:
                    pass
                setattr(self, attr, None)

        confirm_m = getattr(self, "_confirm_modal", None)
        if confirm_m:
            try:
                if confirm_m.winfo_exists() and not getattr(confirm_m, "is_in_progress_view", False):
                    confirm_m.destroy()
                    self._confirm_modal = None
            except Exception:
                pass

        def _on_download_selected(selected: List[Dict[str, Any]]):
            if not selected:
                return
            if len(selected) == 1:
                cand = selected[0]
                dl_url = cand["url"]
                fn = cand.get("filename") or derive_download_filename(dl_url)
                downloads_dir = self._get_base_downloads_dir() if hasattr(self, "_get_base_downloads_dir") else get_base_downloads_dir()
                auto_cat = getattr(self, "auto_categorize_folders", True)
                dest = resolve_categorized_path(downloads_dir, fn, auto_categorize=auto_cat)
                if hasattr(self, "_show_download_confirmation_dialog"):
                    self._show_download_confirmation_dialog(dl_url, dest)
            else:
                self._queue_multiple_candidate_downloads(selected)

        def _on_download_all(all_cands: List[Dict[str, Any]]):
            self._queue_multiple_candidate_downloads(all_cands)

        theme_dict = self._theme_dict() if hasattr(self, "_theme_dict") else {}
        self._candidates_modal = MultipleCandidatesModal(
            parent=self.root,
            source_url=source_url,
            candidates=candidates,
            page_title=page_title,
            theme=theme_dict,
            on_download_selected=_on_download_selected,
            on_download_all=_on_download_all,
            parent_app=self,
        )

    def _queue_multiple_candidate_downloads(self, items: List[Dict[str, Any]]):
        """Queues download candidates, routing large batches through the virtualized persistent queue."""
        if not items:
            return
        downloads_dir = self._get_base_downloads_dir() if hasattr(self, "_get_base_downloads_dir") else get_base_downloads_dir()
        auto_cat = getattr(self, "auto_categorize_folders", True)
        max_conn, bytes_limit = self._resolve_batch_conn_and_speed()

        if len(items) > BATCH_VIRTUALIZE_THRESHOLD:
            store = self._ensure_batch_queue_services()
            reserved = store.get_reserved_paths()
            batch_entries = []
            for item in items:
                dl_url = item["url"]
                fn = item.get("filename") or derive_download_filename(dl_url)
                dest = resolve_categorized_path(downloads_dir, fn, auto_categorize=auto_cat, create_dir=False)
                dest = deduplicate_destination_path(dest, reserved)
                batch_entries.append({
                    "url": dl_url,
                    "destination_path": dest,
                    "filename": os.path.basename(dest),
                    "relative_folder": "",
                })
            self.enqueue_batch_items(batch_entries, auto_start=True, max_conn=max_conn, bytes_limit=bytes_limit)
            return

        if hasattr(self, "log") and callable(self.log):
            self.log(f"[BATCH] Queuing {len(items)} download candidates...")
        for item in items:
            dl_url = item["url"]
            fn = item.get("filename") or derive_download_filename(dl_url)
            dest = resolve_categorized_path(downloads_dir, fn, auto_categorize=auto_cat)
            if hasattr(self, "queue_download"):
                self.queue_download(dl_url, dest, max_conn=max_conn, bytes_limit=bytes_limit)


__all__ = ["BatchDownloadControllerMixin", "BATCH_VIRTUALIZE_THRESHOLD"]
