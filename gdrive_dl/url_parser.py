"""Parse and normalize publicly shared Google Drive and Docs URLs."""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import parse_qs, unquote, urlparse

from .models import ItemKind, ParsedUrl

_VALID_HOSTS = {
    "drive.google.com",
    "docs.google.com",
    "drive.usercontent.google.com",
    "colab.research.google.com",
    "script.google.com",
    "jamboard.google.com",
}

_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{10,200}$")
_FOLDER_PATH_RE = re.compile(
    r"/(?:drive(?:/u/\d+)?(?:/mobile)?/folders|drive/shared-drives)/([A-Za-z0-9_-]{10,200})"
)
_FILE_PATH_RE = re.compile(r"/file(?:/u/\d+)?/d/([A-Za-z0-9_-]{10,200})")
_COLAB_PATH_RE = re.compile(r"/drive/([A-Za-z0-9_-]{10,200})")
_APP_D_PATH_RE = re.compile(r"/d/([A-Za-z0-9_-]{10,200})")
_DOCS_PATH_RE = re.compile(
    r"/(document|spreadsheets|presentation|drawings|forms|maps)(?:/u/\d+)?/d/(?:e/)?([A-Za-z0-9_-]{10,200})"
)


def _extract_resource_key(query_params: dict[str, list[str]]) -> Optional[str]:
    for key, values in query_params.items():
        if key.lower() == "resourcekey" and values:
            val = values[0].strip()
            if val:
                return val
    return None


def build_canonical_url(
    item_id: str,
    kind: ItemKind,
    resource_key: Optional[str] = None,
) -> str:
    if kind == ItemKind.FOLDER:
        base = f"https://drive.google.com/drive/folders/{item_id}"
    elif kind == ItemKind.GOOGLE_DOC:
        base = f"https://docs.google.com/document/d/{item_id}/edit"
    elif kind == ItemKind.GOOGLE_SHEET:
        base = f"https://docs.google.com/spreadsheets/d/{item_id}/edit"
    elif kind == ItemKind.GOOGLE_SLIDE:
        base = f"https://docs.google.com/presentation/d/{item_id}/edit"
    elif kind == ItemKind.GOOGLE_DRAWING:
        base = f"https://docs.google.com/drawings/d/{item_id}/edit"
    elif kind == ItemKind.FILE:
        base = f"https://drive.google.com/file/d/{item_id}/view"
    else:
        base = f"https://drive.google.com/open?id={item_id}"

    if resource_key:
        sep = "&" if "?" in base else "?"
        return f"{base}{sep}resourcekey={resource_key}"
    return base


def _clean_token(raw: str) -> str:
    token = raw.strip().strip("\"'<>[]()")
    # Strip trailing punctuation commonly included when copying URLs from chat/docs.
    while token and token[-1] in ",;":
        token = token[:-1]
    return token


