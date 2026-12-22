"""Windows-safe filename sanitization, collision resolution, and path helpers."""

from __future__ import annotations

import mimetypes
import os
from pathlib import Path
import re
import shutil
from typing import Optional

from .models import PART_SUFFIX

_ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MULTI_SPACE_RE = re.compile(r"\s+")
_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def split_filename_ext(name: str) -> tuple[str, str]:
    """Split a filename into (stem, ext) while handling dotfiles and long suffixes."""
    if name.startswith(".") and name.count(".") == 1:
        return name, ""
    stem, ext = os.path.splitext(name)
    # Guard against weird non-extension dots containing spaces or very long tails.
    if len(ext) > 20 or " " in ext:
        return name, ""
    return stem, ext


def sanitize_name(
    name: str,
    fallback_id: str = "item",
    max_len: int = 180,
) -> str:
    """Sanitize a Drive file or folder name safely for Windows, macOS, and Linux."""
    cleaned = (name or "").strip()
    cleaned = _ILLEGAL_CHARS_RE.sub("_", cleaned)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned)
    # Strip trailing dots and spaces (forbidden on Windows NTFS).
    cleaned = cleaned.rstrip(". ")
    # Prevent relative path segments.
    if cleaned in ("", ".", ".."):
        cleaned = f"unnamed_{fallback_id[:6]}"

    stem, ext = split_filename_ext(cleaned)
    # Handle Windows reserved device names (e.g. CON, NUL.txt, com1.pdf).
    if stem.rstrip(". ").upper() in _WINDOWS_RESERVED:
        stem = f"_{stem}"
        cleaned = f"{stem}{ext}"

    if len(cleaned) > max_len:
        allowed_stem = max(16, max_len - len(ext))
        stem = stem[:allowed_stem].rstrip(". ")
        if not stem:
            stem = f"unnamed_{fallback_id[:6]}"
        cleaned = f"{stem}{ext}"

    # Re-check reserved name after truncation.
    stem, ext = split_filename_ext(cleaned)
    if stem.rstrip(". ").upper() in _WINDOWS_RESERVED:
        cleaned = f"_{stem}{ext}"

    cleaned = cleaned.rstrip(". ")
    return cleaned or f"unnamed_{fallback_id[:6]}"


def ensure_extension(filename: str, ext: str) -> str:
    """Ensure filename ends with `.{ext}` (case-insensitive)."""
    clean_ext = ext.lstrip(".").lower()
    if not clean_ext:
        return filename
    target_suffix = f".{clean_ext}"
    if filename.lower().endswith(target_suffix):
        return filename
    return sanitize_name(f"{filename}{target_suffix}", max_len=180)


def guess_extension_from_mime(mime_type: Optional[str]) -> str:
    if not mime_type:
        return ""
    mime = mime_type.split(";", 1)[0].strip().lower()
    if mime in ("application/octet-stream", "binary/octet-stream", "text/html"):
        return ""
    ext = mimetypes.guess_extension(mime) or ""
    # Normalize awkward Python mimetypes outputs on Windows.
    if ext == ".jpe":
        return ".jpg"
    return ext


def with_id_suffix(sanitized_name: str, item_id: str, max_len: int = 180) -> str:
    """Append a deterministic short ID suffix before extension for collision resolution."""
    suffix = f" ({item_id[:6]})"
    stem, ext = split_filename_ext(sanitized_name)
    allowed_stem = max(8, max_len - len(ext) - len(suffix))
    stem = stem[:allowed_stem].rstrip(". ")
    return sanitize_name(f"{stem}{suffix}{ext}", fallback_id=item_id, max_len=max_len)


def resolve_unique_child_name(
    raw_name: str,
    item_id: str,
    used_lower: set[str],
    existing_assignment: Optional[str] = None,
    max_len: int = 180,
) -> str:
    """Assign a deterministic, case-insensitively unique child filename or folder name."""
    if existing_assignment:
        candidate = existing_assignment
        if candidate.lower() not in used_lower:
            used_lower.add(candidate.lower())
            return candidate

    base = sanitize_name(raw_name, fallback_id=item_id, max_len=max_len)
    if base.lower() not in used_lower:
        used_lower.add(base.lower())
        return base

    # Deterministic suffix from item_id first.
    candidate = with_id_suffix(base, item_id, max_len=max_len)
    if candidate.lower() not in used_lower:
        used_lower.add(candidate.lower())
        return candidate

    # In the extremely unlikely case of a 6-char ID prefix collision, extend further.
    for length in (8, 12, len(item_id)):
        suffix = f" ({item_id[:length]})"
        stem, ext = split_filename_ext(base)
        allowed = max(8, max_len - len(ext) - len(suffix))
        cand = sanitize_name(f"{stem[:allowed].rstrip('. ')}{suffix}{ext}", item_id, max_len)
        if cand.lower() not in used_lower:
            used_lower.add(cand.lower())
            return cand

    counter = 2
    while True:
        suffix = f" ({counter})"
        stem, ext = split_filename_ext(base)
        allowed = max(8, max_len - len(ext) - len(suffix))
        cand = sanitize_name(f"{stem[:allowed].rstrip('. ')}{suffix}{ext}", item_id, max_len)
        if cand.lower() not in used_lower:
            used_lower.add(cand.lower())
            return cand
        counter += 1


