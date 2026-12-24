"""GitHub Releases update checker and safe portable in-place folder updater."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import shlex
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Callable, Optional
from urllib.parse import quote
import zipfile

import requests

from .app_info import (
    APP_NAME,
    MANIFEST_FILENAME,
    PORTABLE_FLAG_NAME,
    get_data_dir,
    get_portable_root,
    get_release_info,
    normalize_repo_slug,
)

PROTECTED_TOP_DIRS = {
    "data", "downloads", ".git", ".venv", "venv", ".env", ".runtime", "runtime", "python",
    "__pycache__", "build", "dist",
}
PROTECTED_FILES = {PORTABLE_FLAG_NAME, "user_config.json", "python.exe"}
PROTECTED_SUFFIXES = (".sqlite", ".sqlite-wal", ".sqlite-shm", ".gdrive_part", ".lnk", ".desktop", ".pyc", ".pyo")

_VER_RE = re.compile(r"^v?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?")
_UPDATE_CACHE: dict[tuple[str, str, str], tuple[float, UpdateInfo]] = {}
_UPDATE_CACHE_LOCK = threading.Lock()
_UPDATE_CACHE_TTL_S = 180.0


def clear_update_cache() -> None:
    with _UPDATE_CACHE_LOCK:
        _UPDATE_CACHE.clear()


class UpdateError(Exception):
    """Raised when checking, downloading, verifying, or applying an update fails."""


class GitHubRateLimitError(UpdateError):
    """Raised for GitHub API primary or secondary rate-limit responses."""


def _github_api_error(resp: requests.Response, context: str) -> UpdateError:
    """Explain GitHub 403/429 responses without mistaking every 403 for a quota limit."""
    body = resp.text[:1000].lower()
    remaining = str(resp.headers.get("X-RateLimit-Remaining") or "").strip()
    is_rate_limited = (
        resp.status_code == 429
        or remaining == "0"
        or "rate limit" in body
        or "secondary rate" in body
    )
    if not is_rate_limited:
        return UpdateError(
            f"GitHub denied the {context} (HTTP {resp.status_code}); this is not identified as a rate limit."
        )

    reset_at = str(resp.headers.get("X-RateLimit-Reset") or "").strip()
    retry_after = str(resp.headers.get("Retry-After") or "").strip()
    wait_text = ""
    try:
        if retry_after:
            wait_s = max(1, int(float(retry_after)))
        elif reset_at:
            wait_s = max(1, int(float(reset_at) - time.time()))
        else:
            wait_s = 0
        if wait_s:
            wait_text = f" GitHub says to retry in about {max(1, wait_s // 60)} minute(s)."
    except (TypeError, ValueError, OverflowError):
        pass
    return GitHubRateLimitError(f"GitHub's {context} API is temporarily rate-limited." + wait_text)


@dataclass
class UpdateInfo:
    current_version: str
    latest_version: str
    has_update: bool
    repo: str
    release_url: str
    release_notes: str = ""
    asset_name: str = ""
    asset_url: str = ""
    asset_size: int = 0
    expected_sha256: str = ""
    update_mode: str = "release"  # "release" | "repo_sync"
    branch: str = ""
    commit_sha: str = ""
    added_files: tuple[str, ...] = ()
    changed_files: tuple[str, ...] = ()
    removed_files: tuple[str, ...] = ()
    remote_tree_shas: dict[str, str] | None = None

    @property
    def diff_summary(self) -> str:
        parts: list[str] = []
        if self.added_files:
            parts.append(f"+{len(self.added_files)} added")
        if self.changed_files:
            parts.append(f"~{len(self.changed_files)} changed")
        if self.removed_files:
            parts.append(f"-{len(self.removed_files)} removed")
        return "  •  ".join(parts) if parts else "Up to date"


def compute_git_blob_sha1_bytes(data: bytes) -> str:
    header = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data).hexdigest().lower()


def local_file_matches_git_blob(path: Path, expected_sha1: str) -> bool:
    """Compare a local file against a Git blob SHA-1, tolerating Windows CRLF vs LF text endings."""
    target = (expected_sha1 or "").strip().lower()
    if not target or not path.is_file():
        return False
    try:
        raw = path.read_bytes()
    except OSError:
        return False
    if compute_git_blob_sha1_bytes(raw) == target:
        return True
    # Windows checkouts often store CRLF for text files while Git blob hashes use LF.
    if b"\r\n" in raw and b"\x00" not in raw[:8192]:
        lf_bytes = raw.replace(b"\r\n", b"\n")
        if compute_git_blob_sha1_bytes(lf_bytes) == target:
            return True
    return False


def _strip_leading_rel(path: str) -> str:
    """Normalize slashes and strip leading './' or '/' WITHOUT eating dotfiles like '.gitignore'."""
    norm = (path or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _safe_rel_path(path: str, *, context: str = "update") -> str:
    """Validate an archive/manifest path as a plain relative path beneath its root."""
    raw = (path or "").replace("\\", "/")
    norm = _strip_leading_rel(raw)
    parts = norm.split("/") if norm else []
    if (
        not norm
        or "\x00" in norm
        or "\n" in norm
        or "\r" in norm
        or raw.startswith(("/", "\\"))
        or any(":" in part for part in parts)
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise UpdateError(f"Unsafe {context} path rejected: {path!r}")
    return norm


def _resolve_under(base: Path, rel_path: str) -> Path:
    """Resolve a validated relative path and reject symlink/reparse/path escapes."""
    rel = _safe_rel_path(rel_path)
    base_abs = Path(base).resolve()
    candidate = base_abs / Path(*rel.split("/"))
    current = base_abs
    for segment in rel.split("/"):
        current = current / segment
        try:
            mode = current.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise UpdateError(f"Could not safely inspect update path: {rel}") from exc
        if stat.S_ISLNK(mode.st_mode) or (
            int(getattr(mode, "st_file_attributes", 0))
            & int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
        ):
            raise UpdateError(f"Update path crosses a symlink/reparse point: {rel}")
    target = candidate.resolve(strict=False)
    try:
        common = os.path.commonpath([str(base_abs), str(target)])
    except ValueError as exc:
        raise UpdateError(f"Update path escapes its root: {rel}") from exc
    if os.path.normcase(common) != os.path.normcase(str(base_abs)):
        raise UpdateError(f"Update path escapes its root: {rel}")
    return target


def _format_repo_diff_notes(
    commit_msg: str,
    commit_date: str,
    added: list[str],
    changed: list[str],
    removed: list[str],
) -> str:
    lines: list[str] = []
    if commit_msg:
        lines.append(commit_msg.strip().splitlines()[0])
    if commit_date:
        lines.append(f"Last updated: {commit_date[:10]}")
    if lines:
        lines.append("")
    if added:
        lines.append(f"Added ({len(added)}):")
        for f in added[:15]:
            lines.append(f"  + {f}")
        if len(added) > 15:
            lines.append(f"  … and {len(added) - 15} more")
    if changed:
        lines.append(f"Changed / Overwrite ({len(changed)}):")
        for f in changed[:15]:
            lines.append(f"  ~ {f}")
        if len(changed) > 15:
            lines.append(f"  … and {len(changed) - 15} more")
    if removed:
        lines.append(f"Removed ({len(removed)}):")
        for f in removed[:15]:
            lines.append(f"  - {f}")
        if len(removed) > 15:
            lines.append(f"  … and {len(removed) - 15} more")
    return "\n".join(lines).strip()


def check_for_repo_updates(
    repo_slug: str = "",
    *,
    target_dir: Optional[Path] = None,
    branch: str = "",
    timeout_s: int = 15,
    api_base_url: str = "https://api.github.com",
    archive_base_url: str = "https://github.com",
    session: Optional[requests.Session] = None,
    use_cache: bool = False,
) -> UpdateInfo:
    """Compare local project folder directly against the live GitHub repository tree.

    Detects added, changed/overwritten, and removed files (tracked via `.app_manifest.json`)
    without needing Git installed locally or GitHub Releases/tags.
    """
    bundled_ver, bundled_repo = get_release_info()
    repo = normalize_repo_slug(repo_slug) or bundled_repo
    if not repo:
        raise UpdateError(
            "No GitHub repository is configured yet. "
            "Open Settings → Updates and enter 'owner/repo'."
        )
    app_root = Path(target_dir or get_portable_root()).resolve()
    api_root = api_base_url.rstrip("/")

    cache_key = (f"repo:{repo.lower()}:{branch.lower()}", str(app_root), api_root)
    if use_cache:
        with _UPDATE_CACHE_LOCK:
            hit = _UPDATE_CACHE.get(cache_key)
            if hit and (time.monotonic() - hit[0]) < _UPDATE_CACHE_TTL_S:
                return hit[1]

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"GdriveDownloader/{bundled_ver}",
    }

    def _get_json(http: requests.Session, url: str) -> dict:
        try:
            resp = http.get(url, headers=headers, timeout=timeout_s)
        except requests.RequestException as exc:
            raise UpdateError(f"Could not reach GitHub to check updates: {exc}") from exc
        if resp.status_code == 404:
            raise UpdateError(f"Repository or branch not found on GitHub: '{repo}'.")
        if resp.status_code in (403, 429):
            raise _github_api_error(resp, "update check")
        if resp.status_code != 200:
            raise UpdateError(f"GitHub returned HTTP {resp.status_code} while checking updates.")
        try:
            data = resp.json()
        except ValueError as exc:
            raise UpdateError("Received invalid JSON from GitHub API.") from exc
        if not isinstance(data, dict):
            raise UpdateError("Unexpected response format from GitHub API.")
        return data

    def _perform_api(http: requests.Session) -> UpdateInfo:
        chosen_branch = (branch or "").strip() or "main"
        try:
            branch_data = _get_json(http, f"{api_root}/repos/{repo}/branches/{chosen_branch}")
        except UpdateError as exc:
            if not branch and "not found" in str(exc).lower():
                repo_meta = _get_json(http, f"{api_root}/repos/{repo}")
                chosen_branch = str(repo_meta.get("default_branch") or "main").strip()
                branch_data = _get_json(http, f"{api_root}/repos/{repo}/branches/{chosen_branch}")
            else:
                raise

        commit_obj = branch_data.get("commit") or {}
        commit_sha = str(commit_obj.get("sha") or "").strip()
        commit_inner = commit_obj.get("commit") or {}
        commit_msg = str(commit_inner.get("message") or "").strip()
        commit_date = str((commit_inner.get("committer") or {}).get("date") or "").strip()
        tree_sha = str((commit_inner.get("tree") or {}).get("sha") or commit_sha).strip()
        if not commit_sha or not tree_sha:
            raise UpdateError("Could not read latest commit metadata from GitHub.")

        tree_data = _get_json(http, f"{api_root}/repos/{repo}/git/trees/{tree_sha}?recursive=1")
        raw_tree = tree_data.get("tree")
        if not isinstance(raw_tree, list):
            raise UpdateError("Could not read repository file tree from GitHub.")

        remote_shas: dict[str, str] = {}
        for entry in raw_tree:
            if not isinstance(entry, dict) or entry.get("type") != "blob":
                continue
            rel = _strip_leading_rel(str(entry.get("path") or ""))
            sha = str(entry.get("sha") or "").strip().lower()
            if not rel or not sha or rel == MANIFEST_FILENAME or is_protected_rel_path(rel):
                continue
            remote_shas[rel] = sha

        # Read previously tracked files so obsolete repo files are removed safely without touching user files.
        old_files: set[str] = set()
        manifest_path = app_root / MANIFEST_FILENAME
        if manifest_path.exists():
            try:
                m_data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
                if isinstance(m_data, dict) and isinstance(m_data.get("files"), list):
                    old_files = {
                        _strip_leading_rel(str(f))
                        for f in m_data["files"]
                        if not is_protected_rel_path(str(f)) and str(f) != MANIFEST_FILENAME
                    }
            except (OSError, json.JSONDecodeError):
                old_files = set()

        added: list[str] = []
        changed: list[str] = []
        for rel in sorted(remote_shas):
            local_path = app_root / rel
            if not local_path.is_file():
                added.append(rel)
            elif not local_file_matches_git_blob(local_path, remote_shas[rel]):
                changed.append(rel)

        removed = sorted(
            f for f in old_files if f not in remote_shas and not is_protected_rel_path(f) and (app_root / f).is_file()
        )
        has_upd = bool(added or changed or removed)
        short_sha = commit_sha[:7]
        notes = (
            _format_repo_diff_notes(commit_msg, commit_date, added, changed, removed)
            if has_upd
            else f"Local files match {repo} ({chosen_branch} @ {short_sha})."
        )
        return UpdateInfo(
            current_version=bundled_ver,
            latest_version=f"{chosen_branch} @ {short_sha}",
            has_update=has_upd,
            repo=repo,
            release_url=f"https://github.com/{repo}/commit/{commit_sha}",
            release_notes=notes,
            asset_name=f"{repo.replace('/', '-')}-{short_sha}.zip",
            asset_url=f"{archive_base_url.rstrip('/')}/{repo}/archive/{commit_sha}.zip",
            asset_size=0,
            expected_sha256="",
            update_mode="repo_sync",
            branch=chosen_branch,
            commit_sha=commit_sha,
            added_files=tuple(added),
            changed_files=tuple(changed),
            removed_files=tuple(removed),
            remote_tree_shas=remote_shas,
        )

    def _perform_archive_fallback(http: requests.Session, rate_error: GitHubRateLimitError) -> UpdateInfo:
        """Use GitHub's public source archive when the REST API quota is exhausted."""
        chosen_branch = (branch or "").strip() or "main"
        archive_url = (
            f"{archive_base_url.rstrip('/')}/{repo}/archive/refs/heads/"
            f"{quote(chosen_branch, safe='')}.zip"
        )
        try:
            with tempfile.TemporaryDirectory(prefix="gdrive-update-check-") as temp_dir:
                temp_root = Path(temp_dir)
                archive_path = temp_root / "repo.zip"
                with http.get(
                    archive_url,
                    headers={"User-Agent": headers["User-Agent"]},
                    timeout=timeout_s,
                    stream=True,
                ) as resp:
                    if resp.status_code != 200:
                        raise UpdateError(
                            f"GitHub's source-archive fallback returned HTTP {resp.status_code}."
                        )
                    with archive_path.open("wb") as out:
                        for chunk in resp.iter_content(chunk_size=128 * 1024):
                            if chunk:
                                out.write(chunk)

                extracted = temp_root / "extracted"
                safe_extract_archive(archive_path, extracted)
                source_root = unwrap_single_root_dir(extracted)
                remote_shas: dict[str, str] = {}
                for path in sorted(source_root.rglob("*")):
                    if not path.is_file():
                        continue
                    rel = path.relative_to(source_root).as_posix()
                    if rel == MANIFEST_FILENAME or is_protected_rel_path(rel):
                        continue
                    remote_shas[rel] = compute_git_blob_sha1_bytes(path.read_bytes())

                old_files: set[str] = set()
                manifest_path = app_root / MANIFEST_FILENAME
                if manifest_path.exists():
                    try:
                        manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
                        if isinstance(manifest, dict) and isinstance(manifest.get("files"), list):
                            old_files = {
                                _strip_leading_rel(str(item))
                                for item in manifest["files"]
                                if not is_protected_rel_path(str(item)) and str(item) != MANIFEST_FILENAME
                            }
                    except (OSError, json.JSONDecodeError):
                        old_files = set()

                added = [rel for rel in sorted(remote_shas) if not (app_root / rel).is_file()]
                changed = [
                    rel for rel in sorted(remote_shas)
                    if (app_root / rel).is_file()
                    and not local_file_matches_git_blob(app_root / rel, remote_shas[rel])
                ]
                removed = sorted(
                    rel for rel in old_files
                    if rel not in remote_shas
                    and not is_protected_rel_path(rel)
                    and (app_root / rel).is_file()
                )
        except requests.RequestException as exc:
            raise UpdateError(f"Could not retrieve GitHub's public source archive: {exc}") from exc

        has_update = bool(added or changed or removed)
        notes = _format_repo_diff_notes(
            "Source files compared using GitHub's public archive (API fallback)", "", added, changed, removed
        )
        return UpdateInfo(
            current_version=bundled_ver,
            latest_version=f"{chosen_branch} (source archive)",
            has_update=has_update,
            repo=repo,
            release_url=f"https://github.com/{repo}/tree/{quote(chosen_branch, safe='/')}",
            release_notes=notes,
            asset_name=f"{repo.replace('/', '-')}-{chosen_branch.replace('/', '-')}.zip",
            asset_url=archive_url,
            asset_size=0,
            expected_sha256="",
            update_mode="repo_sync",
            branch=chosen_branch,
            commit_sha="",
            added_files=tuple(added),
            changed_files=tuple(changed),
            removed_files=tuple(removed),
            remote_tree_shas=remote_shas,
        )

    def _perform(http: requests.Session) -> UpdateInfo:
        try:
            return _perform_api(http)
        except GitHubRateLimitError as rate_error:
            try:
                return _perform_archive_fallback(http, rate_error)
            except (UpdateError, OSError, zipfile.BadZipFile) as fallback_error:
                raise UpdateError(
                    f"{rate_error} The GitHub source-archive fallback could not complete: {fallback_error}"
                ) from fallback_error

    if session is not None:
        info = _perform(session)
    else:
        with requests.Session() as http:
            info = _perform(http)

    with _UPDATE_CACHE_LOCK:
        _UPDATE_CACHE[cache_key] = (time.monotonic(), info)
    return info


