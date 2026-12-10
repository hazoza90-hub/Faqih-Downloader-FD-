"""
Per-host HTTP rate-limit registry, Retry-After parser, and AIMD connection throttling.
"""
import datetime
import email.utils
import math
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Tuple


def extract_host(url_or_host: str) -> str:
    """Extracts a normalized lowercase hostname from a URL or host[:port] string."""
    if not isinstance(url_or_host, str):
        return ""
    text = url_or_host.strip()
    if not text:
        return ""
    try:
        parsed = urllib.parse.urlsplit(text if "://" in text else f"//{text}")
        return (parsed.hostname or "").lower()
    except Exception:
        return ""


def parse_retry_after(header_value: Optional[str], default_sec: float = 25.0, min_sec: float = 5.0, max_sec: float = 120.0) -> float:
    """Parses Retry-After (numeric seconds or RFC 7231 HTTP-date) clamped to [min_sec, max_sec]."""
    low = float(min_sec)
    high = max(low, float(max_sec))
    fallback = max(low, min(high, float(default_sec)))

    if not isinstance(header_value, str) or not header_value.strip():
        return fallback
    raw = header_value.strip()

    try:
        seconds = float(raw)
        if math.isfinite(seconds):
            return max(low, min(high, seconds))
    except (ValueError, TypeError, OverflowError):
        pass

    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt is None:
            return fallback
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        delta = (dt - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
        if math.isfinite(delta):
            return max(low, min(high, delta))
    except (ValueError, TypeError, OverflowError):
        pass

    return fallback


def sleep_interruptible(
    seconds: float,
    is_stopped: Callable[[], bool],
    is_paused: Optional[Callable[[], bool]] = None,
    slice_sec: float = 0.05,
) -> bool:
    """Sleeps up to `seconds` in short slices; returns False if stopped."""
    if seconds <= 0.0:
        return not is_stopped()
    step = max(0.01, min(0.2, float(slice_sec)))
    deadline = time.monotonic() + float(seconds)
    while not is_stopped():
        if is_paused is not None and is_paused():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return True
        time.sleep(min(step, remaining))
    return False


def wait_for_host_cooldown(
    registry: "HostThrottleRegistry",
    host: str,
    is_stopped: Callable[[], bool],
    is_paused: Optional[Callable[[], bool]] = None,
    slice_sec: float = 0.05,
) -> bool:
    """Blocks interruptibly until the host cooldown expires; returns False if stopped."""
    if registry is None or not host:
        return not is_stopped()
    step = max(0.01, min(0.2, float(slice_sec)))
    while not is_stopped():
        rem = registry.remaining_cooldown(host)
        if rem <= 0.0:
            return True
        if is_paused is not None and is_paused():
            time.sleep(step)
            continue
        time.sleep(min(step, rem))
    return False


@dataclass
class _HostState:
    cooldown_until: float = 0.0
    effective_limit: Optional[int] = None
    last_throttle_or_step_mono: float = 0.0
    clean_bytes: int = 0


class HostThrottleRegistry:
    """Thread-safe per-host cooldown and AIMD dynamic connection limit registry."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._hosts: Dict[str, _HostState] = {}

    def record_rate_limit(
        self,
        host: str,
        requested_max: int,
        retry_after_header: Optional[str] = None,
        default_cooldown: float = 25.0,
    ) -> Tuple[float, int]:
        """Records HTTP 429/503 throttle, coalescing active-cooldown waves and stepping down via multiplicative decrease."""
        req_max = max(1, int(requested_max))
        key = extract_host(host)
        eff_min = min(5.0, max(0.0, float(default_cooldown)))
        eff_max = max(120.0, float(default_cooldown))
        cooldown_sec = parse_retry_after(retry_after_header, default_cooldown, eff_min, eff_max)
        if not key:
            return cooldown_sec, req_max

        now = time.monotonic()
        floor_limit = 1 if req_max == 1 else min(2, req_max)
        with self._lock:
            st = self._hosts.setdefault(key, _HostState())
            if st.effective_limit is not None and now < st.cooldown_until:
                st.cooldown_until = max(st.cooldown_until, now + cooldown_sec)
                st.clean_bytes = 0
                return cooldown_sec, max(1, min(req_max, st.effective_limit))
            cur = min(st.effective_limit, req_max) if st.effective_limit is not None else req_max
            new_limit = max(floor_limit, min(cur // 2, cur - 1) if cur > 4 else cur - 2)
            st.effective_limit = new_limit
            st.cooldown_until = max(st.cooldown_until, now + cooldown_sec)
            st.last_throttle_or_step_mono = now
            st.clean_bytes = 0
            return cooldown_sec, new_limit

    def remaining_cooldown(self, host: str) -> float:
        """Returns remaining host-wide cooldown seconds (0.0 if none active)."""
        key = extract_host(host)
        if not key:
            return 0.0
        with self._lock:
            st = self._hosts.get(key)
            return max(0.0, st.cooldown_until - time.monotonic()) if st is not None else 0.0

    def effective_limit(self, host: str, requested_max: int) -> int:
        """Returns current dynamic connection cap for `host`, capped by `requested_max`."""
        req_max = max(1, int(requested_max))
        key = extract_host(host)
        if not key:
            return req_max
        with self._lock:
            st = self._hosts.get(key)
            if st is None or st.effective_limit is None:
                return req_max
            return max(1, min(req_max, st.effective_limit))

    def record_clean_progress(
        self,
        host: str,
        bytes_transferred: int,
        requested_max: int,
        recovery_window_sec: float = 30.0,
        recovery_bytes: int = 2 * 1024 * 1024,
    ) -> int:
        """Ramps effective connections up by +1 (to `requested_max`) after sustained clean transfer."""
        req_max = max(1, int(requested_max))
        key = extract_host(host)
        if not key or bytes_transferred <= 0:
            return self.effective_limit(host, req_max)

        now = time.monotonic()
        with self._lock:
            st = self._hosts.get(key)
            if st is None or st.effective_limit is None:
                return req_max
            if st.effective_limit >= req_max:
                st.effective_limit = req_max
                return req_max
            if now < st.cooldown_until:
                return st.effective_limit

            st.clean_bytes += int(bytes_transferred)
            if (now - st.last_throttle_or_step_mono) >= float(recovery_window_sec) and st.clean_bytes >= int(recovery_bytes):
                st.effective_limit = min(req_max, st.effective_limit + 1)
                st.last_throttle_or_step_mono = now
                st.clean_bytes = 0
            return max(1, min(req_max, st.effective_limit))

    def reset_host(self, host: str) -> None:
        """Clears throttling state for a single host."""
        key = extract_host(host)
        if key:
            with self._lock: self._hosts.pop(key, None)

    def clear(self) -> None:
        """Clears throttling state for all hosts."""
        with self._lock: self._hosts.clear()


GLOBAL_HOST_THROTTLE = HostThrottleRegistry()