def parse_drive_url(raw_url: str) -> Optional[ParsedUrl]:
    """Parse a single Google Drive or Google Docs URL.

    Returns None if the input is not a recognized Google Drive/Docs share URL.
    """
    cleaned = _clean_token(raw_url)
    if not cleaned:
        return None

    # Allow schemeless pasted URLs like "drive.google.com/drive/folders/..."
    if not re.match(r"^https?://", cleaned, re.IGNORECASE):
        if any(cleaned.lower().startswith(h) for h in _VALID_HOSTS):
            cleaned = "https://" + cleaned
        else:
            return None

    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if host not in _VALID_HOSTS:
        return None

    path = unquote(parsed.path or "")
    qs = parse_qs(parsed.query, keep_blank_values=False)
    resource_key = _extract_resource_key(qs)

    # 1. Folder URLs on drive.google.com
    m = _FOLDER_PATH_RE.search(path)
    if m:
        item_id = m.group(1)
        return ParsedUrl(
            original_url=cleaned,
            item_id=item_id,
            kind=ItemKind.FOLDER,
            resource_key=resource_key,
            canonical_url=build_canonical_url(item_id, ItemKind.FOLDER, resource_key),
        )

    # 2. File viewer URLs: /file/d/<ID>/...
    m = _FILE_PATH_RE.search(path)
    if m:
        item_id = m.group(1)
        return ParsedUrl(
            original_url=cleaned,
            item_id=item_id,
            kind=ItemKind.FILE,
            resource_key=resource_key,
            canonical_url=build_canonical_url(item_id, ItemKind.FILE, resource_key),
        )

    # 2b. Google Colab notebooks hosted on Drive: colab.research.google.com/drive/<ID>
    if host == "colab.research.google.com":
        m = _COLAB_PATH_RE.search(path)
        if m:
            item_id = m.group(1)
            return ParsedUrl(
                original_url=cleaned,
                item_id=item_id,
                kind=ItemKind.FILE,
                resource_key=resource_key,
                canonical_url=build_canonical_url(item_id, ItemKind.FILE, resource_key),
            )
        return None

    # 2c. Web-only Google apps (Apps Script / Jamboard) -> save clickable .url shortcut.
    if host in ("script.google.com", "jamboard.google.com"):
        m = _APP_D_PATH_RE.search(path)
        if m:
            item_id = m.group(1)
            canonical = (
                f"https://script.google.com/d/{item_id}/edit"
                if host == "script.google.com"
                else f"https://jamboard.google.com/d/{item_id}/edit"
            )
            return ParsedUrl(
                original_url=cleaned,
                item_id=item_id,
                kind=ItemKind.UNSUPPORTED,
                resource_key=resource_key,
                canonical_url=canonical,
            )
        return None

    # 3. Google Workspace URLs on docs.google.com
    if host == "docs.google.com":
        m = _DOCS_PATH_RE.search(path)
        if m:
            doc_type, item_id = m.group(1), m.group(2)
            type_map = {
                "document": ItemKind.GOOGLE_DOC,
                "spreadsheets": ItemKind.GOOGLE_SHEET,
                "presentation": ItemKind.GOOGLE_SLIDE,
                "drawings": ItemKind.GOOGLE_DRAWING,
                "forms": ItemKind.UNSUPPORTED,
                "maps": ItemKind.UNSUPPORTED,
            }
            kind = type_map.get(doc_type, ItemKind.UNSUPPORTED)
            return ParsedUrl(
                original_url=cleaned,
                item_id=item_id,
                kind=kind,
                resource_key=resource_key,
                canonical_url=build_canonical_url(item_id, kind, resource_key),
            )
        # Legacy docs.google.com/uc?id=...
        if path.rstrip("/").endswith("/uc") and "id" in qs:
            item_id = qs["id"][0].strip()
            if _ID_PATTERN.match(item_id):
                return ParsedUrl(
                    original_url=cleaned,
                    item_id=item_id,
                    kind=ItemKind.FILE,
                    resource_key=resource_key,
                    canonical_url=build_canonical_url(item_id, ItemKind.FILE, resource_key),
                )
        return None

    # 4. Query-based endpoints on drive.google.com / drive.usercontent.google.com
    if "id" in qs:
        item_id = qs["id"][0].strip()
        if _ID_PATTERN.match(item_id):
            lower_path = path.lower()
            if "embeddedfolderview" in lower_path or "folderview" in lower_path:
                kind = ItemKind.FOLDER
            elif host == "drive.usercontent.google.com" or lower_path.endswith("/uc"):
                kind = ItemKind.FILE
            elif lower_path.endswith("/open"):
                kind = ItemKind.AUTO
            else:
                kind = ItemKind.AUTO
            return ParsedUrl(
                original_url=cleaned,
                item_id=item_id,
                kind=kind,
                resource_key=resource_key,
                canonical_url=build_canonical_url(item_id, kind, resource_key),
            )

    return None


def parse_urls_from_text(text: str) -> tuple[list[ParsedUrl], list[str]]:
    """Extract, validate, and deduplicate Google Drive/Docs URLs from free-form text.

    Supports newline-, whitespace-, and comma-separated URLs. Lines starting
    with '#' are ignored as comments.

    Returns (parsed_urls, invalid_tokens).
    """
    parsed_by_id: dict[str, ParsedUrl] = {}
    order: list[str] = []
    invalid: list[str] = []

    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Split on commas or whitespace, while preserving commas inside URLs rarely used.
        tokens = [t for t in re.split(r"[\s,]+", stripped) if t]
        for token in tokens:
            item = parse_drive_url(token)
            if item is None:
                invalid.append(token)
                continue
            existing = parsed_by_id.get(item.item_id)
            if existing is None:
                parsed_by_id[item.item_id] = item
                order.append(item.item_id)
            else:
                # Prefer specific kind over AUTO, and preserve resource_key if missing.
                if existing.kind == ItemKind.AUTO and item.kind != ItemKind.AUTO:
                    existing.kind = item.kind
                if not existing.resource_key and item.resource_key:
                    existing.resource_key = item.resource_key
                existing.canonical_url = build_canonical_url(
                    existing.item_id, existing.kind, existing.resource_key
                )

    return [parsed_by_id[i] for i in order], invalid