def parse_version(raw: str) -> tuple[tuple[int, ...], int, str]:
    """Parse semver-like string into a sortable tuple (nums, is_final, pre)."""
    text = (raw or "").strip()
    m = _VER_RE.match(text)
    if not m:
        return ((0,), 0, text)
    nums = tuple(int(p) for p in m.group(1).split("."))
    # Pad to at least 3 components so 1.2 == 1.2.0
    if len(nums) < 3:
        nums = nums + (0,) * (3 - len(nums))
    pre = m.group(2) or ""
    # Final releases sort after prereleases of the same numeric version.
    is_final = 0 if pre else 1
    return (nums, is_final, pre)


def is_newer_version(latest: str, current: str) -> bool:
    return parse_version(latest) > parse_version(current)


def current_platform_tag(system: Optional[str] = None, machine: Optional[str] = None) -> str:
    sys_name = (system or platform.system()).lower()
    mach = (machine or platform.machine()).lower()
    if "windows" in sys_name or sys_name == "win32":
        return "windows-arm64" if ("arm" in mach or "aarch" in mach) else "windows-x64"
    if "darwin" in sys_name or "macos" in sys_name:
        return "macos-arm64" if ("arm" in mach or "aarch" in mach) else "macos-x64"
    return "linux-arm64" if ("arm" in mach or "aarch" in mach) else "linux-x64"


