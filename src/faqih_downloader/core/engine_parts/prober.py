"""
Engine server capabilities prober mixin: HEAD/GET range probing, redirect handling, and clen extraction.
"""
import os
import urllib.request
import urllib.error
import urllib.parse
from typing import Any, Optional

from .host_throttle import (
    GLOBAL_HOST_THROTTLE,
    extract_host,
    wait_for_host_cooldown,
)
from .response_guard import (
    PermanentHttpError,
    RateLimitError,
    extract_header,
    validate_response_not_html,
)
from .network_monitor import (
    is_transient_network_error,
    default_network_probe,
    coordinate_outage_wait,
)


class EngineProberMixin:
    """Server capabilities prober mixin for TurboDownloadEngine."""

    @staticmethod
    def _extract_googlevideo_clen(url: str) -> int:
        """Extracts positive integer content length from a googlevideo URL's `clen` query parameter."""
        try:
            clen = urllib.parse.parse_qs(urllib.parse.urlsplit(str(url)).query).get("clen")
            if clen and int(clen[0]) > 0:
                return int(clen[0])
        except Exception:
            pass
        return 0

    def _handle_redirect(self, resp: Any):
        redirected_url = resp.geturl()
        if redirected_url:
            if urllib.parse.urlsplit(redirected_url).scheme.lower() not in ("http", "https", "ftp"):
                raise ValueError("Unsupported redirect scheme")
            if redirected_url != self.url:
                self.url = redirected_url
                self._host = extract_host(self.url)
                if self.is_googlevideo_url(self.url):
                    self.is_googlevideo = True

    def _current_host(self) -> str:
        return getattr(self, "_host", "") or extract_host(self.url)

    def _probe_stopped(self) -> bool:
        return self._cancel_event.is_set() or self._error_abort_event.is_set()

    def _maybe_wait_probe_outage(self, err: BaseException) -> bool:
        if not is_transient_network_error(err):
            return False
        probe_fn = getattr(self, "_network_probe", default_network_probe)
        if bool(probe_fn()):
            return False
        self.log("Probe detected network outage; waiting for recovery...")
        if not coordinate_outage_wait(self, is_stopped=self._probe_stopped, force_direct=True):
            raise RuntimeError("Download cancelled while waiting for network")
        return True

    def _handle_probe_http_error(self, err: urllib.error.HTTPError) -> Optional[float]:
        err.close()
        self.last_http_status = err.code
        err_url = err.geturl() if callable(getattr(err, "geturl", None)) else getattr(err, "url", None)
        if isinstance(err_url, str) and urllib.parse.urlsplit(err_url).scheme.lower() in ("http", "https", "ftp") and err_url != self.url:
            self.url = err_url
            self._host = extract_host(self.url)
            if self.is_googlevideo_url(self.url):
                self.is_googlevideo = True
        if err.code in (429, 503):
            reg = getattr(self, "_throttle_registry", None) or GLOBAL_HOST_THROTTLE
            cur_host = self._current_host()
            ra = extract_header(getattr(err, "headers", None), "Retry-After")
            default_cd = float(getattr(self, "_rate_limit_cooldown_sec", 25.0))
            cd, eff_lim = reg.record_rate_limit(
                cur_host, self.max_connections, retry_after_header=ra, default_cooldown=default_cd
            )
            self.log(f"[RATE LIMIT] Probe HTTP {err.code} on {cur_host or 'host'}: cooldown {cd:.1f}s (connections capped at {eff_lim}).")
            return cd
        if err.code in (404, 410):
            if err.code == 410:
                self.has_expired_link = True
            raise PermanentHttpError(err.code, getattr(err, "reason", ""))
        if err.code in (401, 403):
            self.has_expired_link = True
        return None

    def probe(self):
        """
        Inspect target URL for Content-Length, HTTP 206 Accept-Ranges, and file name.
        Uses HEAD with fallback to GET Range: bytes=0-0 to bypass servers blocking HEAD.
        """
        self.log(f"Probing server capabilities: {self.url}")
        if self.is_googlevideo or "googlevideo.com" in self.url:
            clen_val = self._extract_googlevideo_clen(self.url)
            if clen_val > 0:
                self.total_size, self.supports_ranges = clen_val, True
                self.log(f"Fast clen probe: {self.total_size:,} bytes (Accept-Ranges verified)")
                if not self.filename or os.path.isdir(self.destination_path) or self.filename in (".", "..", "download.bin"):
                    url_fn = os.path.basename(urllib.parse.unquote(urllib.parse.urlsplit(self.url).path.rstrip("/")))
                    if url_fn:
                        self.filename = url_fn
                if os.path.isdir(self.destination_path) or self.destination_path.endswith(("/", "\\")):
                    self.destination_path = os.path.join(self.destination_path, self.filename or "download.bin")
                    self.temp_dir = self.destination_path + ".sd_parts"
                return

        reg = getattr(self, "_throttle_registry", None) or GLOBAL_HOST_THROTTLE
        probe_sniff_bytes = b""
        probe_status_code = 200
        rl_attempts = 0

        while True:
            cur_host = self._current_host()
            if reg.remaining_cooldown(cur_host) > 0.0:
                if not wait_for_host_cooldown(reg, cur_host, self._probe_stopped):
                    raise RuntimeError("Download cancelled during rate-limit cooldown")

            req = self._create_request(method="HEAD")
            head_succeeded = False
            rate_limited_cd: Optional[float] = None
            last_ra: Optional[str] = None
            last_rl_code = 429

            try:
                with urllib.request.urlopen(req, timeout=12, context=self.ssl_context) as resp:
                    self._handle_redirect(resp)
                    probe_status_code = resp.getcode() or 200
                    cl = resp.headers.get("Content-Length")
                    ar = resp.headers.get("Accept-Ranges", "").lower()
                    raw_ct = resp.headers.get("Content-Type", "")
                    self.content_type = raw_ct.split(";")[0].strip().lower()
                    self.total_size = int(cl) if cl and cl.isdigit() else 0
                    self.supports_ranges = (ar == "bytes") and (self.total_size > 0)
                    cd_fn = self._parse_filename_from_cd(resp.headers.get("Content-Disposition", ""))
                    if cd_fn:
                        self.filename = cd_fn
                    head_succeeded = True
            except (ValueError, PermanentHttpError):
                raise
            except urllib.error.HTTPError as e:
                rate_limited_cd = self._handle_probe_http_error(e)
                if rate_limited_cd is not None:
                    last_rl_code = e.code
                    last_ra = extract_header(getattr(e, "headers", None), "Retry-After") or None
                head_succeeded = False
            except Exception as e_head:
                if self._maybe_wait_probe_outage(e_head):
                    continue
                head_succeeded = False

            if rate_limited_cd is not None:
                rl_attempts += 1
                if rl_attempts <= 2 and wait_for_host_cooldown(reg, self._current_host(), self._probe_stopped):
                    continue
                raise RateLimitError(last_rl_code, last_ra)

            # If HEAD failed or did not confirm range support, test with GET Range: bytes=0-0
            if not head_succeeded or not self.supports_ranges:
                req = self._create_request()
                req.add_header("Range", "bytes=0-0")
                try:
                    with urllib.request.urlopen(req, timeout=12, context=self.ssl_context) as resp:
                        self._handle_redirect(resp)
                        probe_status_code = resp.getcode() or 200
                        raw_ct = resp.headers.get("Content-Type", "")
                        if raw_ct:
                            self.content_type = raw_ct.split(";")[0].strip().lower()

                        cr = resp.headers.get("Content-Range", "")
                        if "/" in cr:
                            total_str = cr.split("/")[-1].strip()
                            if total_str.isdigit():
                                self.total_size = int(total_str)
                                self.supports_ranges = True
                        elif resp.getcode() == 206:
                            self.supports_ranges = True

                        if not self.total_size and resp.getcode() == 200:
                            cl = resp.headers.get("Content-Length")
                            self.total_size = int(cl) if cl and cl.isdigit() else 0

                        if resp.getcode() == 200:
                            sample = resp.read(512)
                            if isinstance(sample, (bytes, bytearray)):
                                probe_sniff_bytes = bytes(sample)

                        cd = resp.headers.get("Content-Disposition", "")
                        cd_fn = self._parse_filename_from_cd(cd)
                        if cd_fn:
                            self.filename = cd_fn
                except (ValueError, PermanentHttpError):
                    raise
                except Exception as e:
                    if isinstance(e, urllib.error.HTTPError):
                        rl_cd = self._handle_probe_http_error(e)
                        if rl_cd is not None:
                            rl_attempts += 1
                            if rl_attempts <= 2 and wait_for_host_cooldown(reg, self._current_host(), self._probe_stopped):
                                continue
                            raise RateLimitError(e.code, extract_header(getattr(e, "headers", None), "Retry-After") or None)
                    elif self._maybe_wait_probe_outage(e):
                        continue
                    if not head_succeeded:
                        try:
                            req_plain = self._create_request()
                            with urllib.request.urlopen(req_plain, timeout=12, context=self.ssl_context) as resp:
                                self._handle_redirect(resp)
                                probe_status_code = resp.getcode() or 200
                                raw_ct = resp.headers.get("Content-Type", "")
                                if raw_ct:
                                    self.content_type = raw_ct.split(";")[0].strip().lower()

                                cl = resp.headers.get("Content-Length")
                                ar = resp.headers.get("Accept-Ranges", "").lower()
                                self.total_size = int(cl) if cl and cl.isdigit() else 0
                                self.supports_ranges = (ar == "bytes") and (self.total_size > 0)
                                sample = resp.read(512)
                                if isinstance(sample, (bytes, bytearray)):
                                    probe_sniff_bytes = bytes(sample)
                                cd_fn = self._parse_filename_from_cd(resp.headers.get("Content-Disposition", ""))
                                if cd_fn:
                                    self.filename = cd_fn
                        except (ValueError, PermanentHttpError):
                            raise
                        except Exception as e_plain:
                            if isinstance(e_plain, urllib.error.HTTPError):
                                rl_cd = self._handle_probe_http_error(e_plain)
                                if rl_cd is not None:
                                    rl_attempts += 1
                                    if rl_attempts <= 2 and wait_for_host_cooldown(reg, self._current_host(), self._probe_stopped):
                                        continue
                                    raise RateLimitError(e_plain.code, extract_header(getattr(e_plain, "headers", None), "Retry-After") or None)
                            elif self._maybe_wait_probe_outage(e_plain):
                                continue
                            raise RuntimeError(f"Connection failed: {e_plain}")
            break

        # Additional defense for googlevideo.com streams: extract clen query parameter if total_size is missing
        if (self.is_googlevideo or "googlevideo.com" in self.url) and self.total_size <= 0:
            try:
                clen = urllib.parse.parse_qs(urllib.parse.urlsplit(self.url).query).get("clen")
                if clen and clen[0].isdigit():
                    self.total_size, self.supports_ranges = int(clen[0]), True
            except Exception:
                pass
        if self.is_googlevideo and self.total_size > 0:
            self.supports_ranges = True

        # Fallback filename extraction from URL if Content-Disposition was absent
        if not self.filename or os.path.isdir(self.destination_path) or self.filename in (".", "..", "download.bin"):
            try:
                parsed_path = urllib.parse.urlsplit(self.url).path
                url_fn = os.path.basename(urllib.parse.unquote(parsed_path.rstrip("/")))
                if url_fn:
                    self.filename = url_fn
            except Exception:
                pass

        if os.path.isdir(self.destination_path) or self.destination_path.endswith(("/", "\\")):
            self.destination_path = os.path.join(self.destination_path, self.filename or "download.bin")
            self.temp_dir = self.destination_path + ".sd_parts"
            for leg in (self.destination_path + ".tdm_parts", self.destination_path + ".idm_parts"):
                if os.path.isdir(leg) and not os.path.exists(self.temp_dir):
                    try:
                        os.replace(leg, self.temp_dir)
                        break
                    except Exception:
                        pass

        # HTML response safety net: abort if server returned an HTML/Cloudflare page instead of a binary file
        validate_response_not_html(
            destination_path=self.destination_path,
            filename=self.filename,
            content_type=getattr(self, "content_type", ""),
            first_bytes=probe_sniff_bytes,
            expected_range=False,
            status_code=probe_status_code,
        )

        if self.supports_ranges and self.total_size > 0:
            self.log(f"Server supports HTTP 206 Multi-threading! Total Size: {self.total_size / (1024*1024):.2f} MB ({self.total_size:,} bytes).")
        elif self.total_size > 0:
            self.log(f"Server does not support HTTP Range requests. Size: {self.total_size:,} bytes. Single-stream fallback active.")
        else:
            self.log("Server does not support HTTP Range requests and size is dynamic/unknown. Single-stream fallback active.")
