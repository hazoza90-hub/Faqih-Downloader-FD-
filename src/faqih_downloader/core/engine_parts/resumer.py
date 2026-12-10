"""
EngineResumerMixin: Download link updating, URL refresh validation, and chunk resume coordination.
"""
import os
import time
import threading
from typing import Optional, Dict, Tuple

from .conn_pool import EngineConnPoolMixin
from .host_throttle import extract_host
from ..resolver import validate_refresh_url


class EngineResumerMixin(EngineConnPoolMixin):
    """Provides methods for updating download URLs, validating refreshed links, and resuming transfers."""

    def update_url(self, new_url: str, headers: Optional[Dict[str, str]] = None):
        """
        Updates target download URL and session headers on the fly.
        Propagates to active workers and persists state.
        """
        with self._lock:
            self.url = str(new_url).strip()
            self._host = extract_host(self.url)
            if headers:
                self.headers.update(headers)

            if hasattr(self, "is_googlevideo_url"):
                self.is_googlevideo = self.is_googlevideo_url(self.url)
            else:
                self.is_googlevideo = "googlevideo.com" in self.url.lower()

            for conn in list(self._active_connections):
                try:
                    conn.close()
                except Exception:
                    pass
            self._active_connections.clear()
            self.save_state()
            self.log(f"Download URL updated: {self.url}")

    def validate_new_url(self, new_url: str, headers: Optional[Dict[str, str]] = None) -> Tuple[bool, str, int]:
        """Validates new URL against current total_size and range requirements."""
        is_valid, msg, size, ranges = validate_refresh_url(
            new_url=new_url,
            expected_size=self.total_size,
            check_range=self.supports_ranges,
            ssl_context=self.ssl_context,
            headers=headers or self.headers
        )
        return is_valid, msg, size

    def _prepare_resume_chunks(self):
        """Revalidates existing chunk part files, truncates excess bytes, and spawns pending workers."""
        self.log(f"Resuming download from existing chunks ({len(self.chunks)} parts)...")
        os.makedirs(self.temp_dir, exist_ok=True)
        with self._lock:
            prior_workers = list(self.active_workers)
        for w in prior_workers:
            if w.is_alive() and w != threading.current_thread():
                w.join(timeout=0.3)
        self._error_abort_event.clear()
        with self._lock:
            self.active_workers.clear()
            if hasattr(self, "_worker_threads"):
                self._worker_threads.clear()
            self._active_connections.clear()
            for c in self.chunks:
                with c.lock:
                    expected = c.end_byte - c.start_byte + 1
                    if os.path.exists(c.part_filepath):
                        try:
                            actual_bytes = os.path.getsize(c.part_filepath)
                            c.downloaded_bytes = min(actual_bytes, expected)
                            if actual_bytes > expected:
                                with open(c.part_filepath, "r+b") as tf:
                                    tf.truncate(expected)
                        except Exception:
                            pass
                    if self.total_size > 0 and c.downloaded_bytes >= expected:
                        c.status = "completed"
                    else:
                        c.status = "pending"
                        c.error_msg = ""
            pending_chunks = [c for c in self.chunks if c.status == "pending"]
            eff_max = getattr(self, "effective_max_connections", self.max_connections)
            for c in pending_chunks[:eff_max]:
                self._spawn_worker(c)
        self._resume_mode = False
        self.save_state()

    def resume_transfer(self):
        """Resumes download transfer using existing chunks and part files."""
        if self.is_running:
            if self.is_paused:
                self.resume()
            return

        self._error_abort_event.clear()
        with self._lock:
            prior_workers = list(self.active_workers)
        for w in prior_workers:
            if w.is_alive() and w != threading.current_thread():
                w.join(timeout=0.3)

        self._resume_mode = True
        self.is_running = True
        self.is_paused = False
        self._cancel_event.clear()
        self._pause_event.clear()
        self.start_time = time.time()
        self._last_active_start_mono = time.monotonic()
        self.last_speed_check_time = time.monotonic()
        self.last_downloaded_bytes = sum(c.downloaded_bytes for c in self.chunks)
        self._session_start_bytes = self.last_downloaded_bytes

        supervisor_thread = threading.Thread(target=self._supervisor_loop, daemon=True)
        supervisor_thread.start()

    def refresh_link(self, new_url: str, headers: Optional[Dict[str, str]] = None, auto_resume: bool = True) -> bool:
        """
        Validates new URL, updates download address and headers, and resumes downloading
        seamlessly from existing chunk progress without losing downloaded parts.
        """
        is_valid, err_msg, new_size, new_ranges = validate_refresh_url(
            new_url=new_url,
            expected_size=self.total_size,
            check_range=self.supports_ranges,
            timeout=12.0,
            ssl_context=self.ssl_context,
            headers=headers or self.headers
        )
        if not is_valid:
            self.log(f"[REFRESH ERROR] Validation failed: {err_msg}")
            raise ValueError(err_msg)

        self.update_url(new_url, headers)
        self.has_expired_link = False
        self._error_abort_event.clear()

        if auto_resume:
            if self.is_running:
                with self._lock:
                    for c in self.chunks:
                        with c.lock:
                            if c.status == "failed":
                                c.status = "pending"
                                c.error_msg = ""
                if self.is_paused:
                    self.resume()
                else:
                    with self._lock:
                        active_count = sum(1 for c in self.chunks if c.status == "active")
                        pending = [c for c in self.chunks if c.status == "pending"]
                        eff_max = getattr(self, "effective_max_connections", self.max_connections)
                        to_spawn = pending[:max(0, eff_max - active_count)]
                    for c in to_spawn:
                        self._spawn_worker(c)
            else:
                self.resume_transfer()

        self.log(f"[REFRESH SUCCESS] Link refreshed successfully: {new_url}")
        return True