def select_asset_for_platform(
    assets: list[dict],
    system: Optional[str] = None,
    machine: Optional[str] = None,
) -> Optional[dict]:
    """Pick the best portable release archive for the given OS/architecture."""
    tag = current_platform_tag(system, machine)
    os_part, arch_part = tag.split("-", 1)

    def _matches(name: str, require_arch: bool = True) -> bool:
        low = name.lower()
        if "setup" in low or "checksum" in low or low.endswith(".txt"):
            return False
        if os_part == "windows":
            if "win" not in low or not low.endswith(".zip"):
                return False
        elif os_part == "macos":
            if ("mac" not in low and "darwin" not in low) or not low.endswith(".zip"):
                return False
        else:
            if "linux" not in low or not (low.endswith(".tar.gz") or low.endswith(".tgz") or low.endswith(".zip")):
                return False
        if not require_arch:
            return True
        if arch_part == "arm64":
            return "arm64" in low or "aarch64" in low or "apple" in low
        return "x64" in low or "x86_64" in low or "amd64" in low or "intel" in low

    # Prefer explicit portable + arch match, then arch match, then OS-only match.
    for require_portable in (True, False):
        for require_arch in (True, False):
            for asset in assets:
                name = str(asset.get("name") or "")
                if require_portable and "portable" not in name.lower():
                    continue
                if _matches(name, require_arch=require_arch):
                    return asset
    return None


