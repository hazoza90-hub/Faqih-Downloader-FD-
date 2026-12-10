"""
Network outage detection and interruptible recovery polling for TurboDownloadEngine.
"""
import errno
import http.client
import socket
import ssl
import threading
import time
import urllib.error
from typing import Callable, Optional, Sequence, Tuple

from .response_guard import HtmlProtectionError, PermanentHttpError, RateLimitError


class PrematureEOFError(ConnectionResetError):
    """Raised when an HTTP stream ends prematurely before expected byte completion."""

_NON_NETWORK_ERRNOS = tuple(
    e for e in (
        getattr(errno, "ENOSPC", None), getattr(errno, "EACCES", None),
        getattr(errno, "EPERM", None), getattr(errno, "EROFS", None), getattr(errno, "EDQUOT", None),
    ) if e is not None
)

_NON_NETWORK_WINERRORS = (5, 39, 112)


def is_transient_network_error(exc: BaseException) -> bool:
    """True for transient transport/connectivity errors; False for HTTP/HTML/disk errors."""
    if isinstance(
        exc,
        (HtmlProtectionError, PermanentHttpError, RateLimitError, ValueError,
         PermissionError, FileNotFoundError, IsADirectoryError, FileExistsError, NotADirectoryError),
    ) or isinstance(exc, urllib.error.HTTPError):
        return False

    if isinstance(
        exc,
        (TimeoutError, socket.timeout, socket.gaierror, ConnectionResetError, ConnectionRefusedError,
         ConnectionAbortedError, BrokenPipeError, urllib.error.URLError, http.client.HTTPException, ssl.SSLError),
    ):
        return True

    if isinstance(exc, OSError):
        return getattr(exc, "errno", None) not in _NON_NETWORK_ERRNOS and getattr(exc, "winerror", None) not in _NON_NETWORK_WINERRORS
    return False


def default_network_probe(
    timeout: float = 3.0,
    endpoints: Sequence[Tuple[str, int]] = (("1.1.1.1", 443), ("8.8.8.8", 443)),
) -> bool:
    """
    Performs a fast TCP reachability check against reliable public endpoints to distinguish
    a local internet outage from a single unresponsive target server.
    """
    probe_timeout = max(0.2, float(timeout))
    for host, port in endpoints:
        sock = None
        try:
            sock = socket.create_connection((host, port), timeout=probe_timeout)
            return True
        except OSError:
            continue
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
    return False


def wait_for_network_recovery(
    probe_fn: Callable[[], bool],
    is_stopped: Callable[[], bool],
    is_paused: Optional[Callable[[], bool]] = None,
    poll_interval_sec: float = 12.0,
    slice_sec: float = 0.05,
    on_poll: Optional[Callable[[int], None]] = None,
) -> bool:
    """
    Polls `probe_fn` every `poll_interval_sec` using interruptible sleep slices.
    Returns True once connectivity is restored, or False immediately if cancelled/stopped.
    """
    interval = max(0.02, float(poll_interval_sec))
    step = max(0.01, min(0.2, float(slice_sec)))
    polls = 0

    while not is_stopped():
        if is_paused is not None and is_paused():
            time.sleep(step)
            continue

        polls += 1
        if on_poll is not None:
            try:
                on_poll(polls)
            except Exception:
                pass

        try:
            if probe_fn():
                return True
        except Exception:
            pass

        deadline = time.monotonic() + interval
        while not is_stopped():
            if is_paused is not None and is_paused():
                break
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            time.sleep(min(step, rem))

    return False


def emit_waiting_for_network_progress(engine) -> None:
    """Emits a zero-speed Waiting for network... progress update to UI callbacks safely."""
    with engine._lock:
        dl_bytes = sum(c.downloaded_bytes for c in engine.chunks)
        if hasattr(engine, "_speed_samples"):
            engine._speed_samples.clear()
        emit_lock = getattr(engine, "_progress_emit_lock", None)
        if emit_lock is None:
            emit_lock = engine._progress_emit_lock = threading.RLock()
    with emit_lock:
        engine.current_speed = 0.0
        if getattr(engine, "on_progress", None):
            try:
                engine.on_progress(dl_bytes, engine.total_size, 0.0, "Waiting for network...", 0)
            except Exception:
                pass


def coordinate_outage_wait(engine, is_stopped: Optional[Callable[[], bool]] = None, force_direct: bool = False) -> bool:
    """Coordinates network outage wait with the supervisor or directly when standalone/probing."""
    engine.save_state()
    stopped_fn = is_stopped or engine._is_stopped
    outage_evt = getattr(engine, "_network_outage_event", None)
    is_paused = lambda: engine.is_paused or engine._pause_event.is_set()
    on_sup_thread = getattr(engine, "_supervisor_tid", None) == threading.get_ident()
    if not force_direct and not on_sup_thread and getattr(engine, "_supervisor_active", False) and outage_evt is not None:
        outage_evt.set()
        while outage_evt.is_set() and not stopped_fn():
            if is_paused():
                if not engine._wait_if_paused():
                    return False
                continue
            time.sleep(0.05)
        return not stopped_fn()

    engine.is_waiting_for_network = True
    engine.network_status_message = "Waiting for network..."
    emit_waiting_for_network_progress(engine)
    engine.log("Waiting for network...")
    try:
        ok = wait_for_network_recovery(
            probe_fn=getattr(engine, "_network_probe", default_network_probe),
            is_stopped=stopped_fn,
            is_paused=is_paused,
            poll_interval_sec=float(getattr(engine, "_network_poll_interval", 12.0)),
        )
        if ok:
            engine.log("Network restored — resuming from .sd_parts...")
        return ok
    finally:
        engine.is_waiting_for_network = False
        engine.network_status_message = ""