def normalize_rel_path(rel_path: str) -> str:
    """Store relative paths in SQLite using forward slashes for portability."""
    cleaned = rel_path.replace("\\", "/").strip("/")
    parts = [p for p in cleaned.split("/") if p and p not in (".", "..")]
    return "/".join(parts)


def join_rel_path(parent_rel: str, child_name: str) -> str:
    parent = normalize_rel_path(parent_rel)
    child = child_name.strip("/\\")
    if not parent:
        return child
    return f"{parent}/{child}"


def to_fs_path(path: str | os.PathLike[str]) -> str:
    """Convert a path to Windows extended-length format when approaching MAX_PATH."""
    abs_path = os.path.abspath(os.fspath(path))
    if os.name != "nt":
        return abs_path
    if abs_path.startswith("\\\\?\\"):
        return abs_path
    if len(abs_path) < 240:
        return abs_path
    if abs_path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + abs_path[2:]
    return "\\\\?\\" + abs_path


def strip_fs_prefix(path: str) -> str:
    """Remove Windows extended-length prefix for display."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def safe_resolve_dest_path(dest_root: str | os.PathLike[str], rel_path: str) -> str:
    """Resolve `rel_path` strictly inside `dest_root`, rejecting path traversal."""
    root_abs = os.path.abspath(os.fspath(dest_root))
    norm_rel = normalize_rel_path(rel_path)
    if not norm_rel:
        raise ValueError("Relative path cannot be empty")
    candidate = os.path.abspath(os.path.join(root_abs, *norm_rel.split("/")))
    try:
        common = os.path.commonpath([root_abs, candidate])
    except ValueError as exc:
        raise ValueError(f"Path escapes destination root: {rel_path}") from exc
    if os.path.normcase(common) != os.path.normcase(root_abs):
        raise ValueError(f"Path escapes destination root: {rel_path}")
    return to_fs_path(candidate)


def get_part_path(final_path: str) -> str:
    """Return the temporary partial download path for a target file."""
    return f"{to_fs_path(final_path)}{PART_SUFFIX}"


def ensure_parent_dir(file_path: str) -> None:
    parent = os.path.dirname(to_fs_path(file_path))
    if parent:
        os.makedirs(parent, exist_ok=True)


def get_default_downloads_dir() -> str:
    """Return the user's real OS Downloads folder (handles relocated Windows folders)."""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            import uuid

            folder_id = uuid.UUID("{374DE290-123F-4565-9164-39C4925E467B}").bytes_le
            buf = wintypes.LPWSTR()
            hr = ctypes.windll.shell32.SHGetKnownFolderPath(  # type: ignore[attr-defined]
                folder_id, 0, None, ctypes.byref(buf)
            )
            try:
                if hr == 0 and buf.value:
                    return os.path.normpath(buf.value)
            finally:
                if buf:
                    ctypes.windll.ole32.CoTaskMemFree(buf)  # type: ignore[attr-defined]
        except Exception:
            pass
    return os.path.join(os.path.expanduser("~"), "Downloads")


def get_free_disk_bytes(path: str | os.PathLike[str]) -> int:
    """Return free bytes on the volume hosting `path`, walking up if path doesn't exist yet."""
    probe = Path(strip_fs_prefix(os.path.abspath(os.fspath(path))))
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = shutil.disk_usage(str(probe))
    return usage.free


def format_bytes(num_bytes: Optional[int | float]) -> str:
    if num_bytes is None:
        return "—"
    value = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.2f} {unit}" if value < 10 else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


def format_duration(seconds: Optional[float]) -> str:
    if seconds is None or seconds < 0 or seconds == float("inf"):
        return "—"
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"
