"""Google Drive public client: multi-strategy folder listing, probing, and HTML inspection."""

from __future__ import annotations

import json
import re
from typing import Optional
from urllib.parse import parse_qs, unquote, urljoin, urlparse

from bs4 import BeautifulSoup
import requests
from urllib3.exceptions import HTTPError as Urllib3HTTPError, ProtocolError

from .models import (
    AccessDeniedError,
    CaptchaRequiredError,
    DEFAULT_USER_AGENT,
    FolderListing,
    ItemKind,
    MIME_TO_KIND,
    NotFoundError,
    QuotaExceededError,
    RateLimitError,
    RemoteEntry,
    TransientNetworkError,
)
from .url_parser import parse_drive_url

_DRIVE_IVD_RE = re.compile(
    r"""(?:window\s*\[\s*['"]_DRIVE_ivd['"]\s*\]|['"]_DRIVE_ivd['"])\s*=\s*(['"])(.*?)(?<!\\)\1""",
    re.DOTALL,
)
_JS_ESCAPE_RE = re.compile(r"\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|['\"\\/bfnrt])")
_SIMPLE_ESCAPES = {
    "'": "'",
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}
_CONTENT_DISP_UTF8_RE = re.compile(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)")
_CONTENT_DISP_BASIC_RE = re.compile(r'filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;]+)')
_CONTENT_RANGE_RE = re.compile(r"bytes\s+(?:(\d+)-(\d+)|\*)/(\d+|\*)", re.IGNORECASE)
_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,200}$")
_QUOTA_MARKERS = (
    "too many users have viewed or downloaded this file recently",
    "download quota exceeded",
    "can't view or download this file at this time",
    "cannot view or download this file at this time",
    "sorry, you can&#39;t view or download",
    "quota exceeded",
)
_ACCESS_MARKERS = (
    "you need access",
    "request access",
    "you don't have access",
    "sign in to continue to google drive",
    "accounts.google.com/servicelogin",
)
_NOT_FOUND_MARKERS = (
    "sorry, the file you have requested does not exist",
    "sorry, unable to open the file at this time",
    "the requested url was not found",
    "make sure that you have the correct url and the file exists",
)
_CAPTCHA_MARKERS = (
    "our systems have detected unusual traffic",
    "unusual traffic from your computer network",
    "g-recaptcha",
    "verify you are human",
)


def decode_js_string_literal(raw: str) -> str:
    """Safely decode JavaScript string escapes without using eval/exec."""

    def _replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if token.startswith("x"):
            return chr(int(token[1:], 16))
        if token.startswith("u"):
            return chr(int(token[1:], 16))
        return _SIMPLE_ESCAPES.get(token, token)

    return _JS_ESCAPE_RE.sub(_replace, raw)


def parse_content_disposition_filename(header_value: Optional[str]) -> Optional[str]:
    """Extract and decode filename from Content-Disposition header (RFC 5987 + basic)."""
    if not header_value:
        return None
    m = _CONTENT_DISP_UTF8_RE.search(header_value)
    if m:
        return unquote(m.group(1).strip()).strip()
    m = _CONTENT_DISP_BASIC_RE.search(header_value)
    if m:
        raw = (m.group(1) or m.group(2) or "").strip().strip('"')
        # Requests occasionally decodes non-ASCII HTTP header bytes as latin-1.
        try:
            if any(ord(ch) > 127 for ch in raw):
                raw = raw.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
        return raw.strip() or None
    return None


def parse_content_range(header_value: Optional[str]) -> tuple[Optional[int], Optional[int], Optional[int]]:
    """Parse HTTP Content-Range -> (start, end, total). Any unknown part is None."""
    if not header_value:
        return None, None, None
    m = _CONTENT_RANGE_RE.search(header_value)
    if not m:
        return None, None, None
    start = int(m.group(1)) if m.group(1) is not None else None
    end = int(m.group(2)) if m.group(2) is not None else None
    total = int(m.group(3)) if m.group(3) != "*" else None
    return start, end, total


def parse_retry_after(header_value: Optional[str]) -> Optional[float]:
    if not header_value:
        return None
    raw = header_value.strip()
    if raw.isdigit():
        return float(min(300, int(raw)))
    return None


def _is_login_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "accounts.google.com" or "/sorry/" in url.lower()


