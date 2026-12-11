"""
Batch Manifest Parser (JSON / CSV / TXT) with strict Windows path sanitization,
subfolder preservation, traversal protection, and deterministic deduplication.
"""
import csv
import io
import json
import os
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set

from ..utils.url_utils import derive_download_filename

_INVALID_WIN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_DUP_SUFFIX_RE = re.compile(r"^(.*?)\s*\((\d+)\)$")
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *{f"COM{i}" for i in range(1, 10)},
    *{f"LPT{i}" for i in range(1, 10)},
}


@dataclass
class BatchManifestItem:
    """Normalized batch download item produced from a manifest file."""
    url: str
    destination_path: str
    filename: str
    relative_folder: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    expected_size: int = 0
    title: str = ""


def sanitize_filename_component(name: str, fallback: str = "download.bin", max_len: int = 160) -> str:
    """Sanitizes a single Windows filename or folder segment, blocking reserved device names."""
    raw = str(name or "").strip()
    if "/" in raw or "\\" in raw:
        raw = os.path.basename(raw.replace("\\", "/").rstrip("/"))
    cleaned = _INVALID_WIN_CHARS_RE.sub("_", raw).strip().rstrip(". ")
    if not cleaned or cleaned in (".", ".."):
        return fallback

    stem, ext = os.path.splitext(cleaned)
    stem_clean = stem.rstrip(". ")
    if not stem_clean and ext:
        stem_clean = "_"
    if stem_clean.upper() in _WINDOWS_RESERVED:
        stem_clean = f"_{stem_clean}"

    limit = max(8, int(max_len))
    if len(stem_clean) + len(ext) > limit:
        keep_ext = ext[: max(0, limit - 4)]
        keep_stem = stem_clean[: max(1, limit - len(keep_ext))].rstrip(". ") or "_"
        return f"{keep_stem}{keep_ext}"
    return f"{stem_clean}{ext}"


def sanitize_relative_folder(folder: str) -> str:
    """Normalizes a relative subfolder path, stripping drive letters, leading slashes, and '..' traversals."""
    if not isinstance(folder, str) or not folder.strip():
        return ""
    text = folder.strip().replace("\\", "/")
    text = re.sub(r"^[A-Za-z]:", "", text).lstrip("/")
    safe_parts: List[str] = []
    for seg in text.split("/"):
        seg_s = seg.strip()
        if not seg_s or seg_s in (".", ".."):
            continue
        clean_seg = sanitize_filename_component(seg_s, fallback="", max_len=80)
        if clean_seg and clean_seg not in (".", ".."):
            safe_parts.append(clean_seg)
    return os.path.join(*safe_parts) if safe_parts else ""


def is_path_within_base(base_dir: str, target_path: str) -> bool:
    """Verifies target_path resides strictly inside base_dir (no path traversal)."""
    try:
        abs_base = os.path.normcase(os.path.abspath(base_dir))
        abs_target = os.path.normcase(os.path.abspath(target_path))
        return os.path.commonpath([abs_base, abs_target]) == abs_base
    except Exception:
        return False


def clamp_destination_path(dest_path: str, base_dir: Optional[str] = None, max_path_len: int = 235) -> str:
    """Clamps destination path length to stay safely under Windows MAX_PATH while preserving extension."""
    abs_dest = os.path.abspath(dest_path)
    if len(abs_dest) <= max_path_len:
        return abs_dest

    dirname, filename = os.path.split(abs_dest)
    stem, ext = os.path.splitext(filename)
    avail = max(12, max_path_len - len(dirname) - 1)
    if avail < len(filename):
        keep_ext = ext[: max(0, avail - 4)]
        keep_stem = stem[: max(1, avail - len(keep_ext))].rstrip(". ") or "_"
        abs_dest = os.path.join(dirname, f"{keep_stem}{keep_ext}")

    if len(abs_dest) > max_path_len and base_dir:
        abs_base = os.path.abspath(base_dir)
        rel = os.path.relpath(abs_dest, abs_base)
        parts = rel.split(os.sep)
        if len(parts) > 1:
            fname = parts[-1]
            folders = [p[:32].rstrip(". ") or "_" for p in parts[:-1]]
            abs_dest = os.path.join(abs_base, *folders, fname)
    return abs_dest


