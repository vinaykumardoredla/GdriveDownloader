"""Central application metadata, portable directory detection, and release info."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

APP_NAME = "Google Drive Bulk Downloader"
APP_ID = "GdriveDownloader"
APP_VERSION = "1.0.0"
DEFAULT_GITHUB_REPO = "vinaykumardoredla/GdriveDownloader"  # Live repo for updates; GitHub Actions stamps assets/release_info.json on releases.
PORTABLE_FLAG_NAME = "portable.flag"
MANIFEST_FILENAME = ".app_manifest.json"
RELEASE_INFO_REL = os.path.join("assets", "release_info.json")

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def normalize_repo_slug(value: str) -> str:
    """Normalize either 'owner/repo' or 'https://github.com/owner/repo' to 'owner/repo'."""
    raw = (value or "").strip().rstrip("/")
    if not raw:
        return ""
    for prefix in ("https://github.com/", "http://github.com/", "github.com/"):
        if raw.lower().startswith(prefix):
            raw = raw[len(prefix) :]
            break
    if raw.endswith(".git"):
        raw = raw[:-4]
    parts = [p for p in raw.split("/") if p]
    if len(parts) >= 2:
        slug = f"{parts[0]}/{parts[1]}"
        return slug if _REPO_SLUG_RE.match(slug) else ""
    return ""


def get_app_dir() -> Path:
    """Return the root folder of the running portable app (or project root from source)."""
    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
        # On macOS `.app/Contents/MacOS/App`, walk out to the parent holding the `.app`?
        # Keep exe's Contents/MacOS for internal files, and expose bundle path separately.
        return exe_path.parent
    return Path(__file__).resolve().parent.parent


def get_macos_app_bundle() -> Path | None:
    """If running inside a macOS .app bundle, return the `/.../App.app` path."""
    if sys.platform != "darwin" or not getattr(sys, "frozen", False):
        return None
    exe_path = Path(sys.executable).resolve()
    for parent in exe_path.parents:
        if parent.suffix == ".app":
            return parent
    return None


def get_portable_root() -> Path:
    """Return the folder that represents the user-visible portable app root."""
    bundle = get_macos_app_bundle()
    if bundle is not None:
        return bundle.parent
    return get_app_dir()


def get_resource_path(relative_path: str) -> Path:
    """Resolve bundled read-only resource path in both source and PyInstaller builds."""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        candidate = Path(base) / relative_path
        if candidate.exists():
            return candidate
    if getattr(sys, "frozen", False):
        app_dir = get_app_dir()
        for root in (app_dir, app_dir / "_internal", app_dir.parent / "Resources"):
            candidate = root / relative_path
            if candidate.exists():
                return candidate
    return Path(__file__).resolve().parent.parent / relative_path


def get_release_info() -> tuple[str, str]:
    """Return (version, github_repo_slug) reading bundled assets/release_info.json if present."""
    version = APP_VERSION
    repo = normalize_repo_slug(DEFAULT_GITHUB_REPO)
    info_file = get_resource_path(RELEASE_INFO_REL)
    if info_file.exists():
        try:
            data = json.loads(info_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                v = str(data.get("version") or "").strip().lstrip("vV")
                if v:
                    version = v
                r = normalize_repo_slug(str(data.get("github_repo") or ""))
                if r:
                    repo = r
        except (OSError, json.JSONDecodeError):
            pass
    return version, repo


def _is_dir_writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_test.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def is_portable_mode() -> bool:
    """Return True if app should store settings/cache inside its own portable folder."""
    root = get_portable_root()
    if (root / PORTABLE_FLAG_NAME).exists():
        return True
    if getattr(sys, "frozen", False):
        # Portable by default for frozen bundles when the folder is writable (not Program Files / /Applications).
        data_dir = root / "data"
        return _is_dir_writable(data_dir)
    return False


def get_data_dir() -> Path:
    """Return writable data directory for settings, logs, and update staging."""
    if is_portable_mode():
        data_dir = get_portable_root() / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        return data_dir
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / APP_ID
    elif sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_ID
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / APP_ID
    return Path.home() / ".config" / APP_ID