def classify_html_page(html_text: str, final_url: str = "") -> str:
    """Classify an HTML response body from Google Drive.

    Returns one of: 'captcha', 'quota', 'access_denied', 'not_found', 'confirm', 'other'.
    """
    lower_url = (final_url or "").lower()
    if "/sorry/" in lower_url:
        return "captcha"
    if "accounts.google.com" in lower_url:
        return "access_denied"

    lower = (html_text or "").lower()
    if any(marker in lower for marker in _CAPTCHA_MARKERS):
        return "captcha"
    if (
        'id="download-form"' in lower
        or "id='download-form'" in lower
        or 'id="uc-download-link"' in lower
        or "id='uc-download-link'" in lower
        or ("download anyway" in lower and "confirm=" in lower)
    ):
        return "confirm"
    if any(marker in lower for marker in _QUOTA_MARKERS):
        return "quota"
    if any(marker in lower for marker in _NOT_FOUND_MARKERS):
        return "not_found"
    if any(marker in lower for marker in _ACCESS_MARKERS):
        return "access_denied"
    return "other"


def extract_confirm_request(
    html_text: str, response_url: str
) -> Optional[tuple[str, dict[str, str]]]:
    """Extract the follow-up download URL and query params from Drive's virus-scan page."""
    soup = BeautifulSoup(html_text, "html.parser")
    form = soup.find("form", id="download-form")
    if form and form.get("action"):
        action_url = urljoin(response_url, form["action"])
        params: dict[str, str] = {}
        for inp in form.find_all("input"):
            name = inp.get("name")
            if name:
                params[name] = inp.get("value", "")
        return action_url, params

    link = soup.find("a", id="uc-download-link")
    if link and link.get("href"):
        return urljoin(response_url, link["href"]), {}

    # Fallback: search for any anchor with confirm= in href.
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"]
        if "confirm=" in href and ("download" in href or "/uc?" in href):
            return urljoin(response_url, href), {}

    return None


def _kind_from_mime(mime_type: str) -> ItemKind:
    if not mime_type:
        return ItemKind.FILE
    if mime_type in MIME_TO_KIND:
        return MIME_TO_KIND[mime_type]
    if mime_type.startswith("application/vnd.google-apps."):
        return ItemKind.UNSUPPORTED
    return ItemKind.FILE


def _safe_int(value: object) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def parse_drive_ivd(html_text: str) -> tuple[Optional[str], list[RemoteEntry]]:
    """Parse window['_DRIVE_ivd'] metadata embedded inside Drive folder HTML."""
    title = _extract_clean_title(html_text)
    match = _DRIVE_IVD_RE.search(html_text or "")
    if not match:
        return title, []
    decoded = decode_js_string_literal(match.group(2))
    try:
        data = json.loads(decoded)
    except json.JSONDecodeError:
        return title, []

    if not isinstance(data, list) or not data:
        return title, []

    raw_items = data[0] if isinstance(data[0], list) else []
    entries: list[RemoteEntry] = []
    seen: set[str] = set()
    for row in raw_items:
        if not isinstance(row, list) or len(row) < 4:
            continue
        item_id = row[0] if isinstance(row[0], str) else None
        name = row[2] if isinstance(row[2], str) else None
        mime_type = row[3] if isinstance(row[3], str) else ""
        if not item_id or not _ITEM_ID_RE.match(item_id) or not name:
            continue
        if item_id in seen:
            continue
        seen.add(item_id)

        kind = _kind_from_mime(mime_type)
        size = _safe_int(row[13]) if len(row) > 13 else None
        if kind in (
            ItemKind.FOLDER,
            ItemKind.GOOGLE_DOC,
            ItemKind.GOOGLE_SHEET,
            ItemKind.GOOGLE_SLIDE,
            ItemKind.GOOGLE_DRAWING,
            ItemKind.UNSUPPORTED,
        ):
            size = None

        target_id: Optional[str] = None
        target_mime: Optional[str] = None
        if kind == ItemKind.SHORTCUT:
            # Defensively search known nested shortcut metadata slots.
            for idx in (4, 15, 24, 34, 44):
                if idx < len(row) and isinstance(row[idx], list):
                    for candidate in row[idx]:
                        if isinstance(candidate, str) and _ITEM_ID_RE.match(candidate) and candidate != item_id:
                            target_id = candidate
                            break
                        if isinstance(candidate, list) and len(candidate) >= 2:
                            if isinstance(candidate[0], str) and _ITEM_ID_RE.match(candidate[0]):
                                target_id = candidate[0]
                            if isinstance(candidate[1], str) and "/" in candidate[1]:
                                target_mime = candidate[1]
                    if target_id:
                        break
            if target_mime:
                kind = _kind_from_mime(target_mime)

        entries.append(
            RemoteEntry(
                item_id=item_id,
                name=name,
                kind=kind,
                mime_type=mime_type,
                size=size,
                target_id=target_id,
                target_mime_type=target_mime,
            )
        )
    return title, entries