def _norm_dedup_key(path: str) -> str:
    """Returns a canonical case-insensitive path key for cross-platform deduplication."""
    return os.path.normcase(os.path.abspath(path)).lower()


def deduplicate_destination_path(
    dest_path: str,
    reserved_lower: Set[str],
    check_disk: bool = True,
    max_path_len: int = 235,
) -> str:
    """
    Returns a deterministic collision-free path ('lesson (2).mp3', 'lesson (3).mp3', ...)
    checking both `reserved_lower` and existing files on disk without mutating directories.
    """
    cand = clamp_destination_path(dest_path, max_path_len=max_path_len)

    def _taken(p: str) -> bool:
        key = _norm_dedup_key(p)
        if key in reserved_lower:
            return True
        if check_disk and os.path.exists(p):
            reserved_lower.add(key)
            return True
        return False

    if not _taken(cand):
        reserved_lower.add(_norm_dedup_key(cand))
        return cand

    dirname, filename = os.path.split(cand)
    stem, ext = os.path.splitext(filename)
    match = _DUP_SUFFIX_RE.match(stem)
    if match:
        root_stem = match.group(1).rstrip() or "_"
        counter = int(match.group(2)) + 1
    else:
        root_stem = stem
        counter = 2

    while True:
        suffix = f" ({counter})"
        avail_stem = max(1, max_path_len - len(dirname) - 1 - len(suffix) - len(ext))
        trimmed_root = root_stem[:avail_stem].rstrip(". ") or "_"
        next_cand = os.path.join(dirname, f"{trimmed_root}{suffix}{ext}")
        if not _taken(next_cand):
            reserved_lower.add(_norm_dedup_key(next_cand))
            return next_cand
        counter += 1


