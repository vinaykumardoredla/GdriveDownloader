"""Data models, enums, and settings persistence for GdriveDownloader."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
import json
import os
from pathlib import Path
from typing import Any, Optional

from .app_info import get_data_dir


class ItemKind(str, Enum):
    FOLDER = "folder"
    FILE = "file"
    GOOGLE_DOC = "google_doc"
    GOOGLE_SHEET = "google_sheet"
    GOOGLE_SLIDE = "google_slide"
    GOOGLE_DRAWING = "google_drawing"
    SHORTCUT = "shortcut"
    UNSUPPORTED = "unsupported"
    AUTO = "auto"


class ItemStatus(str, Enum):
    PENDING = "pending"
    DOWNLOADING = "downloading"
    PAUSED = "paused"
    DONE = "done"
    FAILED = "failed"
    QUOTA_EXCEEDED = "quota_exceeded"
    ACCESS_DENIED = "access_denied"
    NOT_FOUND = "not_found"
    SKIPPED = "skipped"
    UNSUPPORTED = "unsupported"


class ConflictPolicy(str, Enum):
    SMART_RESUME = "smart_resume"
    SKIP_EXISTING = "skip_existing"
    OVERWRITE = "overwrite"


MIME_TO_KIND: dict[str, ItemKind] = {
    "application/vnd.google-apps.folder": ItemKind.FOLDER,
    "application/vnd.google-apps.document": ItemKind.GOOGLE_DOC,
    "application/vnd.google-apps.spreadsheet": ItemKind.GOOGLE_SHEET,
    "application/vnd.google-apps.presentation": ItemKind.GOOGLE_SLIDE,
    "application/vnd.google-apps.drawing": ItemKind.GOOGLE_DRAWING,
    "application/vnd.google-apps.shortcut": ItemKind.SHORTCUT,
    "application/vnd.google-apps.form": ItemKind.UNSUPPORTED,
    "application/vnd.google-apps.site": ItemKind.UNSUPPORTED,
    "application/vnd.google-apps.map": ItemKind.UNSUPPORTED,
    "application/vnd.google-apps.script": ItemKind.UNSUPPORTED,
    "application/vnd.google-apps.jam": ItemKind.UNSUPPORTED,
    "application/vnd.google-apps.fusiontable": ItemKind.UNSUPPORTED,
}

WORKSPACE_EXPORT_OPTIONS: dict[ItemKind, list[str]] = {
    ItemKind.GOOGLE_DOC: ["docx", "pdf", "odt", "txt", "rtf", "html", "epub"],
    ItemKind.GOOGLE_SHEET: ["xlsx", "pdf", "ods", "csv", "tsv"],
    ItemKind.GOOGLE_SLIDE: ["pptx", "pdf", "odp", "txt"],
    ItemKind.GOOGLE_DRAWING: ["png", "pdf", "svg", "jpg"],
}

PART_SUFFIX = ".gdrive_part"
STATE_DB_NAME = ".gdrive_dl_state.sqlite"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class DriveError(Exception):
    """Base error for Google Drive operations."""


class AccessDeniedError(DriveError):
    """Raised when a file or folder is private or requires sign-in."""


class NotFoundError(DriveError):
    """Raised when a file or folder does not exist or is trashed."""


class QuotaExceededError(DriveError):
    """Raised when Google Drive enforces a download quota limit."""


class CaptchaRequiredError(DriveError):
    """Raised when Google returns a CAPTCHA / unusual traffic gate."""


class RateLimitError(DriveError):
    """Raised when Google responds with HTTP 429 or throttling."""

    def __init__(self, message: str, retry_after: Optional[float] = None):
        super().__init__(message)
        self.retry_after = retry_after


class TransientNetworkError(DriveError):
    """Raised on recoverable network or HTTP 5xx errors."""


class InsufficientDiskSpaceError(DriveError):
    """Raised when free disk space drops below the configured safety reserve."""


class DownloadCancelledError(Exception):
    """Raised when user pauses or stops the active task."""


class DownloadPausedError(Exception):
    """Raised when user pauses the active task cleanly."""


@dataclass
class ParsedUrl:
    original_url: str
    item_id: str
    kind: ItemKind
    resource_key: Optional[str] = None
    canonical_url: str = ""


@dataclass
class RemoteEntry:
    item_id: str
    name: str
    kind: ItemKind
    mime_type: str = ""
    resource_key: Optional[str] = None
    size: Optional[int] = None
    md5_checksum: Optional[str] = None
    modified_time: Optional[str] = None
    target_id: Optional[str] = None
    target_mime_type: Optional[str] = None
    target_resource_key: Optional[str] = None


@dataclass
class FolderListing:
    folder_id: str
    title: Optional[str]
    entries: list[RemoteEntry]
    source: str  # "embeddedfolderview", "drive_ivd"
    truncated_warning: Optional[str] = None


@dataclass
class DownloadItem:
    item_uid: str
    root_id: str
    item_id: str
    parent_id: str
    name: str
    kind: ItemKind
    mime_type: str = ""
    resource_key: Optional[str] = None
    target_id: Optional[str] = None
    expected_size: Optional[int] = None
    md5_checksum: Optional[str] = None
    modified_time: Optional[str] = None
    local_rel_path: str = ""
    status: ItemStatus = ItemStatus.PENDING
    bytes_downloaded: int = 0
    etag: Optional[str] = None
    accept_ranges: Optional[bool] = None
    attempts: int = 0
    last_error: str = ""
    updated_at: float = 0.0
    local_sha256: Optional[str] = None
    part_blocks_json: Optional[str] = None
    last_verified_at: float = 0.0
    integrity_status: str = ""

    @property
    def effective_id(self) -> str:
        return self.target_id or self.item_id

    @property
    def drive_url(self) -> str:
        eid = self.effective_id
        if self.kind == ItemKind.GOOGLE_DOC:
            base = f"https://docs.google.com/document/d/{eid}/edit"
        elif self.kind == ItemKind.GOOGLE_SHEET:
            base = f"https://docs.google.com/spreadsheets/d/{eid}/edit"
        elif self.kind == ItemKind.GOOGLE_SLIDE:
            base = f"https://docs.google.com/presentation/d/{eid}/edit"
        elif self.kind == ItemKind.GOOGLE_DRAWING:
            base = f"https://docs.google.com/drawings/d/{eid}/edit"
        elif self.kind == ItemKind.FOLDER:
            base = f"https://drive.google.com/drive/folders/{eid}"
        elif self.mime_type == "application/vnd.google-apps.script":
            base = f"https://script.google.com/d/{eid}/edit"
        elif self.mime_type == "application/vnd.google-apps.form":
            base = f"https://docs.google.com/forms/d/{eid}/viewform"
        elif self.mime_type == "application/vnd.google-apps.map":
            base = f"https://www.google.com/maps/d/viewer?mid={eid}"
        else:
            base = f"https://drive.google.com/file/d/{eid}/view"
        if self.resource_key:
            sep = "&" if "?" in base else "?"
            base = f"{base}{sep}resourcekey={self.resource_key}"
        return base


@dataclass
class FolderRecord:
    folder_id: str
    root_id: str
    parent_id: str
    name: str
    local_rel_path: str
    resource_key: Optional[str] = None
    scanned: bool = False
    scan_error: str = ""
    entry_count: int = 0
    truncated_warning: str = ""


@dataclass
class RootRecord:
    root_id: str
    url: str
    kind: ItemKind
    resource_key: Optional[str] = None
    name: str = ""
    local_rel_dir: str = ""
    status: str = "pending"
    error: str = ""
    last_scanned_at: float = 0.0


@dataclass
class AppSettings:
    last_dest_dir: str = ""
    # The current URL box contents, not the historical URLs in download state.
    last_url_text: str = ""
    conflict_policy: str = ConflictPolicy.SMART_RESUME.value
    delay_between_files: float = 0.5
    max_retries: int = 5
    chunk_size_kb: int = 512
    request_timeout_s: int = 30
    speed_limit_kbps: int = 0
    min_free_disk_mb: int = 100
    verify_md5: bool = True
    verify_integrity: bool = True
    auto_repair_corrupt: bool = True
    storage_health_check: bool = True
    verify_parallel_workers: int = 0
    preserve_modified_time: bool = True
    create_root_subfolder: bool = True
    doc_export_format: str = "docx"
    sheet_export_format: str = "xlsx"
    slide_export_format: str = "pptx"
    drawing_export_format: str = "png"
    auto_check_updates: bool = True
    update_check_interval_min: int = 30
    auto_update_shortcuts: bool = True
    recent_tasks: dict[str, str] = field(default_factory=dict)
    last_app_dir: str = ""
    theme_mode: str = "auto"  # "auto" | "light" | "dark"
    window_geometry: str = "980x710"
    stop_on_consecutive_network_errors: int = 5

    def export_format_for(self, kind: ItemKind) -> Optional[str]:
        if kind == ItemKind.GOOGLE_DOC:
            return self.doc_export_format or "docx"
        if kind == ItemKind.GOOGLE_SHEET:
            return self.sheet_export_format or "xlsx"
        if kind == ItemKind.GOOGLE_SLIDE:
            return self.slide_export_format or "pptx"
        if kind == ItemKind.GOOGLE_DRAWING:
            return self.drawing_export_format or "png"
        return None

    def normalized(self) -> "AppSettings":
        """Clamp numeric fields to safe ranges."""
        self.delay_between_files = max(0.0, min(60.0, float(self.delay_between_files)))
        self.max_retries = max(0, min(20, int(self.max_retries)))
        self.chunk_size_kb = max(32, min(8192, int(self.chunk_size_kb)))
        self.request_timeout_s = max(10, min(300, int(self.request_timeout_s)))
        self.speed_limit_kbps = max(0, int(self.speed_limit_kbps))
        self.min_free_disk_mb = max(0, int(self.min_free_disk_mb))
        self.update_check_interval_min = max(5, min(1440, int(self.update_check_interval_min)))
        self.verify_parallel_workers = max(0, min(16, int(self.verify_parallel_workers)))
        self.stop_on_consecutive_network_errors = max(
            1, min(50, int(self.stop_on_consecutive_network_errors))
        )
        # Keep the public app on its safe default: validate existing files, resume
        # partials, and repair damaged downloads. Ignore obsolete skip/overwrite
        # values from older settings files instead of silently preserving them.
        self.conflict_policy = ConflictPolicy.SMART_RESUME.value
        for attr, kind in (
            ("doc_export_format", ItemKind.GOOGLE_DOC),
            ("sheet_export_format", ItemKind.GOOGLE_SHEET),
            ("slide_export_format", ItemKind.GOOGLE_SLIDE),
            ("drawing_export_format", ItemKind.GOOGLE_DRAWING),
        ):
            opts = WORKSPACE_EXPORT_OPTIONS[kind]
            if getattr(self, attr) not in opts:
                setattr(self, attr, opts[0])
        self.last_app_dir = (self.last_app_dir or "").strip()
        self.last_url_text = (self.last_url_text or "").strip()
        if not isinstance(self.recent_tasks, dict):
            self.recent_tasks = {}
        else:
            cleaned_tasks: dict[str, str] = {}
            for k, v in list(self.recent_tasks.items())[-40:]:
                if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                    cleaned_tasks[k.strip()] = os.path.normpath(v.strip())
            self.recent_tasks = cleaned_tasks
        if self.theme_mode not in ("auto", "light", "dark"):
            self.theme_mode = "auto"
        return self


def get_settings_path() -> Path:
    return get_data_dir() / "settings.json"


def load_settings(path: Optional[Path] = None) -> AppSettings:
    target = path or get_settings_path()
    if not target.exists():
        return AppSettings()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return AppSettings()
        # Ignore obsolete preferences from older versions; recovery and unsupported-link
        # handling are now fixed safe behaviors rather than user-configurable options.
        known = {f for f in AppSettings.__dataclass_fields__}
        filtered = {k: v for k, v in raw.items() if k in known}
        return AppSettings(**filtered).normalized()
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return AppSettings()


def save_settings(settings: AppSettings, path: Optional[Path] = None) -> None:
    target = path or get_settings_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    data = asdict(settings.normalized())
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, target)


@dataclass
class EngineEvent:
    type: str
    payload: dict[str, Any] = field(default_factory=dict)