def _extract_clean_title(html_text: str) -> Optional[str]:
    soup = BeautifulSoup(html_text or "", "html.parser")
    if soup.title and soup.title.string:
        raw = soup.title.string.strip()
        for suffix in (" - Google Drive", " – Google Drive", " - Google Docs", " - Google Sheets", " - Google Slides"):
            if raw.endswith(suffix):
                raw = raw[: -len(suffix)].strip()
        return raw or None
    return None


_ICON_GOOGLE_MIME_RE = re.compile(r"(application/vnd\.google-apps\.[a-z0-9_.-]+)")


def _kind_from_icon_hint(entry_div) -> Optional[ItemKind]:
    img = entry_div.find("img")
    if not img:
        return None
    src = (img.get("src") or "").lower()
    alt = (img.get("alt") or "").lower()
    m_mime = _ICON_GOOGLE_MIME_RE.search(src)
    if m_mime:
        return _kind_from_mime(m_mime.group(1))
    combined = f"{src} {alt}"
    if "folder" in combined:
        return ItemKind.FOLDER
    if "document" in combined or "vnd.google-apps.document" in combined:
        return ItemKind.GOOGLE_DOC
    if "spreadsheet" in combined or "vnd.google-apps.spreadsheet" in combined:
        return ItemKind.GOOGLE_SHEET
    if "presentation" in combined or "vnd.google-apps.presentation" in combined:
        return ItemKind.GOOGLE_SLIDE
    if "drawing" in combined or "vnd.google-apps.drawing" in combined:
        return ItemKind.GOOGLE_DRAWING
    if (
        "vnd.google-apps.form" in combined
        or "google-apps.form" in combined
        or "icon_1_form" in combined
        or re.search(r"\bgoogle forms?\b", alt)
    ):
        return ItemKind.UNSUPPORTED
    return None


def parse_embedded_folder_view(
    html_text: str, folder_id: str
) -> tuple[Optional[str], list[RemoteEntry], bool]:
    """Parse Google Drive's `embeddedfolderview` HTML.

    Returns (title, entries, markup_recognized).
    """
    soup = BeautifulSoup(html_text or "", "html.parser")
    title = _extract_clean_title(html_text)
    container = soup.find(class_="flip-entries") or soup.find(id="flip-entries")
    entry_divs = soup.find_all("div", class_="flip-entry")
    if not container and not entry_divs:
        return title, [], False

    entries: list[RemoteEntry] = []
    seen: set[str] = set()
    for div in entry_divs:
        div_id = div.get("id") or ""
        item_id = div_id[6:] if div_id.startswith("entry-") else ""
        link = div.find("a", href=True)
        href = link["href"] if link else ""
        parsed = parse_drive_url(href) if href else None
        resource_key: Optional[str] = None
        kind = ItemKind.AUTO
        if parsed:
            if not item_id:
                item_id = parsed.item_id
            resource_key = parsed.resource_key
            kind = parsed.kind
        elif href:
            qs = parse_qs(urlparse(href).query)
            if not item_id and "id" in qs:
                item_id = qs["id"][0]
            if "resourcekey" in qs:
                resource_key = qs["resourcekey"][0]

        if not item_id or not _ITEM_ID_RE.match(item_id) or item_id == folder_id:
            continue
        if item_id in seen:
            continue
        seen.add(item_id)

        title_div = div.find("div", class_="flip-entry-title")
        name = title_div.get_text() if title_div else ""
        name = name.strip() or f"item_{item_id[:8]}"

        mime_hint = ""
        img = div.find("img")
        if img:
            m_src = _ICON_GOOGLE_MIME_RE.search((img.get("src") or "").lower())
            if m_src:
                mime_hint = m_src.group(1)
        if kind == ItemKind.AUTO:
            hint = _kind_from_icon_hint(div)
            if hint is not None:
                kind = hint
        if not mime_hint and "script.google.com" in (href or "").lower():
            mime_hint = "application/vnd.google-apps.script"

        entries.append(
            RemoteEntry(
                item_id=item_id,
                name=name,
                kind=kind,
                mime_type=mime_hint,
                resource_key=resource_key,
            )
        )
    return title, entries, True


