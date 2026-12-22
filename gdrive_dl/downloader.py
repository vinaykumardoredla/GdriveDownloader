"""Failsafe sequential file downloader with HTTP Range resume, confirm bypass, and verification."""

from __future__ import annotations

from datetime import datetime
import hashlib
from http.client import HTTPException, IncompleteRead
import os
import random
import shutil
import threading
import time
from typing import Callable, Optional

import requests
from urllib3.exceptions import HTTPError as Urllib3HTTPError, ProtocolError

_NETWORK_ERRORS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.ChunkedEncodingError,
    ProtocolError,
    Urllib3HTTPError,
    IncompleteRead,
    HTTPException,
)

from .drive_client import (
    DriveClient,
    classify_html_page,
    extract_confirm_request,
    parse_content_disposition_filename,
    parse_content_range,
    parse_retry_after,
)
from .integrity import (
    BlockHashTracker,
    choose_block_size,
    compute_bytes_sha256,
    compute_file_hashes,
    detect_hardware_profile,
    verify_partial_blocks,
)
from .models import (
    AccessDeniedError,
    AppSettings,
    CaptchaRequiredError,
    ConflictPolicy,
    DownloadCancelledError,
    DownloadItem,
    DownloadPausedError,
    InsufficientDiskSpaceError,
    ItemKind,
    ItemStatus,
    NotFoundError,
    QuotaExceededError,
    RateLimitError,
    TransientNetworkError,
)
from .path_utils import (
    ensure_extension,
    ensure_parent_dir,
    format_bytes,
    get_free_disk_bytes,
    get_part_path,
    guess_extension_from_mime,
    join_rel_path,
    normalize_rel_path,
    safe_resolve_dest_path,
    sanitize_name,
    to_fs_path,
)
from .state_store import StateStore

ProgressCallback = Callable[[DownloadItem, int, Optional[int], float, Optional[float]], None]
LogCallback = Callable[[str, str], None]

_MAX_HTML_INSPECT_BYTES = 512 * 1024
_CHECKPOINT_INTERVAL_S = 1.0
_CHECKPOINT_INTERVAL_BYTES = 2 * 1024 * 1024


def compute_file_md5(path: str) -> str:
    md5_hex, _ = compute_file_hashes(path, need_md5=True, need_sha256=False)
    return md5_hex or ""


