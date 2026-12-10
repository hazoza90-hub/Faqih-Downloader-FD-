"""
HTTP response guard: HTML/Cloudflare challenge detection and permanent vs rate-limit HTTP classification.
"""
import os
from typing import Any, Optional

HTML_ALLOWED_EXTENSIONS = {
    ".html",
    ".htm",
    ".xhtml",
    ".shtml",
    ".mhtml",
    ".txt",
    ".xml",
    ".svg",
}

HTML_PROTECTION_MESSAGE = (
    "Link is protected by a web/HTML verification page (e.g. Cloudflare) and does not "
    "return a direct media file (Server returned a web page (HTML), not a file)"
)

_HTML_PREFIXES = (
    b"<!doctype html",
    b"<html",
    b"<head",
    b"<title",
    b"<body",
)

_CLOUDFLARE_MARKERS = (
    b"just a moment",
    b"cf-browser-verification",
    b"/cdn-cgi/challenge-platform",
)


class HtmlProtectionError(RuntimeError):
    """Raised when a non-HTML target receives an HTML or Cloudflare verification page."""


class PermanentHttpError(RuntimeError):
    """Raised on non-retryable HTTP errors (e.g. 401, 403, 404, 410)."""

    def __init__(self, status_code: int, reason: str = "") -> None:
        self.status_code = int(status_code)
        self.reason = str(reason or "")
        detail = f" {self.reason}" if self.reason else ""
        if self.status_code in (401, 403, 410):
            msg = f"HTTP {self.status_code}:{detail} (Expired or Forbidden Link)"
        else:
            msg = f"HTTP {self.status_code}:{detail} (Permanent HTTP error)"
        super().__init__(msg)


class RateLimitError(RuntimeError):
    """Raised on HTTP 429/503 throttling responses carrying optional Retry-After metadata."""

    def __init__(self, status_code: int, retry_after: Optional[str] = None) -> None:
        self.status_code = int(status_code)
        self.retry_after = retry_after if isinstance(retry_after, str) else None
        super().__init__(f"HTTP {self.status_code} rate limit")


def is_html_target(filename_or_path: str) -> bool:
    """Returns True only if the target file extension is an explicit HTML/text/XML document."""
    if not isinstance(filename_or_path, str) or not filename_or_path.strip():
        return False
    base = os.path.basename(filename_or_path.strip())
    ext = os.path.splitext(base)[1].lower()
    return ext in HTML_ALLOWED_EXTENSIONS


def is_html_content_type(content_type: str) -> bool:
    """Returns True if normalized MIME Content-Type is HTML or XHTML."""
    if not isinstance(content_type, str):
        return False
    mime = content_type.split(";")[0].strip().lower()
    return mime in ("text/html", "application/xhtml+xml")


def looks_like_html_payload(sample: bytes) -> bool:
    """Inspects up to the first 512 bytes for HTML tags or Cloudflare challenge markers."""
    if not isinstance(sample, (bytes, bytearray, memoryview)) or not sample:
        return False
    head = bytes(sample[:512])
    while True:
        stripped = head.lstrip(b" \t\r\n\f\v")
        if stripped.startswith(b"\xef\xbb\xbf"):
            head = stripped[3:]
            continue
        head = stripped
        break
    if not head:
        return False

    lowered = head.lower()
    if any(lowered.startswith(prefix) for prefix in _HTML_PREFIXES):
        return True
    if b"<!doctype html" in lowered:
        return True
    if any(marker in lowered for marker in _CLOUDFLARE_MARKERS):
        return True
    if lowered.startswith(b"<") and any(tag in lowered for tag in (b"<html", b"<head", b"<title", b"<body")):
        return True
    return False


def validate_response_not_html(
    destination_path: str,
    filename: str,
    content_type: str,
    first_bytes: bytes = b"",
    expected_range: bool = False,
    status_code: int = 200,
) -> None:
    """
    Validates that a non-HTML download target did not receive an HTML or Cloudflare challenge page.
    Raises HtmlProtectionError before any bytes are written to disk.
    """
    target = filename or destination_path
    if is_html_target(target):
        return
    html_ct = is_html_content_type(content_type)
    html_body = looks_like_html_payload(first_bytes)
    if html_ct or html_body:
        if expected_range and status_code == 200:
            raise HtmlProtectionError(HTML_PROTECTION_MESSAGE)
        raise HtmlProtectionError(HTML_PROTECTION_MESSAGE)


def extract_header(obj: Any, name: str) -> str:
    """Safely extracts a string HTTP header from a response, wrapper, or headers mapping."""
    if obj is None or not name:
        return ""
    val = None
    getheader = getattr(obj, "getheader", None)
    if callable(getheader):
        try:
            val = getheader(name)
        except Exception:
            val = None
    if not isinstance(val, str):
        headers = getattr(obj, "headers", obj)
        getter = getattr(headers, "get", None)
        if callable(getter):
            try:
                val = getter(name)
            except Exception:
                val = None
    return val if isinstance(val, str) else ""


def classify_http_status(
    status_code: int,
    retry_after: Optional[str] = None,
    reason: str = "",
) -> None:
    """Raises RateLimitError, PermanentHttpError, or RuntimeError for non-200/206 status codes."""
    code = int(status_code)
    if code in (200, 206):
        return
    if code in (429, 503):
        raise RateLimitError(code, retry_after)
    if code in (401, 403, 404, 410):
        raise PermanentHttpError(code, reason)
    raise RuntimeError(f"Unexpected HTTP status {code}")


def normalize_http_error(exc: BaseException) -> BaseException:
    """Closes urllib HTTPError and converts 429/503 or 401/403/404/410 into typed guard errors."""
    import urllib.error
    if not isinstance(exc, urllib.error.HTTPError):
        return exc
    exc.close()
    if exc.code in (429, 503):
        return RateLimitError(exc.code, extract_header(getattr(exc, "headers", None), "Retry-After"))
    if exc.code in (401, 403, 404, 410):
        return PermanentHttpError(exc.code, getattr(exc, "reason", ""))
    return exc