def _merge_entries(primary: list[RemoteEntry], enrich: list[RemoteEntry]) -> list[RemoteEntry]:
    """Merge metadata (sizes, mime_types, shortcuts) from `enrich` into `primary` by item_id."""
    if not enrich:
        return primary
    enrich_map = {e.item_id: e for e in enrich}
    merged: list[RemoteEntry] = []
    seen: set[str] = set()
    for p in primary:
        seen.add(p.item_id)
        e = enrich_map.get(p.item_id)
        if e:
            kind = p.kind
            if kind == ItemKind.AUTO and e.kind != ItemKind.AUTO:
                kind = e.kind
            elif e.kind == ItemKind.SHORTCUT and p.kind == ItemKind.AUTO:
                kind = ItemKind.SHORTCUT
            merged.append(
                RemoteEntry(
                    item_id=p.item_id,
                    name=p.name or e.name,
                    kind=kind,
                    mime_type=e.mime_type or p.mime_type,
                    resource_key=p.resource_key or e.resource_key,
                    size=e.size if e.size is not None else p.size,
                    md5_checksum=e.md5_checksum or p.md5_checksum,
                    modified_time=e.modified_time or p.modified_time,
                    target_id=e.target_id or p.target_id,
                    target_mime_type=e.target_mime_type or p.target_mime_type,
                    target_resource_key=e.target_resource_key or p.target_resource_key,
                )
            )
        else:
            merged.append(p)
    # Include any extra item seen in enrich that wasn't in primary.
    for e in enrich:
        if e.item_id not in seen:
            merged.append(e)
    return merged