def parse_sha256_sums(text: str) -> dict[str, str]:
    """Parse standard sha256sum output lines (`<hash>  <filename>`)."""
    result: dict[str, str] = {}
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts[0].lower(), parts[1].strip().lstrip("*").strip()
        if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
            result[os.path.basename(name)] = digest
    return result


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def check_for_updates(
    repo_slug: str = "",
    *,
    current_version: str = "",
    timeout_s: int = 15,
    api_base_url: str = "https://api.github.com",
    session: Optional[requests.Session] = None,
    use_cache: bool = False,
) -> UpdateInfo:
    """Query GitHub Releases latest endpoint and compare with current app version."""
    bundled_ver, bundled_repo = get_release_info()
    cur_ver = (current_version or bundled_ver).lstrip("vV")
    repo = normalize_repo_slug(repo_slug) or bundled_repo
    if not repo:
        raise UpdateError(
            "No GitHub repository is configured yet. "
            "Open Settings → Updates and enter 'owner/repo'."
        )

    cache_key = (repo.lower(), cur_ver, api_base_url.rstrip("/"))
    if use_cache:
        with _UPDATE_CACHE_LOCK:
            hit = _UPDATE_CACHE.get(cache_key)
            if hit and (time.monotonic() - hit[0]) < _UPDATE_CACHE_TTL_S:
                return hit[1]

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"GdriveDownloader/{cur_ver}",
    }
    url = f"{api_base_url.rstrip('/')}/repos/{repo}/releases/latest"

    def _perform(http: requests.Session) -> UpdateInfo:
        try:
            resp = http.get(url, headers=headers, timeout=timeout_s)
        except requests.RequestException as exc:
            raise UpdateError(f"Could not reach GitHub to check updates: {exc}") from exc

        if resp.status_code == 404:
            raise UpdateError(f"No published releases were found for '{repo}' yet.")
        if resp.status_code in (403, 429):
            raise _github_api_error(resp, "release check")
        if resp.status_code != 200:
            raise UpdateError(f"GitHub returned HTTP {resp.status_code} while checking updates.")

        try:
            data = resp.json()
        except ValueError as exc:
            raise UpdateError("Received invalid JSON from GitHub Releases API.") from exc

        tag = str(data.get("tag_name") or "").strip()
        latest = tag.lstrip("vV")
        if not latest:
            raise UpdateError("Latest GitHub release is missing a version tag.")

        has_upd = is_newer_version(latest, cur_ver)
        assets = list(data.get("assets") or [])
        chosen = select_asset_for_platform(assets) if has_upd else None
        expected_sha = ""
        # Skip downloading SHA256SUMS.txt when already up to date (cuts requests in half!).
        if has_upd and chosen:
            sums_asset = next(
                (a for a in assets if str(a.get("name") or "").lower() in ("sha256sums.txt", "sha256sums")),
                None,
            )
            if sums_asset and sums_asset.get("browser_download_url"):
                try:
                    sums_resp = http.get(
                        str(sums_asset["browser_download_url"]),
                        headers={"User-Agent": headers["User-Agent"]},
                        timeout=timeout_s,
                    )
                    if sums_resp.status_code == 200:
                        sums_map = parse_sha256_sums(sums_resp.text)
                        expected_sha = sums_map.get(str(chosen.get("name") or ""), "")
                except requests.RequestException:
                    pass

        return UpdateInfo(
            current_version=cur_ver,
            latest_version=latest,
            has_update=has_upd,
            repo=repo,
            release_url=str(data.get("html_url") or f"https://github.com/{repo}/releases"),
            release_notes=str(data.get("body") or "").strip(),
            asset_name=str(chosen.get("name") or "") if chosen else "",
            asset_url=str(chosen.get("browser_download_url") or "") if chosen else "",
            asset_size=int(chosen.get("size") or 0) if chosen else 0,
            expected_sha256=expected_sha,
        )

    if session is not None:
        info = _perform(session)
    else:
        with requests.Session() as http:
            info = _perform(http)

    with _UPDATE_CACHE_LOCK:
        _UPDATE_CACHE[cache_key] = (time.monotonic(), info)
    return info