def _is_valid_http_url(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    u = url.strip()
    if not u:
        return False
    try:
        parsed = urllib.parse.urlsplit(u)
        return parsed.scheme.lower() in ("http", "https", "ftp") and bool(parsed.netloc)
    except Exception:
        return False


def _parse_expected_size(val: Any) -> int:
    try:
        return max(0, int(val)) if val not in (None, "") else 0
    except Exception:
        return 0


def _build_manifest_item(
    raw: Dict[str, Any],
    base_dir: str,
    reserved_lower: Set[str],
    check_disk: bool = True,
) -> Optional[BatchManifestItem]:
    url = str(raw.get("url") or "").strip()
    if not _is_valid_http_url(url):
        return None

    raw_dest = str(raw.get("destination_path") or "").strip()
    raw_folder = str(raw.get("relative_folder") or raw.get("folder") or raw.get("subfolder") or "").strip()
    raw_fn = str(raw.get("filename") or "").strip()
    raw_title = str(raw.get("title") or "").strip()
    expected_size = _parse_expected_size(raw.get("expected_size") if raw.get("expected_size") not in (None, "") else raw.get("size"))

    raw_hdrs = raw.get("headers")
    headers: Dict[str, str] = {}
    if isinstance(raw_hdrs, dict):
        headers = {str(k): str(v) for k, v in raw_hdrs.items() if k is not None and v is not None}

    rel_folder = sanitize_relative_folder(raw_folder)
    derived_fn = raw_fn or derive_download_filename(url)
    clean_fn = sanitize_filename_component(derived_fn, fallback="download.bin")

    if raw_dest:
        dest_dir = os.path.dirname(os.path.abspath(raw_dest))
        dest_fn = sanitize_filename_component(os.path.basename(raw_dest) or clean_fn, fallback=clean_fn)
        candidate = os.path.join(dest_dir, dest_fn)
        final_dest = deduplicate_destination_path(candidate, reserved_lower, check_disk=check_disk)
    else:
        abs_base = os.path.abspath(base_dir)
        target_dir = os.path.join(abs_base, rel_folder) if rel_folder else abs_base
        candidate = clamp_destination_path(os.path.join(target_dir, clean_fn), base_dir=abs_base)
        if not is_path_within_base(abs_base, candidate):
            raise ValueError(f"Manifest path escapes base directory: {raw_folder or clean_fn}")
        final_dest = deduplicate_destination_path(candidate, reserved_lower, check_disk=check_disk)

    return BatchManifestItem(
        url=url,
        destination_path=final_dest,
        filename=os.path.basename(final_dest),
        relative_folder=rel_folder,
        headers=headers,
        expected_size=expected_size,
        title=raw_title,
    )


def _iter_raw_records(content: str, fmt: str) -> List[Dict[str, Any]]:
    fmt_lo = (fmt or "").strip().lower().lstrip(".")
    if fmt_lo == "json":
        data = json.loads(content)
        if isinstance(data, dict):
            entries = data.get("items") if isinstance(data.get("items"), list) else data.get("downloads")
            if not isinstance(entries, list):
                raise ValueError("JSON manifest object must contain an 'items' or 'downloads' list")
        elif isinstance(data, list):
            entries = data
        else:
            raise ValueError("JSON manifest must be a list or an object with 'items'/'downloads'")
        records: List[Dict[str, Any]] = []
        for entry in entries:
            if isinstance(entry, str):
                records.append({"url": entry})
            elif isinstance(entry, dict):
                records.append(entry)
        return records

    if fmt_lo == "csv":
        reader = csv.DictReader(io.StringIO(content))
        if not reader.fieldnames:
            return []
        norm_fields = [str(f or "").strip().lower() for f in reader.fieldnames]
        records = []
        for row in reader:
            mapped = {norm_fields[i]: val for i, val in enumerate(row.values()) if i < len(norm_fields)}
            records.append(mapped)
        return records

    records = []
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "\t" in stripped:
            parts = [p.strip() for p in stripped.split("\t")]
            rec: Dict[str, Any] = {"url": parts[0]}
            if len(parts) >= 2 and parts[1]:
                rec["relative_folder"] = parts[1]
            if len(parts) >= 3 and parts[2]:
                rec["filename"] = parts[2]
            records.append(rec)
        else:
            records.append({"url": stripped})
    return records


def parse_manifest_content(
    content: str,
    fmt: str,
    base_dir: str,
    existing_reserved: Optional[Iterable[str]] = None,
    check_disk: bool = True,
) -> List[BatchManifestItem]:
    """Parses JSON/CSV/TXT manifest content into sanitized, deduplicated BatchManifestItem records."""
    reserved: Set[str] = {_norm_dedup_key(p) for p in (existing_reserved or ()) if p}
    records = _iter_raw_records(content, fmt)
    items: List[BatchManifestItem] = []
    for rec in records:
        item = _build_manifest_item(rec, base_dir=base_dir, reserved_lower=reserved, check_disk=check_disk)
        if item is not None:
            items.append(item)
    return items


def parse_manifest_file(
    manifest_path: str,
    base_dir: str,
    existing_reserved: Optional[Iterable[str]] = None,
    check_disk: bool = True,
) -> List[BatchManifestItem]:
    """Reads a JSON, CSV, or TXT manifest file (UTF-8 / BOM safe) and parses all valid items."""
    ext = os.path.splitext(manifest_path)[1].lower().lstrip(".")
    with open(manifest_path, "r", encoding="utf-8-sig") as f:
        content = f.read()

    if ext in ("json", "csv"):
        fmt = ext
    elif ext in ("txt", "lst", "urls"):
        fmt = "txt"
    else:
        lead = content.lstrip()
        fmt = "json" if lead.startswith(("[", "{")) else ("csv" if lead.lower().startswith("url,") else "txt")

    return parse_manifest_content(
        content=content,
        fmt=fmt,
        base_dir=base_dir,
        existing_reserved=existing_reserved,
        check_disk=check_disk,
    )