class DriveClient:
    """HTTP client for scanning public Google Drive folders and resolving files."""

    def __init__(
        self,
        *,
        api_key: str = "",
        timeout_s: int = 30,
        session: Optional[requests.Session] = None,
        drive_base_url: str = "https://drive.google.com",
        docs_base_url: str = "https://docs.google.com",
        usercontent_base_url: str = "https://drive.usercontent.google.com",
        api_base_url: str = "https://www.googleapis.com/drive/v3",
        enrich_with_ivd: bool = True,
    ):
        self.api_key = (api_key or "").strip()
        self.timeout_s = max(10, int(timeout_s))
        self.drive_base_url = drive_base_url.rstrip("/")
        self.docs_base_url = docs_base_url.rstrip("/")
        self.usercontent_base_url = usercontent_base_url.rstrip("/")
        self.api_base_url = api_base_url.rstrip("/")
        self.enrich_with_ivd = enrich_with_ivd
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", DEFAULT_USER_AGENT)
        self.session.headers.setdefault("Accept-Language", "en-US,en;q=0.9")

    def _check_http_error(self, resp: requests.Response, context: str) -> None:
        if _is_login_url(resp.url):
            if "/sorry/" in resp.url.lower():
                raise CaptchaRequiredError(
                    f"Google requested human verification (CAPTCHA) while accessing {context}."
                )
            raise AccessDeniedError(
                f"Access denied (sign-in required) for {context}. Ensure sharing is 'Anyone with the link'."
            )
        status = resp.status_code
        if status == 404:
            raise NotFoundError(f"Not found (HTTP 404): {context}")
        if status in (401, 403):
            raise AccessDeniedError(
                f"Access denied (HTTP {status}) for {context}. Ensure sharing is 'Anyone with the link'."
            )
        if status == 429:
            raise RateLimitError(
                f"Rate limited by Google (HTTP 429) on {context}.",
                retry_after=parse_retry_after(resp.headers.get("Retry-After")),
            )
        if status >= 500:
            raise TransientNetworkError(f"Google server error (HTTP {status}) on {context}.")

    def _get(self, url: str, *, params=None, headers=None, stream=False) -> requests.Response:
        try:
            return self.session.get(
                url,
                params=params,
                headers=headers,
                timeout=self.timeout_s,
                stream=stream,
                allow_redirects=True,
            )
        except (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.ChunkedEncodingError,
            ProtocolError,
            Urllib3HTTPError,
        ) as exc:
            raise TransientNetworkError(f"Network error accessing {url}: {exc}") from exc
        except requests.RequestException as exc:
            raise TransientNetworkError(f"Request error accessing {url}: {exc}") from exc

    def _check_html_errors(self, html_text: str, final_url: str, context: str) -> None:
        cls = classify_html_page(html_text, final_url)
        if cls == "captcha":
            raise CaptchaRequiredError(
                f"Google requested human verification (CAPTCHA) on {context}."
            )
        if cls == "quota":
            raise QuotaExceededError(
                f"Google Drive download quota exceeded for {context}."
            )
        if cls == "access_denied":
            raise AccessDeniedError(
                f"Access denied (not publicly shared) for {context}."
            )
        if cls == "not_found":
            raise NotFoundError(f"Not found or removed: {context}")

    # --- Folder listing strategies ---

    def _list_folder_api_v3(
        self, folder_id: str, resource_key: Optional[str] = None
    ) -> FolderListing:
        headers: dict[str, str] = {}
        if resource_key:
            headers["X-Goog-Drive-Resource-Keys"] = f"{folder_id}/{resource_key}"

        # Fetch folder title first (best effort).
        folder_title: Optional[str] = None
        try:
            meta_resp = self._get(
                f"{self.api_base_url}/files/{folder_id}",
                params={
                    "key": self.api_key,
                    "fields": "id,name,mimeType",
                    "supportsAllDrives": "true",
                },
                headers=headers,
            )
            if meta_resp.status_code == 200:
                meta = meta_resp.json()
                folder_title = meta.get("name") or None
        except Exception:
            folder_title = None

        entries: list[RemoteEntry] = []
        page_token: Optional[str] = None
        while True:
            params = {
                "key": self.api_key,
                "q": f"'{folder_id}' in parents and trashed = false",
                "pageSize": "1000",
                "fields": (
                    "nextPageToken,files(id,name,mimeType,size,md5Checksum,"
                    "modifiedTime,resourceKey,shortcutDetails)"
                ),
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            resp = self._get(f"{self.api_base_url}/files", params=params, headers=headers)
            if resp.status_code != 200:
                msg = resp.text[:300]
                if resp.status_code == 404:
                    raise NotFoundError(f"API v3: Folder not found ({folder_id}).")
                if resp.status_code == 429:
                    raise RateLimitError(
                        "API v3: Rate limited (429).",
                        retry_after=parse_retry_after(resp.headers.get("Retry-After")),
                    )
                if resp.status_code in (401, 403):
                    raise AccessDeniedError(f"API v3 error ({resp.status_code}): {msg}")
                raise TransientNetworkError(f"API v3 error ({resp.status_code}): {msg}")

            payload = resp.json()
            for f in payload.get("files", []):
                fid = f.get("id", "")
                if not fid:
                    continue
                mime = f.get("mimeType", "")
                kind = _kind_from_mime(mime)
                size = _safe_int(f.get("size"))
                target_id: Optional[str] = None
                target_mime: Optional[str] = None
                target_rk: Optional[str] = None
                if kind == ItemKind.SHORTCUT:
                    sd = f.get("shortcutDetails") or {}
                    target_id = sd.get("targetId")
                    target_mime = sd.get("targetMimeType")
                    target_rk = sd.get("targetResourceKey")
                    if target_mime:
                        kind = _kind_from_mime(target_mime)
                if kind in (
                    ItemKind.FOLDER,
                    ItemKind.GOOGLE_DOC,
                    ItemKind.GOOGLE_SHEET,
                    ItemKind.GOOGLE_SLIDE,
                    ItemKind.GOOGLE_DRAWING,
                    ItemKind.UNSUPPORTED,
                ):
                    size = None
                entries.append(
                    RemoteEntry(
                        item_id=fid,
                        name=f.get("name") or f"item_{fid[:8]}",
                        kind=kind,
                        mime_type=mime,
                        resource_key=f.get("resourceKey"),
                        size=size,
                        md5_checksum=f.get("md5Checksum"),
                        modified_time=f.get("modifiedTime"),
                        target_id=target_id,
                        target_mime_type=target_mime,
                        target_resource_key=target_rk,
                    )
                )
            page_token = payload.get("nextPageToken")
            if not page_token:
                break

        return FolderListing(
            folder_id=folder_id,
            title=folder_title,
            entries=entries,
            source="api_v3",
        )

    def _list_folder_embedded(
        self, folder_id: str, resource_key: Optional[str] = None
    ) -> tuple[FolderListing, bool]:
        params = {"id": folder_id}
        if resource_key:
            params["resourcekey"] = resource_key
        resp = self._get(f"{self.drive_base_url}/embeddedfolderview", params=params)
        self._check_http_error(resp, f"folder {folder_id}")
        html = resp.text
        self._check_html_errors(html, resp.url, f"folder {folder_id}")
        title, entries, recognized = parse_embedded_folder_view(html, folder_id)
        warning: Optional[str] = None
        if len(entries) >= 490:
            warning = (
                f"Folder has {len(entries)} items in embedded view (Google caps public "
                "embedded views around 500 items). Add a free Drive API v3 key in Settings "
                "for unlimited pagination."
            )
        listing = FolderListing(
            folder_id=folder_id,
            title=title,
            entries=entries,
            source="embeddedfolderview",
            truncated_warning=warning,
        )
        return listing, recognized

    def _list_folder_ivd(
        self, folder_id: str, resource_key: Optional[str] = None
    ) -> FolderListing:
        params = {}
        if resource_key:
            params["resourcekey"] = resource_key
        resp = self._get(
            f"{self.drive_base_url}/drive/folders/{folder_id}",
            params=params or None,
        )
        self._check_http_error(resp, f"folder {folder_id}")
        html = resp.text
        self._check_html_errors(html, resp.url, f"folder {folder_id}")
        title, entries = parse_drive_ivd(html)
        warning: Optional[str] = None
        if len(entries) >= 50:
            warning = (
                "Google Drive's standard folder page only exposes ~50 items per folder "
                "without pagination."
            )
        return FolderListing(
            folder_id=folder_id,
            title=title,
            entries=entries,
            source="drive_ivd",
            truncated_warning=warning,
        )

    def list_folder(
        self, folder_id: str, resource_key: Optional[str] = None
    ) -> FolderListing:
        """List all direct children inside a publicly shared Drive folder."""
        if self.api_key:
            return self._list_folder_api_v3(folder_id, resource_key=resource_key)

        embedded_error: Optional[Exception] = None
        listing: Optional[FolderListing] = None
        recognized = False
        try:
            listing, recognized = self._list_folder_embedded(
                folder_id, resource_key=resource_key
            )
        except (CaptchaRequiredError, AccessDeniedError, NotFoundError):
            raise
        except Exception as exc:
            embedded_error = exc

        if listing is not None and recognized:
            # Optionally enrich sizes/mime_types/shortcuts from _DRIVE_ivd (best effort).
            if self.enrich_with_ivd and listing.entries:
                try:
                    ivd_listing = self._list_folder_ivd(
                        folder_id, resource_key=resource_key
                    )
                    listing.entries = _merge_entries(listing.entries, ivd_listing.entries)
                    if not listing.title and ivd_listing.title:
                        listing.title = ivd_listing.title
                except (CaptchaRequiredError,):
                    raise
                except Exception:
                    pass
            return listing

        # Fallback to standard folder HTML (_DRIVE_ivd) when embedded view fails or isn't recognized.
        try:
            return self._list_folder_ivd(folder_id, resource_key=resource_key)
        except Exception:
            if embedded_error is not None:
                raise embedded_error
            raise

    # --- Lightweight public-access check (no full download) ---

    def check_link_access(
        self,
        item_id: str,
        hint_kind: ItemKind = ItemKind.AUTO,
        resource_key: Optional[str] = None,
    ) -> tuple[str, str]:
        """Quickly check whether a pasted Google Drive link is publicly accessible.

        Returns `(state, detail)` where `state` is one of:
        - 'public': accessible without sign-in
        - 'locked': private / sign-in required (needs 'Anyone with the link')
        - 'not_found': removed or invalid ID
        - 'unknown': offline, timeout, rate limit, or CAPTCHA (do not falsely warn as locked)
        """
        if hint_kind == ItemKind.FOLDER:
            url = f"{self.drive_base_url}/embeddedfolderview"
            params: dict[str, str] = {"id": item_id}
            if resource_key:
                params["resourcekey"] = resource_key
            try:
                resp = self._get(url, params=params, stream=True)
            except TransientNetworkError:
                return "unknown", "Could not reach Google Drive right now"
            try:
                try:
                    self._check_http_error(resp, f"folder {item_id}")
                except AccessDeniedError:
                    return "locked", "Private — set Share to 'Anyone with the link'"
                except NotFoundError:
                    return "not_found", "Folder not found or removed"
                except (CaptchaRequiredError, RateLimitError, TransientNetworkError):
                    return "unknown", "Could not verify access right now"
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in ctype:
                    raw = resp.raw.read(64 * 1024, decode_content=True) if resp.raw else b""
                    html = raw.decode(resp.encoding or "utf-8", errors="replace")
                    cls = classify_html_page(html, resp.url)
                    if cls == "access_denied":
                        return "locked", "Private — set Share to 'Anyone with the link'"
                    if cls == "not_found":
                        return "not_found", "Folder not found or removed"
                    if cls == "captcha":
                        return "unknown", "Google requested verification"
                return "public", "Publicly accessible"
            except (Urllib3HTTPError, requests.exceptions.RequestException, OSError):
                return "unknown", "Could not verify access right now"
            finally:
                resp.close()

        # File / Workspace Doc / ambiguous /open?id=
        try:
            entry = self.probe_item(item_id, hint_kind=hint_kind, resource_key=resource_key)
            if entry.kind == ItemKind.UNSUPPORTED:
                return "public", "Accessible (Google app link)"
            return "public", "Publicly accessible"
        except AccessDeniedError:
            return "locked", "Private — set Share to 'Anyone with the link'"
        except NotFoundError:
            return "not_found", "File not found or removed"
        except (
            CaptchaRequiredError,
            RateLimitError,
            TransientNetworkError,
            Urllib3HTTPError,
            requests.exceptions.RequestException,
            OSError,
        ):
            return "unknown", "Could not verify access right now"

    # --- Probing standalone / ambiguous links ---

    def probe_item(
        self,
        item_id: str,
        hint_kind: ItemKind = ItemKind.AUTO,
        resource_key: Optional[str] = None,
    ) -> RemoteEntry:
        """Resolve an ambiguous /open?id= link or fetch metadata for a single Drive item."""
        if self.api_key:
            headers: dict[str, str] = {}
            if resource_key:
                headers["X-Goog-Drive-Resource-Keys"] = f"{item_id}/{resource_key}"
            resp = self._get(
                f"{self.api_base_url}/files/{item_id}",
                params={
                    "key": self.api_key,
                    "fields": (
                        "id,name,mimeType,size,md5Checksum,modifiedTime,"
                        "resourceKey,shortcutDetails"
                    ),
                    "supportsAllDrives": "true",
                },
                headers=headers,
            )
            if resp.status_code == 200:
                f = resp.json()
                mime = f.get("mimeType", "")
                kind = _kind_from_mime(mime)
                size = _safe_int(f.get("size"))
                target_id = None
                target_mime = None
                target_rk = None
                if kind == ItemKind.SHORTCUT:
                    sd = f.get("shortcutDetails") or {}
                    target_id = sd.get("targetId")
                    target_mime = sd.get("targetMimeType")
                    target_rk = sd.get("targetResourceKey")
                    if target_mime:
                        kind = _kind_from_mime(target_mime)
                if kind != ItemKind.FILE:
                    size = None
                return RemoteEntry(
                    item_id=item_id,
                    name=f.get("name") or f"item_{item_id[:8]}",
                    kind=kind,
                    mime_type=mime,
                    resource_key=f.get("resourceKey") or resource_key,
                    size=size,
                    md5_checksum=f.get("md5Checksum"),
                    modified_time=f.get("modifiedTime"),
                    target_id=target_id,
                    target_mime_type=target_mime,
                    target_resource_key=target_rk,
                )
            if resp.status_code == 404:
                raise NotFoundError(f"Item not found ({item_id}).")
            if resp.status_code == 429:
                raise RateLimitError(
                    "Rate limited while probing item.",
                    retry_after=parse_retry_after(resp.headers.get("Retry-After")),
                )

        # Public web probe using /open?id=... redirect target or known view page.
        if hint_kind == ItemKind.AUTO:
            probe_url = f"{self.drive_base_url}/open"
            params = {"id": item_id}
        elif hint_kind == ItemKind.FOLDER:
            probe_url = f"{self.drive_base_url}/drive/folders/{item_id}"
            params = {}
        elif hint_kind == ItemKind.GOOGLE_DOC:
            probe_url = f"{self.docs_base_url}/document/d/{item_id}/edit"
            params = {}
        elif hint_kind == ItemKind.GOOGLE_SHEET:
            probe_url = f"{self.docs_base_url}/spreadsheets/d/{item_id}/edit"
            params = {}
        elif hint_kind == ItemKind.GOOGLE_SLIDE:
            probe_url = f"{self.docs_base_url}/presentation/d/{item_id}/edit"
            params = {}
        elif hint_kind == ItemKind.GOOGLE_DRAWING:
            probe_url = f"{self.docs_base_url}/drawings/d/{item_id}/edit"
            params = {}
        else:
            probe_url = f"{self.drive_base_url}/file/d/{item_id}/view"
            params = {}

        if resource_key:
            params["resourcekey"] = resource_key

        resp = self._get(probe_url, params=params or None, stream=True)
        try:
            self._check_http_error(resp, f"item {item_id}")
            parsed = parse_drive_url(resp.url)
            resolved_kind = hint_kind
            resolved_rk = resource_key
            if parsed and parsed.kind != ItemKind.AUTO:
                resolved_kind = parsed.kind
                resolved_rk = resolved_rk or parsed.resource_key

            ctype = (resp.headers.get("Content-Type") or "").lower()
            cd_name = parse_content_disposition_filename(
                resp.headers.get("Content-Disposition")
            )
            title: Optional[str] = cd_name
            if "text/html" in ctype:
                raw_bytes = resp.raw.read(256 * 1024, decode_content=True) if resp.raw else b""
                html = raw_bytes.decode(resp.encoding or "utf-8", errors="replace")
                self._check_html_errors(html, resp.url, f"item {item_id}")
                if not title:
                    title = _extract_clean_title(html)
            elif resolved_kind == ItemKind.AUTO:
                resolved_kind = ItemKind.FILE

            if resolved_kind == ItemKind.AUTO:
                resolved_kind = ItemKind.FILE

            return RemoteEntry(
                item_id=item_id,
                name=title or f"item_{item_id[:8]}",
                kind=resolved_kind,
                resource_key=resolved_rk,
            )
        finally:
            resp.close()

    # --- Download URL builders ---

    def build_binary_download_urls(
        self, item_id: str, resource_key: Optional[str] = None
    ) -> list[tuple[str, dict[str, str]]]:
        """Return prioritized download endpoint candidates for a binary Drive file."""
        base_params: dict[str, str] = {"id": item_id, "export": "download"}
        if resource_key:
            base_params["resourcekey"] = resource_key
        return [
            (f"{self.usercontent_base_url}/download", dict(base_params)),
            (f"{self.drive_base_url}/uc", dict(base_params)),
        ]

    def build_workspace_export_url(
        self,
        item_id: str,
        kind: ItemKind,
        export_format: str,
        resource_key: Optional[str] = None,
    ) -> tuple[str, dict[str, str]]:
        fmt = export_format.lstrip(".").lower()
        params: dict[str, str] = {}
        if resource_key:
            params["resourcekey"] = resource_key
        if kind == ItemKind.GOOGLE_DOC:
            params["format"] = fmt
            return f"{self.docs_base_url}/document/d/{item_id}/export", params
        if kind == ItemKind.GOOGLE_SHEET:
            params["format"] = fmt
            return f"{self.docs_base_url}/spreadsheets/d/{item_id}/export", params
        if kind == ItemKind.GOOGLE_SLIDE:
            params["format"] = fmt
            return f"{self.docs_base_url}/presentation/d/{item_id}/export", params
        if kind == ItemKind.GOOGLE_DRAWING:
            return f"{self.docs_base_url}/drawings/d/{item_id}/export/{fmt}", params
        raise ValueError(f"Unsupported Workspace export kind: {kind}")