def download_and_verify_update(
    info: UpdateInfo,
    *,
    staging_root: Optional[Path] = None,
    stop_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    session: Optional[requests.Session] = None,
    timeout_s: int = 30,
) -> Path:
    """Download the release archive, verify SHA-256 (if available), and extract safely.

    Returns the extracted `staged_dir` matching the target portable folder layout.
    """
    if not info.asset_url or not info.asset_name:
        raise UpdateError(
            "No downloadable portable package for your operating system was attached to this release."
        )

    work_dir = staging_root or (get_data_dir() / ".update_tmp")
    if work_dir.exists():
        shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    archive_path = work_dir / info.asset_name
    headers = {"User-Agent": f"GdriveDownloader/{info.current_version}"}
    if progress_cb:
        progress_cb(0, info.asset_size, f"Downloading {info.asset_name}…")

    def _download(http: requests.Session) -> None:
        try:
            with http.get(info.asset_url, headers=headers, stream=True, timeout=timeout_s) as resp:
                if resp.status_code != 200:
                    raise UpdateError(f"Failed to download update (HTTP {resp.status_code}).")
                total = int(resp.headers.get("Content-Length") or info.asset_size or 0)
                written = 0
                last_report_t = 0.0
                with open(archive_path, "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=128 * 1024):
                        if stop_event and stop_event.is_set():
                            raise UpdateError("Update cancelled.")
                        if not chunk:
                            continue
                        fh.write(chunk)
                        written += len(chunk)
                        now = time.monotonic()
                        if progress_cb and (now - last_report_t >= 0.1 or (total and written >= total)):
                            progress_cb(written, total, f"Downloading {info.asset_name}…")
                            last_report_t = now
        except requests.RequestException as exc:
            raise UpdateError(f"Network error while downloading update: {exc}") from exc

    try:
        if session is not None:
            _download(session)
        else:
            with requests.Session() as http:
                _download(http)

        if stop_event and stop_event.is_set():
            raise UpdateError("Update cancelled.")

        if info.expected_sha256:
            if progress_cb:
                progress_cb(info.asset_size, info.asset_size, "Verifying checksum…")
            actual = compute_sha256(archive_path)
            if actual != info.expected_sha256.lower():
                raise UpdateError(
                    "Update integrity check (SHA-256) failed — download may be corrupted. Aborting safely."
                )

        if stop_event and stop_event.is_set():
            raise UpdateError("Update cancelled.")

        if progress_cb:
            progress_cb(info.asset_size, info.asset_size, "Extracting update files…")
        raw_extract = work_dir / "extracted"
        safe_extract_archive(archive_path, raw_extract)
        staged_dir = unwrap_single_root_dir(raw_extract)

        if info.update_mode == "repo_sync":
            if progress_cb:
                progress_cb(info.asset_size, info.asset_size, "Verifying repository files…")
            # Remove any protected entries inside staged_dir so user files are never overwritten.
            for p in list(staged_dir.rglob("*")):
                if not p.is_file():
                    continue
                rel = p.relative_to(staged_dir).as_posix()
                if rel == MANIFEST_FILENAME or is_protected_rel_path(rel):
                    try:
                        p.unlink()
                    except OSError:
                        pass
                elif info.remote_tree_shas and rel in info.remote_tree_shas:
                    if not local_file_matches_git_blob(p, info.remote_tree_shas[rel]):
                        raise UpdateError(
                            f"Integrity check failed for '{rel}' — downloaded file does not match GitHub blob SHA-1."
                        )
                    # Keep Windows batch scripts CRLF and POSIX shell launchers LF.
                    low_name = p.name.lower()
                    if sys.platform == "win32" and low_name.endswith((".bat", ".cmd")):
                        raw = p.read_bytes()
                        if b"\x00" not in raw[:4096] and b"\n" in raw and b"\r\n" not in raw:
                            p.write_bytes(raw.replace(b"\n", b"\r\n"))
                    elif os.name != "nt" and low_name.endswith((".sh", ".command")):
                        try:
                            p.chmod(p.stat().st_mode | stat.S_IXUSR)
                        except OSError:
                            pass
        return staged_dir
    except Exception:
        # Clean up partial/corrupt/cancelled staging directory so disk stays tidy.
        shutil.rmtree(work_dir, ignore_errors=True)
        raise


def _ensure_within(base: Path, target: Path, member_name: str) -> None:
    base_abs = os.path.abspath(base)
    target_abs = os.path.abspath(target)
    try:
        common = os.path.commonpath([base_abs, target_abs])
    except ValueError as exc:
        raise UpdateError(f"Unsafe archive path detected: {member_name}") from exc
    if os.path.normcase(common) != os.path.normcase(base_abs):
        raise UpdateError(f"Unsafe archive path detected: {member_name}")


def safe_extract_archive(archive_path: Path, dest_dir: Path) -> None:
    """Safely extract .zip or .tar.gz while blocking Zip-Slip/Tar-Slip and unsafe links."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    low = archive_path.name.lower()
    if low.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.infolist():
                name = member.filename
                clean_name = name.rstrip("/\\") if member.is_dir() else name
                rel = _safe_rel_path(clean_name, context="zip archive")
                target = _resolve_under(dest_dir, rel)
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                # Preserve Unix executable permissions stored by GitHub Actions zip builds.
                unix_mode = (member.external_attr >> 16) & 0o777
                if unix_mode and os.name != "nt":
                    try:
                        os.chmod(target, unix_mode)
                    except OSError:
                        pass
    elif low.endswith(".tar.gz") or low.endswith(".tgz"):
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf.getmembers():
                if member.issym() or member.islnk() or member.isdev():
                    raise UpdateError(f"Unsafe tar entry type rejected: {member.name}")
                clean_name = member.name.rstrip("/\\") if member.isdir() else member.name
                rel = _safe_rel_path(clean_name, context="tar archive")
                target = _resolve_under(dest_dir, rel)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src = tf.extractfile(member)
                    if src is not None:
                        with src, open(target, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        if member.mode and os.name != "nt":
                            try:
                                os.chmod(target, member.mode & 0o777)
                            except OSError:
                                pass
    else:
        raise UpdateError(f"Unsupported update archive format: {archive_path.name}")


def unwrap_single_root_dir(extracted_dir: Path) -> Path:
    """If archive extracted a single top folder (e.g. GdriveDownloader/), return that folder."""
    entries = [p for p in extracted_dir.iterdir()]
    if len(entries) == 1 and entries[0].is_dir():
        # Don't unwrap a macOS `.app` bundle itself — its parent is the portable root.
        if entries[0].suffix == ".app":
            return extracted_dir
        return entries[0]
    return extracted_dir


def is_protected_rel_path(rel_path: str) -> bool:
    """Return True for user data paths and any path that is unsafe to sync."""
    try:
        norm = _safe_rel_path(rel_path, context="manifest")
    except UpdateError:
        return True
    first = norm.split("/", 1)[0].lower()
    if first in PROTECTED_TOP_DIRS:
        return True
    segs = norm.split("/")
    if any(seg.lower() in ("__pycache__",) or seg.lower().endswith(".app") for seg in segs):
        return True
    base = segs[-1].lower()
    if base in {f.lower() for f in PROTECTED_FILES}:
        return True
    if base.endswith(PROTECTED_SUFFIXES):
        return True
    return False


def generate_folder_manifest(folder: Path, version: str, commit_sha: str = "") -> dict[str, object]:
    """Build manifest listing every app-shipped file relative to `folder`."""
    files: list[str] = []
    for p in sorted(folder.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(folder).as_posix()
        if rel == MANIFEST_FILENAME or is_protected_rel_path(rel):
            continue
        files.append(rel)
    data: dict[str, object] = {"version": version, "files": files}
    if commit_sha:
        data["commit_sha"] = commit_sha
    return data


def write_folder_manifest(
    folder: Path,
    version: str,
    commit_sha: str = "",
    tracked_files: Optional[list[str]] = None,
) -> Path:
    if tracked_files is not None:
        safe_files: set[str] = set()
        for name in tracked_files:
            try:
                rel = _safe_rel_path(str(name), context="manifest")
            except UpdateError:
                continue
            if rel != MANIFEST_FILENAME and not is_protected_rel_path(rel):
                safe_files.add(rel)
        manifest: dict[str, object] = {"version": version, "files": sorted(safe_files)}
        if commit_sha:
            manifest["commit_sha"] = commit_sha
    else:
        manifest = generate_folder_manifest(folder, version, commit_sha=commit_sha)
    out = folder / MANIFEST_FILENAME
    tmp = out.with_name(f".{out.name}.tmp")
    try:
        tmp.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        os.replace(tmp, out)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return out


def sync_folder_update(
    staged_dir: Path,
    target_dir: Path,
    *,
    new_version: str = "",
    commit_sha: str = "",
    backup_dir: Optional[Path] = None,
) -> dict[str, list[str]]:
    """Safely apply an update by adding new files, overwriting changed files,
    and removing obsolete previously-shipped app files while preserving user data.

    Rolls back automatically from `backup_dir` if an error occurs mid-update.
    """
    target_dir = Path(target_dir).resolve()
    staged_dir = Path(staged_dir).resolve()
    backup_root = Path(backup_dir) if backup_dir else (target_dir / "data" / ".update_backup")
    if backup_root.exists():
        shutil.rmtree(backup_root, ignore_errors=True)
    backup_root.mkdir(parents=True, exist_ok=True)

    # Read previously shipped app file list (if available) so we only remove obsolete app files,
    # NEVER arbitrary user files sitting in the portable folder!
    old_manifest_path = _resolve_under(target_dir, MANIFEST_FILENAME)
    old_files: set[str] = set()
    if old_manifest_path.exists():
        try:
            data = json.loads(old_manifest_path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict) and isinstance(data.get("files"), list):
                for entry in data["files"]:
                    try:
                        rel = _safe_rel_path(str(entry), context="manifest")
                    except UpdateError:
                        continue
                    if not is_protected_rel_path(rel):
                        old_files.add(rel)
        except (OSError, json.JSONDecodeError):
            old_files = set()

    staged_files: dict[str, Path] = {}
    for p in sorted(staged_dir.rglob("*")):
        if p.is_symlink():
            raise UpdateError(f"Update staging contains a symbolic link: {p}")
        if not p.is_file():
            continue
        rel = _safe_rel_path(p.relative_to(staged_dir).as_posix(), context="staged update")
        if rel == MANIFEST_FILENAME or is_protected_rel_path(rel):
            continue
        _resolve_under(staged_dir, rel)
        staged_files[rel] = p

    to_remove = sorted(f for f in old_files if f not in staged_files and not is_protected_rel_path(f))
    # Preflight all destinations before touching the live app; existing symlinks may point outside it.
    target_paths = {rel: _resolve_under(target_dir, rel) for rel in set(staged_files) | set(to_remove)}

    added: list[str] = []
    overwritten: list[str] = []
    removed: list[str] = []
    backed_up: list[str] = []
    created_new: list[str] = []
    manifest_existed = old_manifest_path.is_file()

    try:
        if manifest_existed:
            shutil.copy2(old_manifest_path, backup_root / MANIFEST_FILENAME)
        # 1. Back up existing files that will be overwritten or removed.
        for rel in sorted(set(staged_files.keys()) | set(to_remove)):
            dst = target_paths[rel]
            if dst.is_file():
                bkp = backup_root / rel
                bkp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst, bkp)
                backed_up.append(rel)

        # 2. Add new files and overwrite existing app files.
        for rel, src in staged_files.items():
            dst = target_paths[rel]
            existed = dst.is_file()
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            if os.name != "nt":
                try:
                    os.chmod(dst, src.stat().st_mode & 0o777)
                except OSError:
                    pass
            if existed:
                overwritten.append(rel)
            else:
                added.append(rel)
                created_new.append(rel)

        # 3. Remove obsolete files from the old release manifest.
        for rel in to_remove:
            dst = target_paths[rel]
            if dst.is_file():
                dst.unlink()
                removed.append(rel)
                # Clean up now-empty parent directories inside target_dir (never target_dir itself).
                parent = dst.parent
                while parent != target_dir and parent.exists():
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent

        # 4. Write refreshed manifest.
        version_to_write = new_version
        if not version_to_write:
            manifest_src = staged_dir / MANIFEST_FILENAME
            if manifest_src.exists():
                try:
                    version_to_write = str(json.loads(manifest_src.read_text(encoding="utf-8")).get("version") or "")
                except (OSError, json.JSONDecodeError):
                    pass
        write_folder_manifest(
            target_dir,
            version_to_write or "unknown",
            commit_sha=commit_sha,
            tracked_files=sorted(staged_files.keys()),
        )
    except Exception:
        # Roll back atomically from backup_root.
        for rel in created_new:
            try:
                target_paths[rel].unlink(missing_ok=True)
            except OSError:
                pass
        for rel in backed_up:
            try:
                src_bkp = backup_root / rel
                dst = target_paths[rel]
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_bkp, dst)
            except OSError:
                pass
        try:
            if manifest_existed:
                shutil.copy2(backup_root / MANIFEST_FILENAME, old_manifest_path)
            else:
                old_manifest_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        shutil.rmtree(backup_root, ignore_errors=True)

    return {"added": added, "overwritten": overwritten, "removed": removed}


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def launch_detached_updater(
    staged_dir: Path,
    target_dir: Optional[Path] = None,
    new_version: str = "",
    commit_sha: str = "",
) -> None:
    """Spawn a detached OS-native script to wait for exit, sync folder (add/overwrite/remove), and relaunch."""
    app_root = (target_dir or get_portable_root()).resolve()
    pid = os.getpid()
    tmp_dir = get_data_dir() / ".update_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    backup_dir = tmp_dir / "backup"
    # Never let remnants of an earlier failed apply act as the current rollback set.
    shutil.rmtree(backup_dir, ignore_errors=True)

    relaunch_exe = str(Path(sys.executable).resolve())
    relaunch_args = ""
    if not getattr(sys, "frozen", False):
        main_py = str((app_root / "main.py").resolve())
        relaunch_args = f'"{main_py}"'

    if sys.platform == "win32":
        script_path = tmp_dir / "apply_update.ps1"
        ps_body = f"""
$ErrorActionPreference = 'Stop'
$pidToWait = {pid}
$staged = {_ps_quote(str(staged_dir.resolve()))}
$target = {_ps_quote(str(app_root))}
$backup = {_ps_quote(str(backup_dir.resolve()))}
$manifestPath = Join-Path $target '{MANIFEST_FILENAME}'
$newVersion = {_ps_quote(new_version)}
$commitSha = {_ps_quote(commit_sha)}
$relaunchExe = {_ps_quote(relaunch_exe)}
$relaunchArgs = {_ps_quote(relaunch_args)}

$protectedDirs = @('data', 'downloads', '.git', '.venv', 'venv', '.env', '.runtime', 'runtime', 'python', '__pycache__', 'build', 'dist')
$protectedFiles = @('{PORTABLE_FLAG_NAME}', 'user_config.json', 'python.exe')
$protectedSuffixes = @('.sqlite', '.sqlite-wal', '.sqlite-shm', '.gdrive_part', '.lnk', '.desktop', '.pyc', '.pyo')

function Normalize-RelPath([string]$rel) {{
    $n = ($rel.Replace('\\', '/') -replace '^(\\./)+', '').TrimStart('/')
    return $n
}}

function Test-Protected([string]$rel) {{
    $rawSegments = $rel.Replace('\\', '/').Split('/')
    if ([System.IO.Path]::IsPathRooted($rel) -or $rel.Contains(':') -or ($rawSegments -contains '..') -or ($rawSegments -contains '.')) {{ return $true }}
    $n = Normalize-RelPath $rel
    if ([string]::IsNullOrWhiteSpace($n)) {{ return $true }}
    $segs = $n -split '/'
    $first = $segs[0].ToLower()
    if ($protectedDirs -contains $first) {{ return $true }}
    foreach ($s in $segs) {{
        if ($s.ToLower() -eq '__pycache__' -or $s.ToLower().EndsWith('.app')) {{ return $true }}
    }}
    $base = [System.IO.Path]::GetFileName($n).ToLower()
    if ($protectedFiles -contains $base) {{ return $true }}
    foreach ($suf in $protectedSuffixes) {{
        if ($base.EndsWith($suf)) {{ return $true }}
    }}
    return $false
}}

function Resolve-TargetPath([string]$rel) {{
    $full = [System.IO.Path]::GetFullPath((Join-Path $target ($rel.Replace('/', '\\'))))
    $root = [System.IO.Path]::GetFullPath($target).TrimEnd([char[]]@('\\', '/'))
    $prefix = $root + [System.IO.Path]::DirectorySeparatorChar
    if (-not $full.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)) {{
        throw "Update path escapes target: $rel"
    }}
    $current = $target
    foreach ($segment in ($rel -split '/')) {{
        $current = Join-Path $current $segment
        if (Test-Path -LiteralPath $current) {{
            $existing = Get-Item -LiteralPath $current -Force
            if (($existing.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {{
                throw "Update path crosses a reparse point: $rel"
            }}
        }}
    }}
    return $full
}}

try {{
    $proc = Get-Process -Id $pidToWait -ErrorAction SilentlyContinue
    if ($proc -and -not $proc.WaitForExit(180000)) {{
        Remove-Item -Path {_ps_quote(str(tmp_dir.resolve()))} -Recurse -Force -ErrorAction SilentlyContinue
        exit 1
    }}
}} catch {{}}
Start-Sleep -Milliseconds 600

$oldFiles = @()
if (Test-Path $manifestPath) {{
    try {{
        $m = Get-Content $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($m.files) {{ $oldFiles = @($m.files) }}
    }} catch {{ $oldFiles = @() }}
}}

$stagedFiles = @{{}}
Get-ChildItem -Path $staged -Recurse -File -Force | ForEach-Object {{
    $rel = $_.FullName.Substring($staged.Length).TrimStart('\\', '/').Replace('\\', '/')
    if ($rel -ne '{MANIFEST_FILENAME}' -and -not (Test-Protected $rel)) {{
        $stagedFiles[$rel] = $_.FullName
    }}
}}

$toRemove = @()
foreach ($old in $oldFiles) {{
    $rel = Normalize-RelPath $old
    if (-not $stagedFiles.ContainsKey($rel) -and -not (Test-Protected $rel)) {{
        $toRemove += $rel
    }}
}}

New-Item -ItemType Directory -Path $backup -Force | Out-Null
$backedUp = @()
$createdNew = @()
$manifestExisted = Test-Path $manifestPath -PathType Leaf
if ($manifestExisted) {{
    $manifestItem = Get-Item -LiteralPath $manifestPath -Force
    if (($manifestItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {{ throw 'App manifest may not be a symlink/reparse point.' }}
}}
$manifestBackup = Join-Path $backup '{MANIFEST_FILENAME}'
if ($manifestExisted) {{ Copy-Item -Path $manifestPath -Destination $manifestBackup -Force }}

try {{
    foreach ($rel in ($stagedFiles.Keys + $toRemove | Select-Object -Unique)) {{
        $dst = Resolve-TargetPath $rel
        if (Test-Path $dst -PathType Leaf) {{
            $bkp = Join-Path $backup ($rel.Replace('/', '\\'))
            New-Item -ItemType Directory -Path ([System.IO.Path]::GetDirectoryName($bkp)) -Force | Out-Null
            Copy-Item -Path $dst -Destination $bkp -Force
            $backedUp += $rel
        }}
    }}

    foreach ($rel in $stagedFiles.Keys) {{
        $dst = Resolve-TargetPath $rel
        $existed = Test-Path $dst -PathType Leaf
        New-Item -ItemType Directory -Path ([System.IO.Path]::GetDirectoryName($dst)) -Force | Out-Null
        Copy-Item -Path $stagedFiles[$rel] -Destination $dst -Force
        if (-not $existed) {{ $createdNew += $rel }}
    }}

    foreach ($rel in $toRemove) {{
        $dst = Resolve-TargetPath $rel
        if (Test-Path $dst -PathType Leaf) {{
            Remove-Item -Path $dst -Force
            $parent = [System.IO.Path]::GetDirectoryName($dst)
            while ($parent -and ($parent -ne $target) -and (Test-Path $parent)) {{
                $children = Get-ChildItem -Path $parent -Force -ErrorAction SilentlyContinue
                if (-not $children) {{
                    Remove-Item -Path $parent -Force -ErrorAction SilentlyContinue
                    $parent = [System.IO.Path]::GetDirectoryName($parent)
                }} else {{ break }}
            }}
        }}
    }}

    $manifestObj = @{{ version = $newVersion; commit_sha = $commitSha; files = @($stagedFiles.Keys | Sort-Object) }}
    $manifestJson = $manifestObj | ConvertTo-Json -Depth 4
    $manifestTmp = $manifestPath + '.gdrive_update_tmp'
    [System.IO.File]::WriteAllText($manifestTmp, $manifestJson, [System.Text.UTF8Encoding]::new($false))
    Move-Item -Path $manifestTmp -Destination $manifestPath -Force
}} catch {{
    foreach ($rel in $createdNew) {{
        $p = Resolve-TargetPath $rel
        if (Test-Path $p) {{ Remove-Item -Path $p -Force -ErrorAction SilentlyContinue }}
    }}
    foreach ($rel in $backedUp) {{
        $b = Join-Path $backup ($rel.Replace('/', '\\'))
        $d = Resolve-TargetPath $rel
        if (Test-Path $b) {{
            New-Item -ItemType Directory -Path ([System.IO.Path]::GetDirectoryName($d)) -Force | Out-Null
            Copy-Item -Path $b -Destination $d -Force -ErrorAction SilentlyContinue
        }}
    }}
    if ($manifestExisted) {{
        Copy-Item -Path $manifestBackup -Destination $manifestPath -Force -ErrorAction SilentlyContinue
    }} else {{
        Remove-Item -Path $manifestPath -Force -ErrorAction SilentlyContinue
    }}
    Remove-Item -Path ($manifestPath + '.gdrive_update_tmp') -Force -ErrorAction SilentlyContinue
    throw
}}

if ($relaunchArgs) {{
    Start-Process -FilePath $relaunchExe -ArgumentList $relaunchArgs -WorkingDirectory $target
}} else {{
    Start-Process -FilePath $relaunchExe -WorkingDirectory $target
}}
Start-Sleep -Seconds 1
Remove-Item -Path {_ps_quote(str(tmp_dir.resolve()))} -Recurse -Force -ErrorAction SilentlyContinue
"""
        script_path.write_text(ps_body, encoding="utf-8")
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        subprocess.Popen(
            [
                "powershell",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
            ],
            creationflags=creationflags,
            startupinfo=si,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        return

    # macOS / Linux POSIX detached updater script (calls python-free file sync via cp/rm using staged list).
    script_path = tmp_dir / "apply_update.sh"
    old_list_file = tmp_dir / "old_files.txt"
    new_list_file = tmp_dir / "new_files.txt"
    remove_list_file = tmp_dir / "remove_files.txt"
    manifest_src = staged_dir / MANIFEST_FILENAME

    old_files: set[str] = set()
    old_manifest = app_root / MANIFEST_FILENAME
    if old_manifest.exists():
        try:
            old_data = json.loads(old_manifest.read_text(encoding="utf-8-sig"))
            old_files = {
                _strip_leading_rel(str(f))
                for f in old_data.get("files", [])
                if not is_protected_rel_path(str(f))
            }
        except (OSError, json.JSONDecodeError):
            pass

    new_files = sorted(
        p.relative_to(staged_dir).as_posix()
        for p in staged_dir.rglob("*")
        if p.is_file()
        and p.relative_to(staged_dir).as_posix() != MANIFEST_FILENAME
        and not is_protected_rel_path(p.relative_to(staged_dir).as_posix())
    )
    new_set = set(new_files)
    remove_files = sorted(f for f in old_files if f not in new_set and not is_protected_rel_path(f))

    old_list_file.write_text("\n".join(sorted(old_files)) + "\n", encoding="utf-8")
    new_list_file.write_text("\n".join(new_files) + "\n", encoding="utf-8")
    remove_list_file.write_text("\n".join(remove_files) + "\n", encoding="utf-8")
    new_manifest_tmp = tmp_dir / "new_manifest.json"
    manifest_payload: dict[str, object] = {"version": new_version, "files": new_files}
    if commit_sha:
        manifest_payload["commit_sha"] = commit_sha
    new_manifest_tmp.write_text(json.dumps(manifest_payload, indent=2), encoding="utf-8")

    if sys.platform == "darwin" and relaunch_exe.endswith("/Contents/MacOS/" + Path(relaunch_exe).name):
        bundle = str(Path(relaunch_exe).parents[2])
        relaunch_cmd = f"open {shlex.quote(bundle)}"
    elif not getattr(sys, "frozen", False):
        relaunch_cmd = f"{shlex.quote(relaunch_exe)} {shlex.quote(str(app_root / 'main.py'))} &"
    else:
        relaunch_cmd = f"{shlex.quote(relaunch_exe)} &"

    sh_body = f"""#!/bin/sh
PID={pid}
STAGED={shlex.quote(str(staged_dir.resolve()))}
TARGET={shlex.quote(str(app_root))}
TMP={shlex.quote(str(tmp_dir.resolve()))}
OLD_LIST={shlex.quote(str(old_list_file.resolve()))}
NEW_LIST={shlex.quote(str(new_list_file.resolve()))}
REMOVE_LIST={shlex.quote(str(remove_list_file.resolve()))}
NEW_MANIFEST={shlex.quote(str(new_manifest_tmp.resolve()))}
BACKUP="$TMP/backup"
CREATED="$TMP/created_files.txt"
MANIFEST_EXISTED=0
: > "$CREATED"
mkdir -p "$BACKUP"

i=0
while kill -0 "$PID" 2>/dev/null && [ $i -lt 360 ]; do
  sleep 0.5
  i=$((i + 1))
done
if kill -0 "$PID" 2>/dev/null; then
  rm -rf "$TMP"
  exit 1
fi
sleep 0.5

safe_rel() {{
  case "$1" in ""|/*|../*|*/../*|*/..|./*|*/./*|*/.|*:*|*\\\\*) return 1 ;; esac
  return 0
}}
target_is_safe() {{
  safe_rel "$1" || return 1
  # Keep caller variables (notably the outer manifest-list `rel`) untouched.
  check_rel=$1
  check_path=$TARGET
  while [ -n "$check_rel" ]; do
    check_part=${{check_rel%%/*}}
    if [ "$check_rel" = "$check_part" ]; then check_rel=""; else check_rel=${{check_rel#*/}}; fi
    check_path="$check_path/$check_part"
    [ -L "$check_path" ] && return 1
  done
  return 0
}}
rollback() {{
  trap - ERR
  if [ -f "$CREATED" ]; then
    while IFS= read -r rel; do
      target_is_safe "$rel" && rm -f "$TARGET/$rel" 2>/dev/null || true
    done < "$CREATED"
  fi

  if [ -d "$BACKUP" ]; then
    (cd "$BACKUP" && find . -type f) | while IFS= read -r rel; do
      rel="${{rel#./}}"
      target_is_safe "$rel" || continue
      mkdir -p "$TARGET/$(dirname "$rel")"
      cp -p "$BACKUP/$rel" "$TARGET/$rel" 2>/dev/null || true
    done
  fi
  if [ "$MANIFEST_EXISTED" -eq 0 ]; then rm -f "$TARGET/{MANIFEST_FILENAME}"; fi
  rm -rf "$TMP"
  exit 1
}}

trap rollback ERR 2>/dev/null || true

# Backup the manifest and files to be overwritten or removed
if [ -L "$TARGET/{MANIFEST_FILENAME}" ]; then rm -rf "$TMP"; exit 1; fi
if [ -f "$TARGET/{MANIFEST_FILENAME}" ]; then
  MANIFEST_EXISTED=1
  cp -p "$TARGET/{MANIFEST_FILENAME}" "$BACKUP/{MANIFEST_FILENAME}.tmp" || rollback
  mv -f "$BACKUP/{MANIFEST_FILENAME}.tmp" "$BACKUP/{MANIFEST_FILENAME}" || rollback
fi
for listf in "$NEW_LIST" "$REMOVE_LIST"; do
  while IFS= read -r rel; do
    [ -z "$rel" ] && continue
    target_is_safe "$rel" || rollback
    if [ -f "$TARGET/$rel" ]; then
      mkdir -p "$BACKUP/$(dirname "$rel")"
      cp -p "$TARGET/$rel" "$BACKUP/$rel" || rollback
    fi
  done < "$listf"
done

# Add and overwrite files
while IFS= read -r rel; do
  [ -z "$rel" ] && continue
  target_is_safe "$rel" || rollback
  mkdir -p "$TARGET/$(dirname "$rel")" || rollback
  if [ ! -e "$TARGET/$rel" ]; then printf '%s\\n' "$rel" >> "$CREATED"; fi
  cp -p "$STAGED/$rel" "$TARGET/$rel" || rollback
done < "$NEW_LIST"

# Remove obsolete app files
while IFS= read -r rel; do
  [ -z "$rel" ] && continue
  target_is_safe "$rel" || rollback
  rm -f "$TARGET/$rel" || rollback
  rmdir -p "$(dirname "$TARGET/$rel")" 2>/dev/null || true
done < "$REMOVE_LIST"

cp -f "$NEW_MANIFEST" "$TARGET/{MANIFEST_FILENAME}" || rollback
{relaunch_cmd}
sleep 1
rm -rf "$TMP"
"""
    script_path.write_text(sh_body, encoding="utf-8")
    script_path.chmod(script_path.stat().st_mode | stat.S_IXUSR)
    subprocess.Popen(["sh", str(script_path)], close_fds=True, start_new_session=True)
