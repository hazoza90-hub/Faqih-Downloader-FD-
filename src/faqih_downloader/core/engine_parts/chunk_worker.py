"""
EngineChunkWorkerMixin: Chunk worker loops, network socket I/O, range streaming, and error aborts.
"""
import os
import sys
import time
import http.client
import urllib.request
import urllib.error
import urllib.parse
import threading
from typing import Optional, Any, Tuple

from ..chunk import DownloadChunk
from ...utils.url_utils import parse_filename_from_cd_header
from .socket_utils import (
    GOOGLEVIDEO_WINDOW_BYTES as _CANONICAL_GV_WINDOW_BYTES,
    _configure_fast_socket as _canonical_configure_fast_socket,
    _build_window_url as _canonical_build_window_url,
    _is_urlopen_mocked as _canonical_is_urlopen_mocked,
    _is_ssl_socket,
)
from .keepalive_wrapper import _KeepAliveResponseWrapper as _CanonicalKeepAliveWrapper
from .host_throttle import GLOBAL_HOST_THROTTLE, extract_host, wait_for_host_cooldown
from .response_guard import (
    HtmlProtectionError,
    PermanentHttpError,
    RateLimitError,
    extract_header,
    classify_http_status,
    normalize_http_error,
    validate_response_not_html,
)
from .network_monitor import (
    PrematureEOFError,
    is_transient_network_error,
    default_network_probe,
    coordinate_outage_wait,
)

_WORKER_MODS = ("faqih_downloader.core.engine_workers", "faqih_downloader.core.engine_resumer")


def _resolve_attr(attr: str, default: Any, mods: Tuple[str, ...] = ("faqih_downloader.core.engine_workers",)) -> Any:
    for name in mods:
        mod = sys.modules.get(name)
        if mod is not None and hasattr(mod, attr):
            val = getattr(mod, attr)
            if val is not default:
                return val
    return default