def parse_iso_timestamp(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        cleaned = value.replace("Z", "+00:00")
        return datetime.fromisoformat(cleaned).timestamp()
    except ValueError:
        return None


def _replace_with_retry(src: str, dst: str, retries: int = 5) -> None:
    """Atomically replace `dst` with `src`, briefly retrying transient Windows file locks."""
    last_err: Optional[Exception] = None
    for attempt in range(retries):
        try:
            os.replace(to_fs_path(src), to_fs_path(dst))
            return
        except PermissionError as exc:
            last_err = exc
            time.sleep(0.25 * (attempt + 1))
    if last_err:
        raise last_err


def _is_strong_etag(etag: Optional[str]) -> bool:
    return bool(etag) and not etag.strip().startswith("W/")


def _require_identity_encoding(resp: requests.Response, item_name: str) -> None:
    """Reject transparent HTTP compression: byte ranges must map to on-disk bytes exactly."""
    encoding = (resp.headers.get("Content-Encoding") or "").strip().lower()
    if encoding not in ("", "identity"):
        raise TransientNetworkError(
            f"Server returned {encoding!r}-encoded bytes for '{item_name}'; refusing a potentially unsafe binary transfer."
        )


def _complete_range_size(
    content_range: Optional[str],
    content_length: Optional[int],
    requested_start: int,
    expected_size: Optional[int],
) -> int:
    """Validate that a 206 response contains exactly the requested suffix through EOF."""
    start, end, total = parse_content_range(content_range)
    if start != requested_start or end is None or end < start:
        raise TransientNetworkError("Server returned an invalid Content-Range for a binary download.")
    range_length = end - start + 1
    if content_length is not None and content_length != range_length:
        raise TransientNetworkError("Content-Length does not match the returned byte range.")

    full_size = total if total is not None else expected_size
    if full_size is None or full_size <= 0 or end != full_size - 1:
        raise TransientNetworkError("Server returned an incomplete or unverifiable byte range.")
    if expected_size is not None and total is not None and expected_size != total:
        raise TransientNetworkError("Remote file size changed while resuming the download.")
    return full_size


def _check_control(stop_event: threading.Event, pause_event: threading.Event) -> None:
    if stop_event.is_set():
        raise DownloadCancelledError("Stopped by user")
    if pause_event.is_set():
        raise DownloadPausedError("Paused by user")


def _interruptible_sleep(
    seconds: float,
    stop_event: threading.Event,
    pause_event: threading.Event,
) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        _check_control(stop_event, pause_event)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        stop_event.wait(min(0.2, remaining))


class FileDownloader:
    """Downloads a single Drive item safely with resume, retries, and integrity checks."""

    def __init__(
        self,
        client: DriveClient,
        store: StateStore,
        settings: AppSettings,
        *,
        stop_event: Optional[threading.Event] = None,
        pause_event: Optional[threading.Event] = None,
        progress_cb: Optional[ProgressCallback] = None,
        log_cb: Optional[LogCallback] = None,
    ):
        self.client = client
        self.store = store
        self.settings = settings
        self.stop_event = stop_event or threading.Event()
        self.pause_event = pause_event or threading.Event()
        self.progress_cb = progress_cb
        self.log_cb = log_cb
        self._hw_profile = detect_hardware_profile()
        self._io_buffer = max(256 * 1024, self._hw_profile.io_buffer_bytes)

    def _log(self, level: str, message: str) -> None:
        if self.log_cb:
            self.log_cb(level, message)

    def _check_disk_space(self, needed_bytes: int) -> None:
        reserve = max(0, self.settings.min_free_disk_mb) * 1024 * 1024
        free = get_free_disk_bytes(self.store.dest_dir)
        required = max(0, needed_bytes) + reserve
        if free < required:
            raise InsufficientDiskSpaceError(
                f"Low disk space: {format_bytes(free)} free, need at least {format_bytes(required)} "
                f"(includes {self.settings.min_free_disk_mb} MB safety reserve)."
            )

    def _write_unsupported_shortcut(self, item: DownloadItem) -> None:
        if not self.settings.save_url_shortcuts_for_unsupported:
            self.store.update_item(
                item.item_uid,
                status=ItemStatus.UNSUPPORTED,
                last_error="Google app item cannot be exported as a regular file",
            )
            return
        rel = item.local_rel_path
        if not rel.lower().endswith(".url"):
            rel = f"{rel}.url"
        final_path = safe_resolve_dest_path(self.store.dest_dir, rel)
        ensure_parent_dir(final_path)
        content = f"[InternetShortcut]\r\nURL={item.drive_url}\r\n"
        tmp_path = get_part_path(final_path)
        with open(tmp_path, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
        _replace_with_retry(tmp_path, final_path)
        shortcut_size = len(content.encode("utf-8"))
        self.store.update_item(
            item.item_uid,
            local_rel_path=rel,
            status=ItemStatus.DONE,
            expected_size=shortcut_size,
            bytes_downloaded=shortcut_size,
            last_error="Saved .url link shortcut (Google web app link)",
        )
        self._log("INFO", f"Saved clickable link shortcut: {item.name}")

    def _try_copy_existing_duplicate(self, item: DownloadItem, final_path: str) -> bool:
        """If the exact same Drive file ID was already verified locally, copy locally instead of re-downloading."""
        existing = self.store.find_completed_by_effective_id(item.effective_id)
        if not existing or existing.item_uid == item.item_uid:
            return False
        if existing.kind != item.kind:
            return False
        try:
            src_path = safe_resolve_dest_path(self.store.dest_dir, existing.local_rel_path)
        except ValueError:
            return False
        if not os.path.isfile(src_path):
            return False
        src_size = os.path.getsize(src_path)
        if item.expected_size is not None and src_size != item.expected_size:
            return False

        self._check_disk_space(src_size)
        ensure_parent_dir(final_path)
        part_path = get_part_path(final_path)
        shutil.copy2(to_fs_path(src_path), to_fs_path(part_path))
        copied_sha256 = existing.local_sha256
        if self.settings.verify_integrity or (item.md5_checksum and self.settings.verify_md5):
            need_md5 = bool(item.md5_checksum and self.settings.verify_md5)
            got_md5, got_sha = compute_file_hashes(
                part_path, need_md5=need_md5, need_sha256=self.settings.verify_integrity
            )
            if need_md5 and got_md5 and got_md5.lower() != item.md5_checksum.lower():  # type: ignore[union-attr]
                try:
                    os.remove(part_path)
                except OSError:
                    pass
                self._log("WARN", f"Local duplicate MD5 mismatch for '{item.name}' — downloading fresh copy.")
                return False
            if existing.local_sha256 and got_sha and got_sha.lower() != existing.local_sha256.lower():
                try:
                    os.remove(part_path)
                except OSError:
                    pass
                self._log("WARN", f"Local duplicate SHA-256 mismatch for '{item.name}' — downloading fresh copy.")
                return False
            copied_sha256 = got_sha or copied_sha256
        _replace_with_retry(part_path, final_path)
        self.store.update_item(
            item.item_uid,
            status=ItemStatus.DONE,
            bytes_downloaded=src_size,
            expected_size=item.expected_size if item.expected_size is not None else src_size,
            md5_checksum=item.md5_checksum or existing.md5_checksum,
            local_sha256=copied_sha256,
            clear_part_blocks=True,
            last_verified_at=time.time(),
            integrity_status="ok" if copied_sha256 else "",
            last_error=f"Copied from local duplicate ({existing.local_rel_path})",
        )
        self._log("OK", f"Copied locally & verified (avoided duplicate download): {item.local_rel_path}")
        return True

    def _maybe_update_filename_from_response(
        self,
        item: DownloadItem,
        resp: requests.Response,
    ) -> tuple[str, str]:
        """Refine placeholder standalone filenames using Content-Disposition header."""
        rel = normalize_rel_path(item.local_rel_path)
        parent_rel = "/".join(rel.split("/")[:-1]) if "/" in rel else ""
        base_name = rel.split("/")[-1] if rel else sanitize_name(item.name, item.item_id)

        is_placeholder = base_name in (
            f"item_{item.item_id[:8]}",
            f"file_{item.item_id[:8]}",
            item.item_id,
        )
        cd_name = parse_content_disposition_filename(resp.headers.get("Content-Disposition"))
        if cd_name and is_placeholder:
            new_base = sanitize_name(cd_name, item.item_id)
            if new_base != base_name:
                new_rel = join_rel_path(parent_rel, new_base)
                final_candidate = safe_resolve_dest_path(self.store.dest_dir, new_rel)
                if not os.path.exists(final_candidate):
                    # Move existing part file if any.
                    old_final = safe_resolve_dest_path(self.store.dest_dir, rel)
                    old_part = get_part_path(old_final)
                    new_part = get_part_path(final_candidate)
                    if os.path.isfile(old_part) and not os.path.exists(new_part):
                        ensure_parent_dir(new_part)
                        os.replace(old_part, new_part)
                    item.local_rel_path = new_rel
                    item.name = cd_name
                    self.store.update_item(item.item_uid, local_rel_path=new_rel, name=cd_name)
                    return new_rel, final_candidate

        # Ensure Workspace export file has the chosen export extension.
        export_fmt = self.settings.export_format_for(item.kind)
        if export_fmt:
            new_base = ensure_extension(base_name, export_fmt)
            if new_base != base_name:
                new_rel = join_rel_path(parent_rel, new_base)
                item.local_rel_path = new_rel
                self.store.update_item(item.item_uid, local_rel_path=new_rel)
                return new_rel, safe_resolve_dest_path(self.store.dest_dir, new_rel)

        # If a placeholder standalone item had no extension and Content-Type is specific,
        # keep real Drive filenames (including extensionless ones like 'item_data') untouched!
        if base_name == f"item_{item.item_id[:8]}" and "." not in base_name:
            ext = guess_extension_from_mime(resp.headers.get("Content-Type"))
            if ext:
                new_base = sanitize_name(f"{base_name}{ext}", item.item_id)
                new_rel = join_rel_path(parent_rel, new_base)
                item.local_rel_path = new_rel
                self.store.update_item(item.item_uid, local_rel_path=new_rel)
                return new_rel, safe_resolve_dest_path(self.store.dest_dir, new_rel)

        return rel, safe_resolve_dest_path(self.store.dest_dir, rel)

    def _open_drive_stream(
        self,
        item: DownloadItem,
        resume_offset: int,
        saved_etag: Optional[str],
    ) -> requests.Response:
        """Open a streaming response for binary or Workspace export, handling confirm forms."""
        headers: dict[str, str] = {"Accept-Encoding": "identity"}
        is_export = item.kind in (
            ItemKind.GOOGLE_DOC,
            ItemKind.GOOGLE_SHEET,
            ItemKind.GOOGLE_SLIDE,
            ItemKind.GOOGLE_DRAWING,
        )
        allow_html_result = is_export and self.settings.export_format_for(item.kind) == "html"

        if not is_export and resume_offset > 0:
            headers["Range"] = f"bytes={resume_offset}-"
            if _is_strong_etag(saved_etag):
                headers["If-Range"] = saved_etag

        if is_export:
            fmt = self.settings.export_format_for(item.kind) or "pdf"
            candidates = [
                self.client.build_workspace_export_url(
                    item.effective_id, item.kind, fmt, item.resource_key
                )
            ]
        else:
            candidates = self.client.build_binary_download_urls(
                item.effective_id, item.resource_key
            )

        last_err: Optional[Exception] = None
        for idx, (url, params) in enumerate(candidates):
            _check_control(self.stop_event, self.pause_event)
            try:
                resp = self.client.session.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=self.client.timeout_s,
                    stream=True,
                    allow_redirects=True,
                )
            except _NETWORK_ERRORS as exc:
                last_err = TransientNetworkError(f"Connection error: {exc}")
                continue
            except requests.RequestException as exc:
                last_err = TransientNetworkError(f"Request error: {exc}")
                continue

            if resp.status_code == 404 and idx + 1 < len(candidates):
                resp.close()
                last_err = NotFoundError(f"Not found at {url}")
                continue

            # 416 Range Not Satisfiable is handled explicitly by caller.
            if resp.status_code == 416:
                return resp

            # If a server returns HTTP 400/500 to our Range request on first try, let caller handle.
            try:
                self.client._check_http_error(resp, item.name)
            except (QuotaExceededError, AccessDeniedError, CaptchaRequiredError, RateLimitError):
                resp.close()
                raise
            except NotFoundError as exc:
                resp.close()
                last_err = exc
                if idx + 1 < len(candidates):
                    continue
                raise
            except TransientNetworkError as exc:
                resp.close()
                last_err = exc
                if idx + 1 < len(candidates):
                    continue
                raise

            if resp.status_code not in (200, 206):
                code = resp.status_code
                resp.close()
                raise TransientNetworkError(f"Unexpected HTTP status {code} for {item.name}")

            ctype = (resp.headers.get("Content-Type") or "").lower()
            has_attachment = "attachment" in (resp.headers.get("Content-Disposition") or "").lower()
            if "text/html" in ctype and not has_attachment and not allow_html_result:
                # Inspect Drive interstitial HTML page (virus scan confirm / quota / login / not found).
                raw_html = b""
                try:
                    for chunk in resp.iter_content(chunk_size=16384):
                        raw_html += chunk
                        if len(raw_html) >= _MAX_HTML_INSPECT_BYTES:
                            break
                finally:
                    resp.close()
                html = raw_html.decode(resp.encoding or "utf-8", errors="replace")
                cls = classify_html_page(html, resp.url)
                if cls == "captcha":
                    raise CaptchaRequiredError(
                        f"Google requested human verification (CAPTCHA) for '{item.name}'."
                    )
                if cls == "quota":
                    raise QuotaExceededError(
                        f"Download quota exceeded for '{item.name}'. Try again later (usually 24h)."
                    )
                if cls == "access_denied":
                    raise AccessDeniedError(
                        f"Access denied for '{item.name}'. Check link sharing settings."
                    )
                if cls == "not_found":
                    raise NotFoundError(f"File not found or deleted: '{item.name}'.")
                if cls == "confirm":
                    confirm_req = extract_confirm_request(html, resp.url)
                    if not confirm_req:
                        raise TransientNetworkError(
                            f"Could not parse Google Drive confirmation form for '{item.name}'."
                        )
                    confirm_url, confirm_params = confirm_req
                    self._log("INFO", f"Bypassing large-file scan warning for: {item.name}")
                    confirm_resp = self.client.session.get(
                        confirm_url,
                        params=confirm_params or None,
                        headers=headers,
                        timeout=self.client.timeout_s,
                        stream=True,
                        allow_redirects=True,
                    )
                    if confirm_resp.status_code == 416:
                        return confirm_resp
                    try:
                        self.client._check_http_error(confirm_resp, item.name)
                    except Exception:
                        confirm_resp.close()
                        raise
                    c_ctype = (confirm_resp.headers.get("Content-Type") or "").lower()
                    c_attach = "attachment" in (confirm_resp.headers.get("Content-Disposition") or "").lower()
                    if "text/html" in c_ctype and not c_attach:
                        raw2 = confirm_resp.raw.read(_MAX_HTML_INSPECT_BYTES, decode_content=True) if confirm_resp.raw else b""
                        confirm_resp.close()
                        html2 = raw2.decode(confirm_resp.encoding or "utf-8", errors="replace")
                        self.client._check_html_errors(html2, confirm_resp.url, item.name)
                        raise TransientNetworkError(
                            f"Received unexpected HTML page instead of file '{item.name}'."
                        )
                    return confirm_resp

                # Real HTML file served without Content-Disposition: attachment — allow if it is NOT a Drive interstitial.
                is_html_file = item.name.lower().endswith((".html", ".htm", ".xhtml"))
                if (
                    is_html_file
                    and "google drive" not in html.lower()
                    and "docs.google.com" not in html.lower()
                ):
                    retry_resp = self.client.session.get(
                        url,
                        params=params,
                        headers=headers,
                        timeout=self.client.timeout_s,
                        stream=True,
                        allow_redirects=True,
                    )
                    try:
                        self.client._check_http_error(retry_resp, item.name)
                    except Exception:
                        retry_resp.close()
                        raise
                    return retry_resp

                # Real HTML page without attachment header: only reject if Drive-flavored error.
                if "google drive" in html.lower() or "docs.google.com" in html.lower():
                    raise TransientNetworkError(
                        f"Google Drive returned an HTML page instead of file '{item.name}'."
                    )
                raise TransientNetworkError(
                    f"Server returned unexpected HTML instead of file '{item.name}'."
                )

            return resp

        if last_err:
            raise last_err
        raise TransientNetworkError(f"Failed to connect to download endpoints for '{item.name}'.")

    def _fetch_byte_range(
        self,
        item: DownloadItem,
        start: int,
        end: int,
        saved_etag: Optional[str],
    ) -> Optional[bytes]:
        """Fetch an exact closed byte range `[start, end]` for surgical block repair."""
        expected_len = end - start + 1
        headers: dict[str, str] = {
            "Accept-Encoding": "identity",
            "Range": f"bytes={start}-{end}",
        }
        if _is_strong_etag(saved_etag):
            headers["If-Range"] = saved_etag  # type: ignore[assignment]
        candidates = self.client.build_binary_download_urls(item.effective_id, item.resource_key)
        for url, params in candidates:
            _check_control(self.stop_event, self.pause_event)
            resp = None
            try:
                resp = self.client.session.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=self.client.timeout_s,
                    stream=True,
                    allow_redirects=True,
                )
                ctype = (resp.headers.get("Content-Type") or "").lower()
                has_attach = "attachment" in (resp.headers.get("Content-Disposition") or "").lower()
                if (resp.headers.get("Content-Encoding") or "").strip().lower() not in ("", "identity"):
                    continue
                if resp.status_code == 200 and "text/html" in ctype and not has_attach:
                    raw_html = resp.raw.read(_MAX_HTML_INSPECT_BYTES, decode_content=True) if resp.raw else b""
                    html = raw_html.decode(resp.encoding or "utf-8", errors="replace")
                    resp.close()
                    resp = None
                    if classify_html_page(html, url) == "confirm":
                        req = extract_confirm_request(html, url)
                        if req:
                            c_url, c_params = req
                            resp = self.client.session.get(
                                c_url,
                                params=c_params or None,
                                headers=headers,
                                timeout=self.client.timeout_s,
                                stream=True,
                                allow_redirects=True,
                            )
                if resp is None or resp.status_code != 206:
                    continue
                r_etag = resp.headers.get("ETag")
                if saved_etag and r_etag and saved_etag.strip() != r_etag.strip():
                    return None
                r_start, r_end, r_total = parse_content_range(resp.headers.get("Content-Range"))
                if r_start != start or r_end != end:
                    continue
                if r_total is not None and item.expected_size is not None and r_total != item.expected_size:
                    return None
                data = bytearray()
                for chunk in resp.iter_content(chunk_size=min(256 * 1024, expected_len)):
                    _check_control(self.stop_event, self.pause_event)
                    if chunk:
                        data.extend(chunk)
                        if len(data) > expected_len:
                            return None
                if len(data) == expected_len:
                    return bytes(data)
            except (DownloadCancelledError, DownloadPausedError):
                raise
            except Exception:
                continue
            finally:
                if resp is not None:
                    resp.close()
        return None

    def _verify_and_repair_partial(
        self,
        item: DownloadItem,
        part_path: str,
        resume_offset: int,
    ) -> tuple[int, BlockHashTracker, bool]:
        """Verify recorded 4 MiB block hashes on `.gdrive_part`, repairing corruption in-place when possible.

        Returns `(effective_resume_offset, tracker, was_repaired)`.
        """
        default_bs = choose_block_size(item.expected_size)
        tracker = BlockHashTracker.from_json(item.part_blocks_json, default_block_size=default_bs)
        if not tracker.completed_hashes or resume_offset <= 0:
            return resume_offset, tracker, False

        try:
            bad_indices = verify_partial_blocks(part_path, tracker, stop_event=self.stop_event)
        except InterruptedError:
            _check_control(self.stop_event, self.pause_event)
            return resume_offset, tracker, False

        if not bad_indices:
            return resume_offset, tracker, False

        self._log(
            "WARN",
            f"Detected {len(bad_indices)} corrupted block(s) in partial download '{item.name}'.",
        )
        repaired_any = False
        bs = tracker.block_size
        unrepaired: list[int] = []

        if self.settings.auto_repair_corrupt:
            for idx in bad_indices:
                start = idx * bs
                end = start + bs - 1
                if end >= resume_offset:
                    unrepaired.append(idx)
                    continue
                patch = self._fetch_byte_range(item, start, end, item.etag)
                if patch is None:
                    unrepaired.append(idx)
                    continue
                with open(to_fs_path(part_path), "r+b", buffering=0) as fh:
                    fh.seek(start)
                    fh.write(patch)
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
                new_digest = compute_bytes_sha256(patch)
                old_digest = tracker.completed_hashes[idx]
                tracker.completed_hashes[idx] = new_digest
                repaired_any = True
                note = "matches original" if new_digest == old_digest else "refreshed from server"
                self._log(
                    "OK",
                    f"Auto-repaired block #{idx + 1} ({format_bytes(bs)}) in place for '{item.name}' ({note}).",
                )

        if unrepaired:
            first_bad = min(unrepaired)
            new_offset = max(0, first_bad * bs)
            if new_offset == 0:
                try:
                    os.remove(to_fs_path(part_path))
                except OSError:
                    pass
                tracker = BlockHashTracker(block_size=default_bs)
                item.part_blocks_json = None
                item.etag = None
                self.store.update_item(
                    item.item_uid,
                    bytes_downloaded=0,
                    clear_etag=True,
                    clear_part_blocks=True,
                    integrity_status="corrupt",
                )
                self._log("WARN", f"Restarting '{item.name}' cleanly from byte 0 after partial corruption.")
                return 0, tracker, True
            with open(to_fs_path(part_path), "r+b") as fh:
                fh.truncate(new_offset)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            tracker.truncate_to_blocks(first_bad)
            item.part_blocks_json = tracker.to_json()
            self.store.update_item(
                item.item_uid,
                bytes_downloaded=new_offset,
                part_blocks_json=item.part_blocks_json,
                integrity_status="repaired",
            )
            self._log(
                "OK",
                f"Trimmed '{item.name}' back to last verified block ({format_bytes(new_offset)}) — continuing safely.",
            )
            return new_offset, tracker, True

        if repaired_any:
            item.part_blocks_json = tracker.to_json()
            self.store.update_item(
                item.item_uid,
                part_blocks_json=item.part_blocks_json,
                integrity_status="repaired",
            )
        return resume_offset, tracker, repaired_any

    def _prime_stream_hashers(
        self,
        item: DownloadItem,
        part_path: str,
        written: int,
        tracker: BlockHashTracker,
    ) -> tuple[Optional[object], Optional[object], BlockHashTracker]:
        """Build MD5, SHA-256, and fresh block-hash tracker state from already-saved `.gdrive_part` bytes."""
        need_md5 = bool(item.md5_checksum)
        need_sha = True
        md5_h = hashlib.md5() if need_md5 else None
        sha_h = hashlib.sha256()
        fresh_tracker = BlockHashTracker(block_size=tracker.block_size)
        if written <= 0 or not os.path.isfile(to_fs_path(part_path)):
            return md5_h, sha_h, fresh_tracker

        remaining = written
        buf = bytearray(self._io_buffer)
        mv = memoryview(buf)
        with open(to_fs_path(part_path), "rb", buffering=0) as prev_fh:
            while remaining > 0:
                _check_control(self.stop_event, self.pause_event)
                n = prev_fh.readinto(mv if remaining >= len(mv) else mv[:remaining])
                if not n:
                    break
                view = mv[:n]
                if md5_h is not None:
                    md5_h.update(view)
                if sha_h is not None:
                    sha_h.update(view)
                if need_sha:
                    fresh_tracker.update(view)
                remaining -= n
        return md5_h, sha_h, fresh_tracker

    def _download_attempt(self, item: DownloadItem) -> bool:
        """Execute a single download attempt. Returns True when verified complete."""
        _check_control(self.stop_event, self.pause_event)

        policy = ConflictPolicy(self.settings.conflict_policy)
        is_export = item.kind in (
            ItemKind.GOOGLE_DOC,
            ItemKind.GOOGLE_SHEET,
            ItemKind.GOOGLE_SLIDE,
            ItemKind.GOOGLE_DRAWING,
        )

        # Ensure workspace export extension before checking existing file on disk.
        export_fmt = self.settings.export_format_for(item.kind)
        if is_export and export_fmt and item.local_rel_path:
            parent_rel = "/".join(item.local_rel_path.split("/")[:-1]) if "/" in item.local_rel_path else ""
            base_name = item.local_rel_path.split("/")[-1]
            new_base = ensure_extension(base_name, export_fmt)
            if new_base != base_name:
                item.local_rel_path = join_rel_path(parent_rel, new_base)
                self.store.update_item(item.item_uid, local_rel_path=item.local_rel_path)

        final_path = safe_resolve_dest_path(self.store.dest_dir, item.local_rel_path)
        part_path = get_part_path(final_path)
        ensure_parent_dir(final_path)

        # Fast-path checks for existing finalized file (never trust a file flagged 'corrupt'!).
        if os.path.isfile(final_path) and policy != ConflictPolicy.OVERWRITE and item.integrity_status != "corrupt":
            local_size = os.path.getsize(final_path)
            if item.expected_size is not None and local_size == item.expected_size:
                need_md5 = bool(item.md5_checksum)
                got_md5, got_sha = compute_file_hashes(
                    final_path,
                    need_md5=need_md5,
                    need_sha256=True,
                    stop_event=self.stop_event,
                )
                md5_ok = (not need_md5) or (got_md5 and got_md5.lower() == item.md5_checksum.lower())  # type: ignore[union-attr]
                sha_ok = (not item.local_sha256) or (got_sha and got_sha.lower() == item.local_sha256.lower())  # type: ignore[union-attr]
                if (need_md5 or item.local_sha256) and md5_ok and sha_ok:
                    self.store.update_item(
                        item.item_uid,
                        status=ItemStatus.DONE,
                        bytes_downloaded=local_size,
                        local_sha256=got_sha or item.local_sha256,
                        last_verified_at=time.time(),
                        integrity_status="ok",
                        last_error="",
                    )
                    return True
                self._log(
                    "WARN" if (need_md5 or item.local_sha256) else "INFO",
                    f"Existing file '{item.name}' has no trusted matching content; validating by fresh download.",
                )
                self.store.update_item(
                    item.item_uid,
                    integrity_status="corrupt" if (need_md5 or item.local_sha256) else None,
                    clear_local_sha256=True,
                    clear_part_blocks=True,
                )

        # Avoid wasting Drive quota on duplicate file IDs (shortcuts/duplicate roots).
        if policy != ConflictPolicy.OVERWRITE and not os.path.isfile(final_path):
            if self._try_copy_existing_duplicate(item, final_path):
                return True

        # Inspect existing .gdrive_part file and auto-verify/repair corrupted blocks before resuming.
        resume_offset = 0
        was_repaired = False
        block_tracker = BlockHashTracker(block_size=choose_block_size(item.expected_size))
        if not is_export and os.path.isfile(part_path):
            resume_offset = os.path.getsize(part_path)
            if policy == ConflictPolicy.OVERWRITE and item.attempts == 0 and item.bytes_downloaded == 0:
                resume_offset = 0
            elif resume_offset > 0:
                resume_offset, block_tracker, was_repaired = self._verify_and_repair_partial(
                    item, part_path, resume_offset
                )

        # Pre-check disk space if expected size is known.
        if item.expected_size is not None:
            self._check_disk_space(max(0, item.expected_size - resume_offset))
        else:
            self._check_disk_space(0)

        self.store.update_item(
            item.item_uid,
            status=ItemStatus.DOWNLOADING,
            bytes_downloaded=resume_offset,
            last_error="",
        )

        resp = self._open_drive_stream(item, resume_offset=resume_offset, saved_etag=item.etag)
        try:
            # Handle 416 Range Not Satisfiable explicitly.
            if resp.status_code == 416:
                _, _, total = parse_content_range(resp.headers.get("Content-Range"))
                if total is not None and resume_offset == total and total > 0:
                    self._finalize_file(item, part_path, final_path, total, resp.headers.get("ETag"))
                    return True
                # Partial file is stale or larger than remote -> discard and restart cleanly.
                resp.close()
                if os.path.isfile(part_path):
                    os.remove(part_path)
                self.store.update_item(
                    item.item_uid,
                    bytes_downloaded=0,
                    clear_etag=True,
                )
                return self._retry_from_zero(item)

            _require_identity_encoding(resp, item.name)

            # Possibly refine filename for standalone files.
            _, final_path = self._maybe_update_filename_from_response(item, resp)
            part_path = get_part_path(final_path)

            content_encoding = (resp.headers.get("Content-Encoding") or "").strip().lower()
            raw_cl = resp.headers.get("Content-Length")
            content_length = int(raw_cl) if (raw_cl and raw_cl.isdigit() and content_encoding in ("", "identity")) else None
            etag = resp.headers.get("ETag")
            accept_ranges = "bytes" in (resp.headers.get("Accept-Ranges") or "").lower()

            total_size: Optional[int] = item.expected_size
            mode = "wb"
            written = 0

            if resp.status_code == 206 and not is_export and resume_offset > 0:
                start, _, range_total = parse_content_range(resp.headers.get("Content-Range"))
                etag_changed = bool(item.etag and etag and item.etag.strip() != etag.strip())
                try:
                    resumed_size = _complete_range_size(
                        resp.headers.get("Content-Range"),
                        content_length,
                        resume_offset,
                        item.expected_size,
                    )
                except TransientNetworkError:
                    resumed_size = None
                if not etag_changed and resumed_size is not None:
                    mode = "r+b"
                    written = resume_offset
                    total_size = resumed_size
                    self._log(
                        "INFO",
                        f"Resuming '{item.name}' from {format_bytes(resume_offset)}"
                        + (f" / {format_bytes(total_size)}" if total_size else ""),
                    )
                else:
                    # A changed validator, malformed range, or partial suffix must never be appended.
                    reason = "ETag changed remotely" if etag_changed else f"invalid range (start={start}, total={range_total})"
                    self._log(
                        "WARN",
                        f"Resume mismatch for '{item.name}' ({reason}); restarting cleanly.",
                    )
                    resp.close()
                    if os.path.isfile(part_path):
                        os.remove(part_path)
                    self.store.update_item(
                        item.item_uid,
                        bytes_downloaded=0,
                        expected_size=range_total,
                        clear_etag=True,
                        clear_part_blocks=True,
                    )
                    item.expected_size = range_total
                    item.etag = None
                    item.part_blocks_json = None
                    return self._retry_from_zero(item)
            elif resp.status_code == 206:
                # A range response to a fresh request is only safe if it proves the whole object was returned.
                total_size = _complete_range_size(
                    resp.headers.get("Content-Range"), content_length, 0, item.expected_size
                )
            else:
                # 200 OK: full stream from byte 0.
                if content_length is not None:
                    total_size = content_length
                elif is_export:
                    total_size = None
                if resume_offset > 0 and not is_export:
                    self._log("INFO", f"Server ignored resume range; restarting '{item.name}' from start.")
                    block_tracker = BlockHashTracker(block_size=choose_block_size(total_size))

            # Smart check: if expected_size was previously unknown and final file already exists on disk,
            # compare with remote total_size before overwriting/downloading!
            if (
                not is_export
                and os.path.isfile(final_path)
                and policy != ConflictPolicy.OVERWRITE
                and item.integrity_status != "corrupt"
                and total_size is not None
                and os.path.getsize(final_path) == total_size
            ):
                if item.md5_checksum:
                    if compute_file_md5(final_path).lower() == item.md5_checksum.lower():
                        self._log("OK", f"Already complete on disk (verified): {item.local_rel_path}")
                        self.store.update_item(
                            item.item_uid,
                            status=ItemStatus.DONE,
                            expected_size=total_size,
                            bytes_downloaded=total_size,
                            last_error="",
                        )
                        return True
                else:
                    # Size alone does not prove that an existing file contains source data.
                    self._log("INFO", f"Same-size file has no trusted checksum; validating by re-download: {item.local_rel_path}")

            if total_size is not None:
                self._check_disk_space(max(0, total_size - written))
                item.expected_size = total_size

            self.store.update_item(
                item.item_uid,
                expected_size=total_size,
                etag=etag,
                accept_ranges=accept_ranges or resp.status_code == 206,
                bytes_downloaded=written,
            )

            # Initialize single-pass MD5 + SHA-256 + block hash tracker (zero extra disk reads on stream).
            if written > 0:
                hasher, sha_hasher, block_tracker = self._prime_stream_hashers(
                    item, part_path, written, block_tracker
                )
            else:
                hasher = hashlib.md5() if item.md5_checksum else None
                sha_hasher = hashlib.sha256()
                block_tracker = BlockHashTracker(block_size=choose_block_size(total_size))

            chunk_bytes = self.settings.chunk_size_kb * 1024
            speed_limit_bps = self.settings.speed_limit_kbps * 1024 if self.settings.speed_limit_kbps > 0 else 0
            start_mono = time.monotonic()
            session_bytes = 0
            last_checkpoint_t = start_mono
            last_checkpoint_b = written
            last_progress_t = 0.0

            with open(part_path, mode, buffering=self._io_buffer) as fh:
                if mode == "r+b":
                    fh.seek(written)
                    fh.truncate(written)

                try:
                    for chunk in resp.iter_content(chunk_size=chunk_bytes):
                        _check_control(self.stop_event, self.pause_event)
                        if not chunk:
                            continue
                        fh.write(chunk)
                        if hasher is not None:
                            hasher.update(chunk)
                        if sha_hasher is not None:
                            sha_hasher.update(chunk)
                        block_tracker.update(chunk)
                        n = len(chunk)
                        written += n
                        session_bytes += n

                        now = time.monotonic()
                        elapsed = max(0.001, now - start_mono)
                        speed = session_bytes / elapsed

                        # Optional bandwidth throttle.
                        if speed_limit_bps > 0:
                            target_elapsed = session_bytes / speed_limit_bps
                            if target_elapsed > elapsed:
                                _interruptible_sleep(
                                    target_elapsed - elapsed,
                                    self.stop_event,
                                    self.pause_event,
                                )

                        # Periodic progress UI update (~10 Hz).
                        if self.progress_cb and (now - last_progress_t >= 0.1):
                            eta = (
                                (total_size - written) / speed
                                if (total_size is not None and speed > 0 and written <= total_size)
                                else None
                            )
                            item.bytes_downloaded = written
                            item.expected_size = total_size
                            self.progress_cb(item, written, total_size, speed, eta)
                            last_progress_t = now

                        # Periodic durable SQLite checkpoint (including completed block hashes).
                        if (
                            now - last_checkpoint_t >= _CHECKPOINT_INTERVAL_S
                            or written - last_checkpoint_b >= _CHECKPOINT_INTERVAL_BYTES
                        ):
                            fh.flush()
                            self.store.update_item(
                                item.item_uid,
                                bytes_downloaded=written,
                                expected_size=total_size,
                                part_blocks_json=block_tracker.to_json(),
                            )
                            last_checkpoint_t = now
                            last_checkpoint_b = written
                except (DownloadCancelledError, DownloadPausedError):
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
                    self.store.update_item(
                        item.item_uid,
                        status=ItemStatus.PAUSED,
                        bytes_downloaded=written,
                        expected_size=total_size,
                        part_blocks_json=block_tracker.to_json(),
                        last_error="Paused — progress saved",
                    )
                    raise
                except _NETWORK_ERRORS as exc:
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
                    self.store.update_item(
                        item.item_uid,
                        status=ItemStatus.PAUSED,
                        bytes_downloaded=written,
                        part_blocks_json=block_tracker.to_json(),
                        last_error=f"Connection dropped: {exc}",
                    )
                    raise TransientNetworkError(f"Connection interrupted during '{item.name}': {exc}") from exc
                except OSError as exc:
                    fh.flush()
                    self.store.update_item(
                        item.item_uid,
                        status=ItemStatus.PAUSED,
                        bytes_downloaded=written,
                        part_blocks_json=block_tracker.to_json(),
                        last_error=f"Disk write error: {exc}",
                    )
                    # Disk full errors should stop cleanly rather than retrying forever.
                    if exc.errno == 28 or "space" in str(exc).lower():
                        raise InsufficientDiskSpaceError(f"Disk full while writing '{item.name}': {exc}") from exc
                    raise

                # Ensure bytes reach OS buffer before verifying/renaming.
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass

            # Verify completeness before committing!
            if total_size is not None and written != total_size:
                self.store.update_item(
                    item.item_uid,
                    status=ItemStatus.PAUSED,
                    bytes_downloaded=written,
                    expected_size=total_size,
                    part_blocks_json=block_tracker.to_json(),
                    last_error=f"Incomplete stream ({written}/{total_size} bytes)",
                )
                raise TransientNetworkError(
                    f"Incomplete transfer for '{item.name}': received {written} of {total_size} bytes."
                )

            if total_size is None and content_length is None and written == 0 and os.path.isfile(final_path):
                # Do not clobber an existing non-empty file with an empty response of unknown length.
                raise TransientNetworkError(
                    f"Received 0 bytes with unknown Content-Length for '{item.name}'; preserving existing file."
                )

            # Verify MD5 when Drive provided one.
            if hasher is not None and item.md5_checksum:
                actual_md5 = hasher.hexdigest().lower()
                if actual_md5 != item.md5_checksum.lower():
                    try:
                        os.remove(part_path)
                    except OSError:
                        pass
                    self.store.update_item(
                        item.item_uid,
                        status=ItemStatus.PENDING,
                        bytes_downloaded=0,
                        clear_etag=True,
                        clear_part_blocks=True,
                        integrity_status="corrupt",
                        last_error=f"MD5 mismatch (expected {item.md5_checksum}, got {actual_md5})",
                    )
                    raise TransientNetworkError(
                        f"MD5 checksum mismatch for '{item.name}' — discarding partial file to auto-repair."
                    )

            actual_sha256 = sha_hasher.hexdigest() if sha_hasher is not None else None
            integrity_tag = ("repaired" if (was_repaired or item.integrity_status == "corrupt") else "ok") if (actual_sha256 or (hasher is not None)) else ""
            self._finalize_file(
                item,
                part_path,
                final_path,
                written,
                etag,
                local_sha256=actual_sha256,
                integrity_status=integrity_tag,
            )
            if self.progress_cb:
                elapsed = max(0.001, time.monotonic() - start_mono)
                self.progress_cb(item, written, total_size or written, session_bytes / elapsed, 0.0)
            return True
        finally:
            resp.close()

    def _retry_from_zero(self, item: DownloadItem) -> bool:
        """Internal single clean restart when server rejected Range or file changed remotely."""
        resp = self._open_drive_stream(item, resume_offset=0, saved_etag=None)
        try:
            if resp.status_code == 416:
                raise TransientNetworkError(f"Server returned HTTP 416 even from byte 0 for '{item.name}'.")
            _require_identity_encoding(resp, item.name)
            _, final_path = self._maybe_update_filename_from_response(item, resp)
            part_path = get_part_path(final_path)
            content_encoding = (resp.headers.get("Content-Encoding") or "").strip().lower()
            raw_cl = resp.headers.get("Content-Length")
            content_length = int(raw_cl) if (raw_cl and raw_cl.isdigit() and content_encoding in ("", "identity")) else None
            if resp.status_code == 206:
                total_size = _complete_range_size(
                    resp.headers.get("Content-Range"), content_length, 0, item.expected_size
                )
            else:
                total_size = content_length
            etag = resp.headers.get("ETag")
            if total_size is not None:
                item.expected_size = total_size
                self.store.update_item(item.item_uid, expected_size=total_size)
                self._check_disk_space(total_size)

            written = 0
            start_mono = time.monotonic()
            last_progress_t = 0.0
            last_checkpoint_t = start_mono
            last_checkpoint_b = 0
            hasher = hashlib.md5() if item.md5_checksum else None
            sha_hasher = hashlib.sha256()
            block_tracker = BlockHashTracker(block_size=choose_block_size(total_size))
            chunk_bytes = self.settings.chunk_size_kb * 1024
            speed_limit_bps = self.settings.speed_limit_kbps * 1024 if self.settings.speed_limit_kbps > 0 else 0
            with open(part_path, "wb", buffering=self._io_buffer) as fh:
                try:
                    for chunk in resp.iter_content(chunk_size=chunk_bytes):
                        _check_control(self.stop_event, self.pause_event)
                        if not chunk:
                            continue
                        fh.write(chunk)
                        if hasher is not None:
                            hasher.update(chunk)
                        if sha_hasher is not None:
                            sha_hasher.update(chunk)
                        block_tracker.update(chunk)
                        written += len(chunk)
                        now = time.monotonic()
                        elapsed = max(0.001, now - start_mono)
                        speed = written / elapsed
                        if speed_limit_bps > 0:
                            target_elapsed = written / speed_limit_bps
                            if target_elapsed > elapsed:
                                _interruptible_sleep(
                                    target_elapsed - elapsed,
                                    self.stop_event,
                                    self.pause_event,
                                )
                        if self.progress_cb and now - last_progress_t >= 0.1:
                            eta = (total_size - written) / speed if (total_size and speed > 0) else None
                            self.progress_cb(item, written, total_size, speed, eta)
                            last_progress_t = now
                        if (
                            now - last_checkpoint_t >= _CHECKPOINT_INTERVAL_S
                            or written - last_checkpoint_b >= _CHECKPOINT_INTERVAL_BYTES
                        ):
                            fh.flush()
                            self.store.update_item(
                                item.item_uid,
                                bytes_downloaded=written,
                                expected_size=total_size,
                                part_blocks_json=block_tracker.to_json(),
                            )
                            last_checkpoint_t = now
                            last_checkpoint_b = written
                except (DownloadCancelledError, DownloadPausedError):
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
                    self.store.update_item(
                        item.item_uid,
                        status=ItemStatus.PAUSED,
                        bytes_downloaded=written,
                        expected_size=total_size,
                        part_blocks_json=block_tracker.to_json(),
                        last_error="Paused — progress saved",
                    )
                    raise
                except _NETWORK_ERRORS as exc:
                    fh.flush()
                    self.store.update_item(
                        item.item_uid,
                        status=ItemStatus.PAUSED,
                        bytes_downloaded=written,
                        part_blocks_json=block_tracker.to_json(),
                        last_error=f"Connection dropped: {exc}",
                    )
                    raise TransientNetworkError(f"Connection interrupted during '{item.name}': {exc}") from exc
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            if total_size is not None and written != total_size:
                raise TransientNetworkError(
                    f"Incomplete transfer for '{item.name}': received {written} of {total_size} bytes."
                )
            if hasher is not None and item.md5_checksum:
                if hasher.hexdigest().lower() != item.md5_checksum.lower():
                    try:
                        os.remove(part_path)
                    except OSError:
                        pass
                    self.store.update_item(
                        item.item_uid,
                        bytes_downloaded=0,
                        clear_etag=True,
                        clear_part_blocks=True,
                        integrity_status="corrupt",
                    )
                    raise TransientNetworkError(f"MD5 mismatch for '{item.name}'.")
            actual_sha256 = sha_hasher.hexdigest() if sha_hasher is not None else None
            self._finalize_file(
                item,
                part_path,
                final_path,
                written,
                etag,
                local_sha256=actual_sha256,
                integrity_status="repaired" if (actual_sha256 or hasher is not None) else "",
            )
            return True
        finally:
            resp.close()

    def _finalize_file(
        self,
        item: DownloadItem,
        part_path: str,
        final_path: str,
        final_size: int,
        etag: Optional[str],
        *,
        local_sha256: Optional[str] = None,
        integrity_status: str = "",
    ) -> None:
        if os.path.isfile(part_path):
            _replace_with_retry(part_path, final_path)
        if self.settings.preserve_modified_time and item.modified_time:
            ts = parse_iso_timestamp(item.modified_time)
            if ts is not None:
                try:
                    os.utime(to_fs_path(final_path), (ts, ts))
                except OSError:
                    pass
        item.status = ItemStatus.DONE
        item.bytes_downloaded = final_size
        item.expected_size = item.expected_size if item.expected_size is not None else final_size
        item.local_sha256 = local_sha256
        item.integrity_status = integrity_status
        now_ts = time.time()
        self.store.update_item(
            item.item_uid,
            status=ItemStatus.DONE,
            bytes_downloaded=final_size,
            expected_size=item.expected_size,
            etag=etag,
            local_sha256=local_sha256,
            clear_part_blocks=True,
            last_verified_at=now_ts if integrity_status else None,
            integrity_status=integrity_status or None,
            last_error="",
        )
        suffix = f" [SHA-256 verified]" if local_sha256 else ""
        if integrity_status == "repaired":
            suffix = " [Auto-repaired & verified]"
        self._log("OK", f"Completed: {item.local_rel_path} ({format_bytes(final_size)}){suffix}")

    def download_item(self, item: DownloadItem) -> ItemStatus:
        """Download `item` with retry backoff and clear status updates."""
        if item.kind == ItemKind.UNSUPPORTED:
            self._write_unsupported_shortcut(item)
            return ItemStatus.UNSUPPORTED

        if item.status == ItemStatus.SKIPPED:
            return ItemStatus.SKIPPED

        max_attempts = self.settings.max_retries + 1
        attempts = item.attempts
        for local_try in range(max_attempts):
            _check_control(self.stop_event, self.pause_event)
            attempts += 1
            item.attempts = attempts
            self.store.update_item(item.item_uid, attempts=attempts)
            try:
                self._download_attempt(item)
                return ItemStatus.DONE
            except (DownloadCancelledError, DownloadPausedError):
                raise
            except (CaptchaRequiredError, InsufficientDiskSpaceError):
                self.store.update_item(
                    item.item_uid,
                    status=ItemStatus.PAUSED,
                    last_error="Paused due to environment limit",
                )
                raise
            except QuotaExceededError as exc:
                self.store.update_item(
                    item.item_uid,
                    status=ItemStatus.QUOTA_EXCEEDED,
                    last_error=str(exc),
                )
                self._log("WARN", str(exc))
                return ItemStatus.QUOTA_EXCEEDED
            except AccessDeniedError as exc:
                self.store.update_item(
                    item.item_uid,
                    status=ItemStatus.ACCESS_DENIED,
                    last_error=str(exc),
                )
                self._log("ERROR", str(exc))
                return ItemStatus.ACCESS_DENIED
            except NotFoundError as exc:
                self.store.update_item(
                    item.item_uid,
                    status=ItemStatus.NOT_FOUND,
                    last_error=str(exc),
                )
                self._log("ERROR", str(exc))
                return ItemStatus.NOT_FOUND
            except RateLimitError as exc:
                if local_try + 1 >= max_attempts:
                    self.store.update_item(
                        item.item_uid,
                        status=ItemStatus.FAILED,
                        last_error=str(exc),
                    )
                    self._log("ERROR", f"Gave up after {max_attempts} attempts: {item.name} ({exc})")
                    return ItemStatus.FAILED
                wait_s = exc.retry_after if exc.retry_after is not None else min(60.0, (2 ** (local_try + 1)) * 2.0)
                wait_s += random.uniform(0.2, 1.2)
                self._log("WARN", f"Rate limited on '{item.name}' — retrying in {wait_s:.1f}s ({local_try + 1}/{max_attempts})")
                self.store.update_item(item.item_uid, status=ItemStatus.PAUSED, last_error=str(exc))
                _interruptible_sleep(wait_s, self.stop_event, self.pause_event)
            except TransientNetworkError as exc:
                if local_try + 1 >= max_attempts:
                    self.store.update_item(
                        item.item_uid,
                        status=ItemStatus.FAILED,
                        last_error=str(exc),
                    )
                    self._log("ERROR", f"Failed after {max_attempts} attempts: {item.name} ({exc})")
                    return ItemStatus.FAILED
                wait_s = min(60.0, (2 ** local_try) * 2.0) + random.uniform(0.1, 0.9)
                self._log("WARN", f"Temporary error on '{item.name}': {exc} — retry in {wait_s:.1f}s ({local_try + 1}/{max_attempts})")
                self.store.update_item(item.item_uid, status=ItemStatus.PAUSED, last_error=str(exc))
                _interruptible_sleep(wait_s, self.stop_event, self.pause_event)
            except Exception as exc:
                self.store.update_item(
                    item.item_uid,
                    status=ItemStatus.FAILED,
                    last_error=f"{type(exc).__name__}: {exc}",
                )
                self._log("ERROR", f"Unexpected error on '{item.name}': {exc}")
                return ItemStatus.FAILED

        return ItemStatus.FAILED