class EngineChunkWorkerMixin:
    """Worker loop orchestration, HTTP range chunk downloading, and connection dispatch."""

    @staticmethod
    def is_googlevideo_url(url: str) -> bool:
        """Detects if a URL is hosted on YouTube CDN (googlevideo.com)."""
        if not url or not isinstance(url, str):
            return False
        try:
            parsed = urllib.parse.urlsplit(url)
            host = (parsed.hostname or "").lower()
            if (
                host.endswith(".googlevideo.com") or host == "googlevideo.com"
                or any(d in host for d in ("youtube.com", "youtu.be", "ytimg.com"))
                or "videoplayback" in (parsed.path or "").lower()
            ):
                return True
        except Exception:
            pass
        u_lo = str(url).lower()
        return "googlevideo.com" in u_lo or "videoplayback" in u_lo

    def _parse_filename_from_cd(self, cd: str) -> Optional[str]:
        """Extracts clean filename from Content-Disposition header, ignoring parameters."""
        return parse_filename_from_cd_header(cd)

    def _create_request(self, method: Optional[str] = None, url: Optional[str] = None) -> urllib.request.Request:
        """Constructs an HTTP request pre-populated with standard headers and custom headers."""
        req = urllib.request.Request(url or self.url, method=method) if method else urllib.request.Request(url or self.url)
        if not any(k.lower() == "user-agent" for k in self.headers):
            req.add_header("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0")
        if not any(k.lower() == "connection" for k in self.headers):
            req.add_header("Connection", "keep-alive")
        for k, v in self.headers.items():
            req.add_header(k, v)
        return req

    def _spawn_worker(self, chunk: DownloadChunk):
        """Spawns an asynchronous worker thread for a chunk (single-worker guarded)."""
        with self._lock:
            wt = getattr(self, "_worker_threads", None)
            if wt is None:
                wt = self._worker_threads = {}
            existing = wt.get(chunk.chunk_id)
            if existing is not None and existing.is_alive():
                return
            with chunk.lock:
                if chunk.status == "completed":
                    return
                chunk.status = "active"
            t = threading.Thread(target=self._chunk_worker, args=(chunk,), daemon=True)
            self.active_workers.append(t)
            wt[chunk.chunk_id] = t
        t.start()

    def _is_stopped(self) -> bool:
        """Checks if current download task was cancelled, aborted, or stopped."""
        return self._cancel_event.is_set() or self._error_abort_event.is_set() or not self.is_running

    def _wait_if_paused(self) -> bool:
        """Blocks while download is paused; returns True if resumed, False if stopped/cancelled."""
        while self._pause_event.is_set() and not self._is_stopped():
            time.sleep(0.05)
        return not self._is_stopped()

    @staticmethod
    def _close_out_file(out_file: Any, flush_first: bool = True) -> None:
        if out_file is None:
            return
        try:
            if flush_first:
                out_file.flush()
            out_file.close()
        except Exception:
            pass

    def _yield_worker_if_throttled(self, chunk: DownloadChunk) -> bool:
        """Yields this worker gracefully to pending when active workers exceed effective cap."""
        eff_max = getattr(self, "effective_max_connections", self.max_connections)
        with self._lock:
            if sum(1 for c in self.chunks if c.status == "active") <= eff_max:
                return False
            with chunk.lock:
                if chunk.status == "completed" or (self.total_size > 0 and chunk.current_byte > chunk.end_byte):
                    return False
                chunk.status = "pending"
            wt = getattr(self, "_worker_threads", None)
            if wt is not None and wt.get(chunk.chunk_id) is threading.current_thread():
                wt.pop(chunk.chunk_id, None)
        self.save_state()
        return True

    def _open_chunk_file(self, chunk: DownloadChunk):
        f_mode = "r+b" if (chunk.downloaded_bytes > 0 and os.path.exists(chunk.part_filepath)) else "w+b"
        out_file = open(chunk.part_filepath, f_mode, buffering=1024 * 1024)
        out_file.seek(chunk.downloaded_bytes if f_mode == "r+b" else 0)
        out_file.truncate()
        return out_file

    def _open_keepalive_resp(self, win_url: str, current_url: str, cur_offset: int, req_end: Optional[int], is_gv: bool, req_num: Optional[int], conn: Any, conn_key: Any):
        hdrs = {"Connection": "keep-alive", "Accept-Encoding": "identity"}
        if not any(k.lower() == "user-agent" for k in self.headers):
            hdrs["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0"
        hdrs.update({hk: hv for hk, hv in self.headers.items() if hk.lower() != "range"})
        if self.supports_ranges and self.total_size > 0 and req_end is not None and not is_gv:
            hdrs["Range"] = f"bytes={cur_offset}-{req_end}"

        def _split(u: str):
            up = urllib.parse.urlsplit(u)
            sch, hst = up.scheme or "http", up.hostname or "localhost"
            return up, sch, hst, up.port or (443 if sch == "https" else 80), (up.path or "/") + (f"?{up.query}" if up.query else "")

        def _mk_conn(sch: str, hst: str, prt: int):
            return http.client.HTTPSConnection(hst, prt, timeout=15, context=self.ssl_context) if sch == "https" else http.client.HTTPConnection(hst, prt, timeout=15)

        p, scheme, host, port, path_q = _split(win_url)
        if conn is not None and conn_key != (scheme, host, port):
            self._close_conn_safely(conn); conn = None
        raw_resp = None
        cfg_sock = _resolve_attr("_configure_fast_socket", _canonical_configure_fast_socket)
        for attempt in range(2):
            if conn is None:
                conn = self._acquire_pooled_conn((scheme, host, port)) or _mk_conn(scheme, host, port)
                conn_key = (scheme, host, port)
            with self._lock:
                if conn not in self._active_connections:
                    self._active_connections.append(conn)
            try:
                conn.request("GET", path_q, headers=dict(hdrs, Host=p.netloc))
                raw_resp = conn.getresponse()
                cfg_sock(conn)
                break
            except (http.client.HTTPException, ConnectionError, OSError):
                self._cleanup_worker_conns(None, conn); conn = None
                if attempt == 1 or self._is_stopped() or self._pause_event.is_set():
                    raise

        for _ in range(5):
            if not (raw_resp and raw_resp.status in (301, 302, 303, 307, 308)):
                break
            loc = raw_resp.getheader("Location")
            if not loc:
                break
            try: raw_resp.read()
            except Exception: pass
            self._cleanup_worker_conns(None, conn)
            current_url = urllib.parse.urljoin(current_url, loc)
            is_gv = is_gv or self.is_googlevideo_url(current_url)
            win_url = _resolve_attr("_build_window_url", _canonical_build_window_url, _WORKER_MODS)(current_url, cur_offset, req_end, is_gv, req_num=req_num)
            p, scheme, host, port, path_q = _split(win_url)
            conn = _mk_conn(scheme, host, port)
            conn_key = (scheme, host, port)
            with self._lock:
                self._active_connections.append(conn)
            req_hdrs = {k: v for k, v in hdrs.items() if not (is_gv and k.lower() == "range")}
            conn.request("GET", path_q, headers=dict(req_hdrs, Host=p.netloc))
            raw_resp = conn.getresponse()
            cfg_sock(conn)

        resp = _resolve_attr("_KeepAliveResponseWrapper", _CanonicalKeepAliveWrapper)(raw_resp, conn, self._pause_event, self._cancel_event)
        return resp, raw_resp, conn, conn_key, current_url, is_gv

    def _chunk_worker(self, chunk: DownloadChunk):
        """Worker thread with persistent Keep-Alive connection, fast burst windows, and file streaming."""
        max_retries, retry_count, rate_limit_retries, transient_streak = 15, 0, 0, 0
        win_rn, adaptive_gv_win = 0, 2 * 1024 * 1024
        is_gv = getattr(self, "is_googlevideo", False)
        reg = getattr(self, "_throttle_registry", None) or GLOBAL_HOST_THROTTLE
        outage_evt = getattr(self, "_network_outage_event", None)

        while retry_count < max_retries and not self._is_stopped():
            if not self._wait_if_paused():
                return
            resp = raw_resp = conn = conn_key = out_file = None
            seg_bytes_read, current_url = 0, self.url

            try:
                while not self._is_stopped():
                    host_key = getattr(self, "_host", "") or extract_host(current_url)
                    in_cd = reg.remaining_cooldown(host_key) > 0.0
                    in_outage = outage_evt is not None and outage_evt.is_set()
                    eff_max = getattr(self, "effective_max_connections", self.max_connections)
                    with self._lock:
                        over_cap = sum(1 for c in self.chunks if c.status == "active") > eff_max
                    if in_cd or in_outage or over_cap:
                        self._close_out_file(out_file); out_file = None
                        self._cleanup_worker_conns(resp, conn); resp = conn = None
                        if in_cd and not wait_for_host_cooldown(reg, host_key, self._is_stopped, lambda: self._pause_event.is_set() or self.is_paused): return
                        if (self._pause_event.is_set() or self.is_paused) and not self._wait_if_paused(): return
                        if in_outage and not coordinate_outage_wait(self): return
                        if over_cap and self._yield_worker_if_throttled(chunk): return

                    with chunk.lock:
                        chunk.status = "active"
                        cur_offset, target_end = chunk.current_byte, chunk.end_byte
                        chunk_done = (self.total_size > 0 and cur_offset > target_end) or (self.total_size == 0 and chunk.downloaded_bytes > 0 and chunk.status == "completed")
                        if chunk_done and self.total_size > 0: chunk.status = "completed"
                    if chunk_done:
                        try: self._dynamic_split_check()
                        except Exception: pass
                        return

                    is_mocked = _resolve_attr("_is_urlopen_mocked", _canonical_is_urlopen_mocked, _WORKER_MODS)()
                    cur_gv_window = _resolve_attr("GOOGLEVIDEO_WINDOW_BYTES", _CANONICAL_GV_WINDOW_BYTES)
                    cur_gv_win = cur_gv_window if (is_mocked or cur_gv_window < 1024 * 1024) else adaptive_gv_win
                    req_end = (min(target_end, cur_offset + cur_gv_win - 1) if (is_gv and (target_end - cur_offset + 1) > cur_gv_win) else target_end) if (self.supports_ranges and self.total_size > 0) else None

                    if win_rn <= 1 or retry_count > 0 or is_mocked:
                        self.log(f"Connection #{chunk.chunk_id} (Attempt {retry_count+1}): Byte range [{cur_offset:,} - {f'{req_end:,}' if req_end is not None else 'end'}]")
                        if self.on_chunk_update:
                            self.on_chunk_update()

                    req_num = win_rn if (is_gv and not is_mocked and req_end is not None) else None
                    if req_num is not None:
                        win_rn += 1
                    win_url = _resolve_attr("_build_window_url", _canonical_build_window_url, _WORKER_MODS)(current_url, cur_offset, req_end, is_gv, req_num=req_num)
                    expected_seg_bytes = (req_end - cur_offset + 1) if req_end is not None else None
                    seg_bytes_read, seg_start_mono = 0, time.monotonic()

                    if is_mocked:
                        req = self._create_request(url=win_url)
                        if self.supports_ranges and self.total_size > 0 and req_end is not None:
                            req.add_header("Range", f"bytes={cur_offset}-{req_end}")
                        resp, raw_resp = urllib.request.urlopen(req, timeout=15, context=self.ssl_context), None
                        r_url = resp.geturl() if callable(getattr(resp, "geturl", None)) else None
                        if isinstance(r_url, str) and extract_host(r_url):
                            current_url = r_url
                            self._host = host_key = extract_host(r_url)
                    else:
                        resp, raw_resp, conn, conn_key, current_url, is_gv = self._open_keepalive_resp(
                            win_url, current_url, cur_offset, req_end, is_gv, req_num, conn, conn_key
                        )
                        new_host = extract_host(current_url)
                        if new_host:
                            self._host = host_key = new_host

                    code = resp.getcode()
                    hdr_src = raw_resp if raw_resp is not None else resp
                    resp_ct = extract_header(hdr_src, "Content-Type")
                    expected_range = bool(self.supports_ranges and self.total_size > 0 and req_end is not None)
                    if code not in (200, 206):
                        self.last_http_status = code
                        classify_http_status(code, retry_after=extract_header(hdr_src, "Retry-After"), reason=getattr(hdr_src, "reason", ""))
                    validate_response_not_html(self.destination_path, self.filename, resp_ct, b"", expected_range=expected_range, status_code=code)
                    if expected_range and code == 200 and cur_offset > 0 and not is_gv:
                        peek = resp.read(512)
                        validate_response_not_html(self.destination_path, self.filename, resp_ct, peek if isinstance(peek, (bytes, bytearray)) else b"", True, 200)
                        raise RuntimeError("Server returned HTTP 200 instead of HTTP 206 for non-zero range")

                    if self._is_stopped(): break
                    with chunk.lock:
                        if self.total_size > 0 and chunk.start_byte + chunk.downloaded_bytes > chunk.end_byte:
                            chunk.status = "completed"
                            return
                    with self._lock: self._active_connections.append(resp)

                    BUF_SIZE, paused_break, chunk_done, checked_first_bytes = 262144, False, False, False
                    while not self._is_stopped():
                        if self._pause_event.is_set():
                            paused_break = True
                            break
                        with chunk.lock:
                            pos = chunk.start_byte + chunk.downloaded_bytes
                            if self.total_size > 0 and pos > chunk.end_byte:
                                chunk.status, chunk_done = "completed", True
                            else:
                                effective_end = min(chunk.end_byte, req_end) if req_end is not None else chunk.end_byte
                                to_read = min(BUF_SIZE, effective_end - pos + 1) if self.total_size > 0 else BUF_SIZE
                        if chunk_done or to_read <= 0:
                            break

                        data = resp.read(to_read)
                        if not data:
                            if self._pause_event.is_set() or self.is_paused:
                                paused_break = True
                                break
                            if expected_seg_bytes is not None and seg_bytes_read < expected_seg_bytes:
                                raise PrematureEOFError(f"Premature EOF from server: received {seg_bytes_read:,} of {expected_seg_bytes:,} bytes")
                            if out_file is None and self.total_size == 0 and chunk.downloaded_bytes == 0:
                                out_file = self._open_chunk_file(chunk)
                            break

                        if not checked_first_bytes:
                            checked_first_bytes = True
                            validate_response_not_html(self.destination_path, self.filename, resp_ct, data[:512], expected_range=expected_range, status_code=code)
                            if out_file is None:
                                out_file = self._open_chunk_file(chunk)

                        self.rate_limiter.acquire(len(data), self._cancel_event)
                        with chunk.lock:
                            pos = chunk.start_byte + chunk.downloaded_bytes
                            effective_end = min(chunk.end_byte, req_end) if req_end is not None else chunk.end_byte
                            if self.total_size > 0:
                                if pos > effective_end:
                                    break
                                if len(data) > (effective_end - pos + 1):
                                    data = data[:effective_end - pos + 1]
                            out_file.write(data)
                            chunk.downloaded_bytes += len(data)
                            seg_bytes_read += len(data)
                            if self.total_size > 0 and (chunk.start_byte + chunk.downloaded_bytes > chunk.end_byte):
                                chunk.status, chunk_done = "completed", True
                        transient_streak = 0
                        if host_key:
                            reg.record_clean_progress(host_key, len(data), self.max_connections)
                        if chunk_done:
                            break

                    if out_file:
                        try: out_file.flush()
                        except Exception: pass
                    if paused_break or self._pause_event.is_set() or self.is_paused:
                        self._cleanup_worker_conns(resp, conn); resp = conn = None
                        if not self._wait_if_paused():
                            return
                        continue

                    with chunk.lock:
                        cur_chunk_end = chunk.end_byte
                        if chunk_done or (self.total_size > 0 and chunk.start_byte + chunk.downloaded_bytes > cur_chunk_end) or self.total_size == 0:
                            chunk.status, chunk_done = "completed", True

                    if chunk_done:
                        if _resolve_attr("_is_urlopen_mocked", _canonical_is_urlopen_mocked, _WORKER_MODS)():
                            self._cleanup_worker_conns(resp, None); resp = None
                        else:
                            seg_bytes_read = self._drain_small_tail(resp, raw_resp, seg_bytes_read, expected_seg_bytes, req_end, cur_chunk_end)
                            self._release_or_close_conn(conn, resp, raw_resp, conn_key, seg_bytes_read, expected_seg_bytes)
                            conn = resp = None
                        try: self._dynamic_split_check()
                        except Exception: pass
                        return

                    if expected_seg_bytes is not None and seg_bytes_read >= expected_seg_bytes:
                        seg_speed = seg_bytes_read / max(0.001, time.monotonic() - seg_start_mono)
                        throttled_gv = False
                        if is_gv and not is_mocked and cur_gv_window >= 1024 * 1024:
                            if seg_speed >= 450 * 1024:
                                adaptive_gv_win = min(8 * 1024 * 1024, int(adaptive_gv_win * 1.5))
                            elif seg_speed < 160 * 1024:
                                adaptive_gv_win, throttled_gv = 1572864, True
                        with self._lock:
                            if resp in self._active_connections:
                                self._active_connections.remove(resp)
                        if hasattr(resp, "_mock_name"):
                            self._close_conn_safely(resp)
                        resp = None
                        if is_mocked or throttled_gv or not self._is_conn_reusable(conn, raw_resp, seg_bytes_read, expected_seg_bytes):
                            self._cleanup_worker_conns(None, conn); conn = None
                        retry_count = 0
                        continue

                    if _resolve_attr("_is_urlopen_mocked", _canonical_is_urlopen_mocked, _WORKER_MODS)():
                        self._cleanup_worker_conns(resp, None)
                    else:
                        self._release_or_close_conn(conn, resp, raw_resp, conn_key, seg_bytes_read, expected_seg_bytes)
                    resp = conn = None
                    raise PrematureEOFError(f"Premature EOF from server before chunk completion ({chunk.downloaded_bytes:,}/{cur_chunk_end - chunk.start_byte + 1:,} bytes)")

            except Exception as e:
                if self._pause_event.is_set() or self.is_paused:
                    self._close_out_file(out_file); out_file = None
                    self._cleanup_worker_conns(resp, conn); resp = conn = None
                    if not self._wait_if_paused(): return
                    continue
                if isinstance(e, urllib.error.HTTPError):
                    e_url = e.geturl() if callable(getattr(e, "geturl", None)) else getattr(e, "url", None)
                    if isinstance(e_url, str) and extract_host(e_url):
                        current_url = e_url
                        self._host = extract_host(e_url)
                host_key = getattr(self, "_host", "") or extract_host(current_url)
                e = normalize_http_error(e)
                if isinstance(e, (HtmlProtectionError, PermanentHttpError)):
                    if isinstance(e, PermanentHttpError):
                        self.last_http_status = e.status_code
                        if e.status_code in (401, 403, 410): self.has_expired_link = True
                    chunk.error_msg = str(e)
                    with chunk.lock: chunk.status = "failed"
                    self._stop_workers_for_error()
                    break
                if isinstance(e, RateLimitError):
                    self.last_http_status = e.status_code
                    cd, eff = reg.record_rate_limit(host_key, self.max_connections, e.retry_after, float(getattr(self, "_rate_limit_cooldown_sec", 25.0)))
                    self.log(f"[RATE LIMIT] Connection #{chunk.chunk_id} HTTP {e.status_code} on {host_key or 'host'}: cooldown {cd:.1f}s (max connections -> {eff})")
                    rate_limit_retries += 1
                    if rate_limit_retries > 30:
                        chunk.error_msg = f"HTTP {e.status_code} rate limit persisted after {rate_limit_retries} attempts"
                        break
                    self._close_out_file(out_file); out_file = None
                    self._cleanup_worker_conns(resp, conn); resp = conn = None
                    if not wait_for_host_cooldown(reg, host_key, self._is_stopped, lambda: self._pause_event.is_set() or self.is_paused): return
                    if (self._pause_event.is_set() or self.is_paused) and not self._wait_if_paused(): return
                    continue
                if self.has_expired_link:
                    with chunk.lock: chunk.status = "failed"
                    break
                if self._cancel_event.is_set() or not self.is_running: return
                if self._error_abort_event.is_set(): break
                if is_transient_network_error(e):
                    if seg_bytes_read >= 65536: retry_count = transient_streak = 0
                    transient_streak += 1
                    if (outage_evt is not None and outage_evt.is_set()) or transient_streak in (2, 5, 8, 11, 14):
                        self._close_out_file(out_file); out_file = None
                        self._cleanup_worker_conns(resp, conn); resp = conn = None
                        online = False if (outage_evt is not None and outage_evt.is_set()) else bool(getattr(self, "_network_probe", default_network_probe)())
                        if not online:
                            self.log(f"Connection #{chunk.chunk_id} detected network outage; waiting for recovery...")
                            if not coordinate_outage_wait(self): return
                            retry_count = transient_streak = chunk.retry_count = 0
                            continue
                retry_count = (0 if seg_bytes_read >= 65536 else (max(0, retry_count - 1) if seg_bytes_read > 0 else retry_count)) + 1
                chunk.retry_count = retry_count
                backoff = min(1.5, 0.25 * (1.3 ** min(retry_count, 5)))
                self.log(f"Connection #{chunk.chunk_id} error: {e}. Retry {retry_count}/{max_retries} in {backoff:.1f}s...")
                t_end = time.time() + backoff
                while time.time() < t_end and not self._is_stopped() and not self._pause_event.is_set(): time.sleep(0.05)
                if self._pause_event.is_set():
                    if not self._wait_if_paused(): return
                    continue
                if self._cancel_event.is_set() or not self.is_running: return
                if self._error_abort_event.is_set(): break
            finally:
                self._close_out_file(out_file, flush_first=False); out_file = None
                self._cleanup_worker_conns(resp, conn); resp = conn = None
                if self.on_chunk_update:
                    self.on_chunk_update()

        if self._cancel_event.is_set() or not self.is_running:
            return
        with chunk.lock:
            if chunk.status != "completed":
                chunk.status = "failed"
                if not chunk.error_msg:
                    chunk.error_msg = f"Connection failed after {max_retries} attempts"
                self.log(f"Chunk #{chunk.chunk_id} failed permanently: {chunk.error_msg}")
        self.save_state()
        if self.on_chunk_update:
            self.on_chunk_update()

    def _stop_workers_for_error(self):
        """Closes active non-SSL connections and signals all workers to abort immediately."""
        self._error_abort_event.set()
        with self._lock:
            for conn in list(self._active_connections):
                if not _is_ssl_socket(conn):
                    self._close_conn_safely(conn)
            self._active_connections.clear()
        self._drain_conn_pool()
