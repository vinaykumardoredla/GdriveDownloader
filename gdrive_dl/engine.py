"""Background engine orchestrating multi-URL scanning, reconciliation, downloads, and reports."""

from __future__ import annotations

from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import ctypes
import json
import os
import queue
import sys
import threading
import time
from typing import Callable, Optional

from .downloader import FileDownloader
from .drive_client import DriveClient
from .integrity import (
    check_storage_health,
    compute_file_hashes,
    detect_hardware_profile,
)
from .models import (
    AccessDeniedError,
    AppSettings,
    CaptchaRequiredError,
    ConflictPolicy,
    DownloadCancelledError,
    DownloadItem,
    DownloadPausedError,
    EngineEvent,
    FolderRecord,
    InsufficientDiskSpaceError,
    ItemKind,
    ItemStatus,
    NotFoundError,
    PART_SUFFIX,
    ParsedUrl,
    QuotaExceededError,
    RateLimitError,
    RootRecord,
    TransientNetworkError,
)
from .path_utils import (
    ensure_extension,
    format_bytes,
    get_part_path,
    join_rel_path,
    resolve_unique_child_name,
    safe_resolve_dest_path,
    sanitize_name,
    to_fs_path,
)
from .state_store import StateStore, get_state_dir, has_state_db, remove_state_db

LOCK_FILENAME = "download.lock"
LEGACY_LOCK_FILENAME = ".gdrive_dl.lock"


def _is_pid_alive(pid: int) -> bool:
    """Check whether a process with `pid` is currently running."""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_lock_pid(lock_path: str) -> int:
    try:
        with open(to_fs_path(lock_path), "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
        return int(raw) if raw.isdigit() else 0
    except (OSError, ValueError):
        return 0


def _acquire_dest_lock(dest_dir: str) -> Optional[str]:
    """Acquire an exclusive per-destination PID lock outside the download folder."""
    # Respect a lock left by an older app version before switching to the new
    # application-data location. Remove stale legacy locks so they do not linger.
    legacy_lock = os.path.join(os.path.abspath(dest_dir), LEGACY_LOCK_FILENAME)
    if os.path.isfile(to_fs_path(legacy_lock)):
        if _is_pid_alive(_read_lock_pid(legacy_lock)):
            return None
        try:
            os.remove(to_fs_path(legacy_lock))
        except OSError:
            pass

    try:
        state_dir = get_state_dir(dest_dir)
        os.makedirs(to_fs_path(state_dir), exist_ok=True)
    except OSError:
        return None
    lock_path = to_fs_path(os.path.join(state_dir, LOCK_FILENAME))

    # O_EXCL makes simultaneous launches safe: only one process can create the lock.
    for _attempt in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()))
            return lock_path
        except FileExistsError:
            if _is_pid_alive(_read_lock_pid(lock_path)):
                return None
            try:
                os.remove(lock_path)
            except OSError:
                return None
        except OSError:
            return None
    return None


def _release_dest_lock(lock_path: Optional[str]) -> None:
    if not lock_path:
        return
    released = False
    try:
        if os.path.isfile(lock_path):
            with open(lock_path, "r", encoding="utf-8") as fh:
                raw = fh.read().strip()
            if raw == str(os.getpid()):
                os.remove(lock_path)
                released = True
    except OSError:
        pass
    if released:
        # After Clear Session, the lock may be the last file in this destination's
        # private state directory. Remove the empty per-destination directory too.
        try:
            os.rmdir(os.path.dirname(lock_path))
        except OSError:
            pass


def clear_session(dest_dir: str, *, remove_part_files: bool = True) -> dict[str, int]:
    """Clear the saved queue manifest and optional incomplete .gdrive_part temp files.

    Never deletes any already-downloaded final files!
    """
    removed_parts = 0
    if remove_part_files and os.path.isdir(to_fs_path(dest_dir)):
        if has_state_db(dest_dir):
            store = StateStore(dest_dir)
            try:
                for item in store.get_items():
                    if not item.local_rel_path:
                        continue
                    try:
                        final_path = safe_resolve_dest_path(dest_dir, item.local_rel_path)
                    except ValueError:
                        continue
                    part_path = get_part_path(final_path)
                    if os.path.isfile(part_path):
                        try:
                            os.remove(part_path)
                            removed_parts += 1
                        except OSError:
                            pass
            finally:
                store.close()
        # Also remove any stray .gdrive_part files directly tracked nowhere in the folder.
        for dirpath, _dirnames, filenames in os.walk(to_fs_path(dest_dir)):
            for fname in filenames:
                if fname.endswith(PART_SUFFIX):
                    try:
                        os.remove(os.path.join(dirpath, fname))
                        removed_parts += 1
                    except OSError:
                        pass

    remove_state_db(dest_dir)
    return {"removed_parts": removed_parts}


def _interruptible_wait(seconds: float, stop_event: threading.Event, pause_event: threading.Event) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if stop_event.is_set():
            raise DownloadCancelledError()
        if pause_event.is_set():
            raise DownloadPausedError()
        rem = deadline - time.monotonic()
        if rem <= 0:
            return
        stop_event.wait(min(0.15, rem))


class DownloadEngine:
    """Runs scanning and sequential failsafe downloading on a dedicated worker thread."""

    def __init__(
        self,
        event_queue: "queue.Queue[EngineEvent]",
        client_factory: Optional[Callable[[AppSettings], DriveClient]] = None,
    ):
        self.event_queue = event_queue
        self._client_factory = client_factory or (
            lambda s: DriveClient(timeout_s=s.request_timeout_s)
        )
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self._cancel_and_clear = False
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._active_store: Optional[StateStore] = None
        self._active_dest: Optional[str] = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def _emit(self, event_type: str, **payload: object) -> None:
        self.event_queue.put(EngineEvent(type=event_type, payload=dict(payload)))

    def _log(self, level: str, message: str) -> None:
        self._emit("log", level=level, message=message, ts=time.time())

    def request_pause(self) -> None:
        """Pause cleanly, preserving exact progress and .gdrive_part files for Resume."""
        self.pause_event.set()
        self._log("INFO", "Pausing safely — keeping progress so you can resume anytime...")

    def request_stop(self) -> None:
        """Graceful stop preserving progress (used when closing the app window)."""
        self.stop_event.set()
        self._log("INFO", "Saving progress safely before closing...")

    def request_cancel(self) -> None:
        """Cancel the active download session, remove incomplete temp files, and clear the queue.

        Already completed files are kept completely untouched.
        """
        self._cancel_and_clear = True
        self.stop_event.set()
        self._log("INFO", "Cancelling session — removing unfinished temp files (keeping saved files)...")

    def wait(self, timeout: Optional[float] = None) -> None:
        with self._lock:
            t = self._thread
        if t is not None:
            t.join(timeout=timeout)

    def start(
        self,
        *,
        mode: str,  # "scan_only" | "scan_and_download" | "resume" | "retry_failed"
        dest_dir: str,
        settings: AppSettings,
        urls: Optional[list[ParsedUrl]] = None,
    ) -> bool:
        """Launch a worker run. Returns False if a task is already running."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self.stop_event.clear()
            self.pause_event.clear()
            self._cancel_and_clear = False
            self._active_dest = os.path.abspath(dest_dir)
            self._thread = threading.Thread(
                target=self._run_worker,
                kwargs={
                    "mode": mode,
                    "dest_dir": self._active_dest,
                    "settings": settings,
                    "urls": list(urls or []),
                },
                daemon=True,
                name="GdriveDLWorker",
            )
            self._thread.start()
            return True

    def _run_worker(
        self,
        *,
        mode: str,
        dest_dir: str,
        settings: AppSettings,
        urls: list[ParsedUrl],
    ) -> None:
        store: Optional[StateStore] = None
        lock_path: Optional[str] = None
        outcome = "completed"
        outcome_message = ""
        access_issues: list[dict[str, str]] = []
        verify_summary: Optional[dict[str, int]] = None
        root_ids_filter: Optional[list[str]] = None
        try:
            os.makedirs(to_fs_path(dest_dir), exist_ok=True)
            lock_path = _acquire_dest_lock(dest_dir)
            if lock_path is None:
                outcome = "locked"
                outcome_message = (
                    "Another instance of Google Drive Bulk Downloader is already downloading "
                    "to this folder. Close or pause the other window first."
                )
                self._log("WARN", outcome_message)
                return
            store = StateStore(dest_dir)
            with self._lock:
                self._active_store = store

            recovered = store.recover_interrupted_downloads()
            if recovered:
                self._log("INFO", f"Recovered {recovered} interrupted download(s) from previous session.")

            client = self._client_factory(settings)
            self._emit("state", phase="starting", dest_dir=dest_dir)

            access_issues: list[dict[str, str]] = []

            if mode in ("scan_only", "scan_and_download"):
                if not urls:
                    self._log("WARN", "No valid Google Drive URLs provided.")
                    outcome = "idle"
                    outcome_message = "No URLs to scan."
                    return
                root_ids_filter = [u.item_id for u in urls]
                self._emit("state", phase="scanning", root_total=len(urls))
                access_issues = self._scan_urls(
                    store,
                    client,
                    urls,
                    settings,
                    create_local_dirs=(mode != "scan_only"),
                )
                self._emit_snapshot(store, root_ids=root_ids_filter)
            elif mode == "download_preview":
                # Reuse the exact manifest produced by Preview First instead of listing Drive again.
                root_ids_filter = [u.item_id for u in urls]
                if not root_ids_filter:
                    raise ValueError("The preview no longer has a matching Drive link list.")
                self._log("INFO", f"Using the saved preview for {len(root_ids_filter)} link(s).")
                # Preview itself is metadata-only; materialize real (including empty) Drive folders
                # only now that the user has chosen Download.
                for folder in store.get_folders(root_ids=root_ids_filter):
                    if folder.local_rel_path:
                        os.makedirs(
                            safe_resolve_dest_path(dest_dir, folder.local_rel_path),
                            exist_ok=True,
                        )
                self._emit_snapshot(store, root_ids=root_ids_filter)

            if mode == "retry_failed":
                reset_n = store.reset_statuses_for_retry()
                self._log("INFO", f"Queued {reset_n} previously failed/quota/paused item(s) for retry.")
                self._emit_snapshot(store)
            elif mode == "resume":
                retry_n = store.reset_statuses_for_retry(statuses=[ItemStatus.FAILED])
                if retry_n:
                    self._log("INFO", f"Auto-retrying {retry_n} previously failed file(s).")

            had_interruption = recovered > 0
            if (
                not had_interruption
                and mode in ("resume", "scan_and_download", "download_preview")
                and settings.verify_integrity
                and settings.auto_repair_corrupt
            ):
                prior_items = store.get_items(root_ids=root_ids_filter)
                had_interruption = any(it.integrity_status == "corrupt" for it in prior_items)

            # Reconcile manifest against actual local files before deciding what to download.
            self._emit("state", phase="reconciling")
            policy = ConflictPolicy(settings.conflict_policy)
            reconcile_stats = store.reconcile_with_filesystem(
                conflict_policy=policy,
                root_ids=root_ids_filter,
            )
            self._log(
                "INFO",
                f"Disk check: {reconcile_stats['verified_done']} verified complete, "
                f"{reconcile_stats['resumable_part']} partial resumable, "
                f"{reconcile_stats['requeued_missing']} missing, "
                f"{reconcile_stats['requeued_mismatch']} size-mismatch.",
            )
            self._emit_snapshot(store, root_ids=root_ids_filter)

            if mode == "scan_only":
                # Scanning also verifies contents of completed files. Damaged or
                # unverifiable files are marked for repair; this action does not fetch.
                self._emit("state", phase="verifying")
                scan_verify = self._verify_downloaded_files(
                    store, settings, root_ids=root_ids_filter
                )
                summary = store.get_summary(root_ids=root_ids_filter)
                need_repair = scan_verify["corrupt"] + scan_verify["missing"]
                outcome = "scan_complete"
                outcome_message = (
                    f"Scan complete: {summary['total']} item(s) indexed; "
                    f"{scan_verify['healthy']} verified, {need_repair} need repair."
                )
                self._log("OK", outcome_message)
                self._emit_snapshot(store, root_ids=root_ids_filter)
                return

            # Pre-download storage health check (writable + byte-exact write/read probe + FAT32 4 GB limit).
            if settings.storage_health_check:
                all_items = store.get_items(root_ids=None if mode in ("resume", "retry_failed", "verify_and_repair") else root_ids_filter)
                sizes = [it.expected_size for it in all_items if it.expected_size is not None]
                max_sz = max(sizes) if sizes else None
                health = check_storage_health(
                    dest_dir,
                    min_free_disk_mb=settings.min_free_disk_mb,
                    expected_max_file_size=max_sz,
                    do_write_probe=True,
                )
                for w_msg in health.warnings:
                    self._log("WARN", f"Storage warning: {w_msg}")
                if not health.ok:
                    outcome = "disk_full" if "disk space" in health.error.lower() else "storage_error"
                    outcome_message = health.error
                    self._log("ERROR", outcome_message)
                    return
                self._log(
                    "INFO",
                    f"Storage check OK ({health.fs_type}, {format_bytes(health.free_bytes)} free"
                    + (", byte-exact probe passed" if health.roundtrip_verified else "")
                    + ").",
                )

            if mode == "verify_and_repair":
                self._emit("state", phase="verifying")
                verify_summary = self._verify_downloaded_files(store, settings)
                # Include missing / size-mismatched files already flagged during filesystem reconcile.
                verify_summary["missing"] += reconcile_stats.get("requeued_missing", 0)
                verify_summary["corrupt"] += reconcile_stats.get("requeued_mismatch", 0)
                self._emit_snapshot(store)
                broken = verify_summary["corrupt"] + verify_summary["missing"]
                if broken == 0:
                    outcome = "verify_complete"
                    outcome_message = (
                        f"All {verify_summary['healthy']} file(s) passed integrity verification"
                        + (f" ({verify_summary['baselined']} SHA-256 baselines recorded)." if verify_summary["baselined"] else ".")
                    )
                    self._log("OK", outcome_message)
                    return
                if not settings.auto_repair_corrupt:
                    outcome = "verify_complete"
                    outcome_message = (
                        f"Found {broken} damaged/missing file(s) ({verify_summary['corrupt']} corrupt, "
                        f"{verify_summary['missing']} missing). Enable auto-repair or click Download Files to re-download."
                    )
                    self._log("WARN", outcome_message)
                    return
                self._log(
                    "INFO",
                    f"Auto-repairing {broken} damaged/missing file(s) ({verify_summary['corrupt']} corrupt, "
                    f"{verify_summary['missing']} missing)...",
                )
            elif (
                mode in ("resume", "retry_failed", "scan_and_download", "download_preview")
            ):
                scope_ids = None if mode == "resume" else root_ids_filter
                if store.get_items(statuses=[ItemStatus.DONE], root_ids=scope_ids):
                    self._emit("state", phase="verifying")
                    auto_vs = self._verify_downloaded_files(store, settings, root_ids=scope_ids)
                    self._emit_snapshot(store, root_ids=scope_ids)
                    auto_broken = auto_vs["corrupt"] + auto_vs["missing"]
                    if auto_broken > 0:
                        self._log(
                            "WARN",
                            f"Auto-check found {auto_broken} damaged/missing file(s) — repairing automatically.",
                        )

            # Download loop: strictly sequential, careful, one by one.
            self._emit("state", phase="downloading")
            outcome, outcome_message = self._download_pending(
                store,
                client,
                settings,
                root_ids=None if mode in ("resume", "retry_failed", "verify_and_repair") else root_ids_filter,
            )
            if verify_summary is not None and outcome == "completed":
                repaired_n = verify_summary["corrupt"] + verify_summary["missing"]
                outcome_message = (
                    f"Integrity repair finished: {verify_summary['healthy']} healthy, "
                    f"{repaired_n} re-queued for repair. {outcome_message}"
                )
        except DownloadPausedError:
            outcome = "paused"
            outcome_message = "Paused safely. Click Download Files to continue from where you stopped."
            self._log("WARN", outcome_message)
        except DownloadCancelledError:
            outcome = "stopped"
            outcome_message = "Stopped safely. Progress is saved on disk and can be resumed anytime."
            self._log("WARN", outcome_message)
        except CaptchaRequiredError as exc:
            outcome = "captcha"
            outcome_message = (
                f"{exc} Download paused — please wait or verify in your browser, "
                "then resume later. The app does not bypass verification prompts."
            )
            self._log("ERROR", outcome_message)
        except InsufficientDiskSpaceError as exc:
            outcome = "disk_full"
            outcome_message = str(exc)
            self._log("ERROR", outcome_message)
        except Exception as exc:
            outcome = "error"
            outcome_message = f"{type(exc).__name__}: {exc}"
            self._log("ERROR", f"Engine error: {outcome_message}")
        finally:
            cancelled_and_clear = self._cancel_and_clear
            if store is not None:
                if not cancelled_and_clear:
                    try:
                        snapshot_roots = root_ids_filter if mode in ("scan_only", "scan_and_download", "download_preview") else None
                        self._emit_snapshot(store, root_ids=snapshot_roots)
                    except Exception:
                        pass
                with self._lock:
                    self._active_store = None
                try:
                    store.close()
                except Exception:
                    pass
            if cancelled_and_clear:
                try:
                    stats = clear_session(dest_dir, remove_part_files=True)
                    outcome = "cancelled"
                    outcome_message = (
                        f"Cancelled & cleared queue ({stats['removed_parts']} temp file(s) removed). "
                        "Already saved files were kept."
                    )
                    self._log("WARN", outcome_message)
                except Exception as exc:
                    outcome = "cancelled"
                    outcome_message = f"Cancelled, could not clear all temp files: {exc}"
                    self._log("WARN", outcome_message)
                self._emit("snapshot", items=[], summary={})
            _release_dest_lock(lock_path)
            self._emit(
                "finished",
                outcome=outcome,
                message=outcome_message,
                access_issues=access_issues,
                verify_summary=verify_summary,
            )

    def _emit_snapshot(self, store: StateStore, *, root_ids: Optional[list[str]] = None) -> None:
        items = store.get_items(root_ids=root_ids)
        summary = store.get_summary(root_ids=root_ids)
        self._emit("snapshot", items=items, summary=summary)

    def _scan_urls(
        self,
        store: StateStore,
        client: DriveClient,
        urls: list[ParsedUrl],
        settings: AppSettings,
        *,
        create_local_dirs: bool,
    ) -> list[dict[str, str]]:
        # Track top-level names assigned in dest_dir to prevent folder/file collisions.
        # Counts let us temporarily release the current root's own previous name before
        # resolving it again, without accidentally releasing another root that shares it.
        access_issues: list[dict[str, str]] = []
        used_top_lower: set[str] = set()
        top_name_counts: Counter[str] = Counter()

        def reserve_top_name(path: str) -> None:
            name = path.split("/", 1)[0].lower() if path else ""
            if name:
                top_name_counts[name] += 1
                used_top_lower.add(name)

        def release_top_name(path: str) -> None:
            name = path.split("/", 1)[0].lower() if path else ""
            if not name or top_name_counts[name] <= 0:
                return
            top_name_counts[name] -= 1
            if top_name_counts[name] == 0:
                del top_name_counts[name]
                used_top_lower.discard(name)

        for existing_root in store.get_roots():
            reserve_top_name(existing_root.local_rel_dir)
        for existing_item in store.get_items():
            if existing_item.local_rel_path and "/" not in existing_item.local_rel_path:
                reserve_top_name(existing_item.local_rel_path)

        multiple_urls = len(urls) > 1
        total_urls = len(urls)
        scan_root_ids: list[str] = []
        folders_scanned = 0

        def emit_scan_progress(index: int, current_path: str) -> None:
            summary = store.get_summary(root_ids=scan_root_ids)
            self._emit(
                "scan_progress",
                root_index=index,
                root_total=total_urls,
                files_found=int(summary.get("total", 0) or 0),
                folders_scanned=folders_scanned,
                current_path=current_path,
            )

        for idx, parsed in enumerate(urls, start=1):
            if self.stop_event.is_set():
                raise DownloadCancelledError()
            if self.pause_event.is_set():
                raise DownloadPausedError()

            if parsed.item_id not in scan_root_ids:
                scan_root_ids.append(parsed.item_id)
            existing_root = store.get_root(parsed.item_id)
            if existing_root:
                # This old assignment belongs to the root being rescanned. Keeping it
                # in the occupied-name set would force a spurious ID-suffixed duplicate
                # folder on every scan/resume cycle.
                release_top_name(existing_root.local_rel_dir)
            emit_scan_progress(idx, existing_root.name if existing_root and existing_root.name else parsed.canonical_url)
            self._log("INFO", f"[{idx}/{total_urls}] Scanning URL: {parsed.canonical_url}")
            root_kind = parsed.kind
            root_rk = parsed.resource_key or (existing_root.resource_key if existing_root else None)

            root_rec = RootRecord(
                root_id=parsed.item_id,
                url=parsed.canonical_url,
                kind=root_kind,
                resource_key=root_rk,
                name=existing_root.name if existing_root else "",
                local_rel_dir=existing_root.local_rel_dir if existing_root else "",
                status="scanning",
            )
            store.upsert_root(root_rec)

            try:
                # Resolve ambiguous /open?id=... links first.
                probed_entry = None
                if root_kind == ItemKind.AUTO:
                    probed_entry = client.probe_item(parsed.item_id, hint_kind=ItemKind.AUTO, resource_key=root_rk)
                    root_kind = probed_entry.kind
                    root_rk = probed_entry.resource_key or root_rk
                    root_rec.kind = root_kind
                    root_rec.resource_key = root_rk
                    if probed_entry.name:
                        root_rec.name = probed_entry.name

                if root_kind == ItemKind.FOLDER:
                    folders_scanned += self._scan_folder_tree(
                        store=store,
                        client=client,
                        root_rec=root_rec,
                        settings=settings,
                        used_top_lower=used_top_lower,
                        multiple_urls=multiple_urls,
                        create_local_dirs=create_local_dirs,
                        scan_root_ids=scan_root_ids,
                        root_index=idx,
                        root_total=total_urls,
                        folders_before=folders_scanned,
                    )
                    reserve_top_name(root_rec.local_rel_dir)
                else:
                    # Single file or Workspace document URL.
                    if probed_entry is None:
                        try:
                            probed_entry = client.probe_item(
                                parsed.item_id, hint_kind=root_kind, resource_key=root_rk
                            )
                        except (CaptchaRequiredError, AccessDeniedError, NotFoundError):
                            raise
                        except Exception as exc:
                            self._log(
                                "WARN",
                                f"Could not pre-fetch metadata for {parsed.item_id} ({exc}); will resolve during download.",
                            )
                    name = (probed_entry.name if probed_entry and probed_entry.name else f"file_{parsed.item_id[:8]}")
                    final_kind = probed_entry.kind if probed_entry else root_kind
                    if final_kind == ItemKind.SHORTCUT and probed_entry and probed_entry.target_id:
                        target_id = probed_entry.target_id
                    else:
                        target_id = None

                    if final_kind == ItemKind.FOLDER:
                        root_rec.kind = ItemKind.FOLDER
                        folders_scanned += self._scan_folder_tree(
                            store=store,
                            client=client,
                            root_rec=root_rec,
                            settings=settings,
                            used_top_lower=used_top_lower,
                            multiple_urls=multiple_urls,
                            create_local_dirs=create_local_dirs,
                            scan_root_ids=scan_root_ids,
                            root_index=idx,
                            root_total=total_urls,
                            folders_before=folders_scanned,
                        )
                        reserve_top_name(root_rec.local_rel_dir)
                        emit_scan_progress(idx, root_rec.name or parsed.canonical_url)
                        continue

                    existing_item = store.get_item(f"{parsed.item_id}:ROOT:{parsed.item_id}")
                    existing_base = existing_item.local_rel_path if existing_item else None
                    if existing_base:
                        release_top_name(existing_base)
                    export_fmt = settings.export_format_for(final_kind)
                    display_base = sanitize_name(name, parsed.item_id)
                    if export_fmt:
                        display_base = ensure_extension(display_base, export_fmt)
                    local_name = resolve_unique_child_name(
                        display_base,
                        parsed.item_id,
                        used_top_lower,
                        existing_assignment=existing_base,
                    )
                    reserve_top_name(local_name)
                    item = DownloadItem(
                        item_uid=f"{parsed.item_id}:ROOT:{parsed.item_id}",
                        root_id=parsed.item_id,
                        item_id=parsed.item_id,
                        parent_id="ROOT",
                        name=name,
                        kind=final_kind,
                        mime_type=probed_entry.mime_type if probed_entry else "",
                        resource_key=(probed_entry.target_resource_key if (probed_entry and probed_entry.target_resource_key) else root_rk),
                        target_id=target_id,
                        expected_size=probed_entry.size if probed_entry else None,
                        md5_checksum=probed_entry.md5_checksum if probed_entry else None,
                        modified_time=probed_entry.modified_time if probed_entry else None,
                        local_rel_path=local_name,
                        status=(
                            ItemStatus.UNSUPPORTED
                            if final_kind == ItemKind.UNSUPPORTED
                            else ItemStatus.PENDING
                        ),
                    )
                    store.upsert_discovered_item(item)
                    root_rec.name = name
                    root_rec.status = "scanned"
                    root_rec.last_scanned_at = time.time()
                    store.upsert_root(root_rec)
                    self._log("OK", f"Queued single item: {local_name}")
            except (DownloadCancelledError, DownloadPausedError, CaptchaRequiredError):
                root_rec.status = "paused"
                store.upsert_root(root_rec)
                raise
            except (AccessDeniedError, NotFoundError, QuotaExceededError, RateLimitError, TransientNetworkError) as exc:
                root_rec.status = "error"
                root_rec.error = str(exc)
                store.upsert_root(root_rec)
                if isinstance(exc, AccessDeniedError):
                    access_issues.append(
                        {"url": parsed.canonical_url, "reason": "locked", "message": "Private — set Share to 'Anyone with the link'"}
                    )
                elif isinstance(exc, NotFoundError):
                    access_issues.append(
                        {"url": parsed.canonical_url, "reason": "not_found", "message": "Not found or removed"}
                    )
                self._log("ERROR", f"Failed to scan {parsed.canonical_url}: {exc}")
            emit_scan_progress(idx, root_rec.name or parsed.canonical_url)
        return access_issues

    def _scan_folder_tree(
        self,
        *,
        store: StateStore,
        client: DriveClient,
        root_rec: RootRecord,
        settings: AppSettings,
        used_top_lower: set[str],
        multiple_urls: bool,
        create_local_dirs: bool,
        scan_root_ids: list[str],
        root_index: int,
        root_total: int,
        folders_before: int,
    ) -> int:
        """Iterative BFS scan of a Drive folder tree with cycle protection."""
        root_folder_id = root_rec.root_id
        # Fetch root folder listing first to obtain real folder name.
        root_listing = self._list_folder_with_retry(client, root_folder_id, root_rec.resource_key)
        # Keep fallback names readable; Drive IDs belong in metadata, not user-visible folders.
        folder_name = root_listing.title or root_rec.name or "Shared folder"
        root_rec.name = folder_name

        if settings.create_root_subfolder or multiple_urls:
            root_dir_name = resolve_unique_child_name(
                folder_name,
                root_folder_id,
                used_top_lower,
                existing_assignment=root_rec.local_rel_dir or None,
                max_len=120,
            )
            root_rel_dir = root_dir_name
            if create_local_dirs:
                os.makedirs(safe_resolve_dest_path(store.dest_dir, root_rel_dir), exist_ok=True)
        else:
            root_rel_dir = ""

        root_rec.local_rel_dir = root_rel_dir
        store.upsert_root(root_rec)
        self._log(
            "INFO",
            f"Scanning folder '{folder_name}' (source: {root_listing.source}) -> "
            f"{root_rel_dir or '(destination root)'}",
        )

        # Queue elements: (folder_id, parent_id, name, local_rel_path, resource_key, prefetched_listing)
        bfs: deque[tuple[str, str, str, str, Optional[str], Optional[object]]] = deque()
        bfs.append((root_folder_id, "ROOT", folder_name, root_rel_dir, root_rec.resource_key, root_listing))
        visited_folder_ids: set[str] = {root_folder_id}

        scanned_folders = 0
        discovered_files = 0

        while bfs:
            if self.stop_event.is_set():
                raise DownloadCancelledError()
            if self.pause_event.is_set():
                raise DownloadPausedError()

            fid, parent_id, fname, f_rel, f_rk, prefetched = bfs.popleft()
            try:
                listing = prefetched or self._list_folder_with_retry(client, fid, f_rk)
            except (DownloadCancelledError, DownloadPausedError, CaptchaRequiredError):
                raise
            except Exception as exc:
                store.upsert_folder(
                    FolderRecord(
                        folder_id=fid,
                        root_id=root_folder_id,
                        parent_id=parent_id,
                        name=fname,
                        local_rel_path=f_rel,
                        resource_key=f_rk,
                        scanned=False,
                        scan_error=str(exc),
                    )
                )
                self._log("ERROR", f"Could not scan subfolder '{f_rel or fname}': {exc}")
                continue

            if listing.truncated_warning:
                self._log("WARN", f"[{f_rel or fname}] {listing.truncated_warning}")

            # Ensure even empty folders are created locally.
            if f_rel and create_local_dirs:
                os.makedirs(safe_resolve_dest_path(store.dest_dir, f_rel), exist_ok=True)

            store.upsert_folder(
                FolderRecord(
                    folder_id=fid,
                    root_id=root_folder_id,
                    parent_id=parent_id,
                    name=listing.title or fname,
                    local_rel_path=f_rel,
                    resource_key=f_rk,
                    scanned=True,
                    entry_count=len(listing.entries),
                    truncated_warning=listing.truncated_warning or "",
                )
            )
            scanned_folders += 1

            # Load existing child assignments in this folder so names stay stable across scans.
            existing_map = store.get_child_name_map(root_folder_id, fid)
            used_child_lower: set[str] = {v.lower() for v in existing_map.values()}

            # Sort deterministically by item_id when assigning brand-new names so collisions never drift.
            sorted_entries = sorted(listing.entries, key=lambda e: (e.item_id, e.name))

            for entry in sorted_entries:
                if self.stop_event.is_set():
                    raise DownloadCancelledError()
                if self.pause_event.is_set():
                    raise DownloadPausedError()

                entry_kind = entry.kind
                entry_rk = entry.target_resource_key or entry.resource_key
                effective_target_id = entry.target_id or entry.item_id

                # Resolve ambiguous /open?id= entries found inside embeddedfolderview.
                if entry_kind == ItemKind.AUTO:
                    try:
                        probed = client.probe_item(entry.item_id, hint_kind=ItemKind.AUTO, resource_key=entry_rk)
                        entry_kind = probed.kind
                        entry_rk = probed.resource_key or entry_rk
                        if probed.target_id:
                            effective_target_id = probed.target_id
                    except (CaptchaRequiredError,):
                        raise
                    except Exception:
                        entry_kind = ItemKind.FILE

                # Unresolved shortcut: attempt probe, otherwise mark unsupported clearly.
                if entry_kind == ItemKind.SHORTCUT:
                    try:
                        probed = client.probe_item(entry.item_id, hint_kind=ItemKind.AUTO, resource_key=entry_rk)
                        if probed.kind != ItemKind.SHORTCUT:
                            entry_kind = probed.kind
                            effective_target_id = probed.target_id or effective_target_id
                            entry_rk = probed.resource_key or entry_rk
                        else:
                            entry_kind = ItemKind.UNSUPPORTED
                    except (CaptchaRequiredError,):
                        raise
                    except Exception:
                        entry_kind = ItemKind.UNSUPPORTED

                if entry_kind == ItemKind.FOLDER:
                    if effective_target_id in visited_folder_ids:
                        self._log(
                            "WARN",
                            f"Skipping cyclic/already-visited folder reference: '{entry.name}' ({effective_target_id})",
                        )
                        continue
                    visited_folder_ids.add(effective_target_id)
                    existing_sub = existing_map.get(effective_target_id) or existing_map.get(entry.item_id)
                    # Remove existing_sub from used_child_lower only when reusing its own slot.
                    if existing_sub:
                        sub_name = existing_sub
                    else:
                        sub_name = resolve_unique_child_name(
                            entry.name, effective_target_id, used_child_lower, max_len=120
                        )
                    sub_rel = join_rel_path(f_rel, sub_name)
                    bfs.append((effective_target_id, fid, entry.name, sub_rel, entry_rk, None))
                else:
                    existing_file_name = existing_map.get(entry.item_id)
                    if existing_file_name:
                        local_name = existing_file_name
                    else:
                        raw_for_disk = entry.name
                        export_fmt = settings.export_format_for(entry_kind)
                        if export_fmt:
                            raw_for_disk = ensure_extension(sanitize_name(raw_for_disk, entry.item_id), export_fmt)
                        local_name = resolve_unique_child_name(
                            raw_for_disk, entry.item_id, used_child_lower, max_len=180
                        )
                    file_rel = join_rel_path(f_rel, local_name)
                    item_uid = f"{root_folder_id}:{fid}:{entry.item_id}"
                    item = DownloadItem(
                        item_uid=item_uid,
                        root_id=root_folder_id,
                        item_id=entry.item_id,
                        parent_id=fid,
                        name=entry.name,
                        kind=entry_kind,
                        mime_type=entry.mime_type,
                        resource_key=entry_rk,
                        target_id=entry.target_id,
                        expected_size=entry.size,
                        md5_checksum=entry.md5_checksum,
                        modified_time=entry.modified_time,
                        local_rel_path=file_rel,
                        status=(
                            ItemStatus.UNSUPPORTED
                            if entry_kind == ItemKind.UNSUPPORTED
                            else ItemStatus.PENDING
                        ),
                    )
                    store.upsert_discovered_item(item)
                    discovered_files += 1

            summary = store.get_summary(root_ids=scan_root_ids)
            self._emit(
                "scan_progress",
                root_index=root_index,
                root_total=root_total,
                files_found=int(summary.get("total", 0) or 0),
                folders_scanned=folders_before + scanned_folders,
                current_path=f_rel or folder_name,
                folder_name=f_rel or folder_name,
                scanned_folders=scanned_folders,
                discovered_files=discovered_files,
                queued_folders=len(bfs),
            )
            if scanned_folders % 5 == 0:
                self._emit_snapshot(store, root_ids=scan_root_ids)

        root_rec.status = "scanned"
        root_rec.error = ""
        root_rec.last_scanned_at = time.time()
        store.upsert_root(root_rec)
        self._log(
            "OK",
            f"Finished scanning '{folder_name}': {scanned_folders} folder(s), {discovered_files} file(s).",
        )
        return scanned_folders

    def _list_folder_with_retry(
        self,
        client: DriveClient,
        folder_id: str,
        resource_key: Optional[str],
    ):
        last_err: Optional[Exception] = None
        for attempt in range(3):
            if self.stop_event.is_set():
                raise DownloadCancelledError()
            if self.pause_event.is_set():
                raise DownloadPausedError()
            try:
                return client.list_folder(folder_id, resource_key=resource_key)
            except (CaptchaRequiredError, AccessDeniedError, NotFoundError):
                raise
            except (RateLimitError, TransientNetworkError) as exc:
                last_err = exc
                if attempt == 2:
                    raise
                wait_s = (
                    exc.retry_after
                    if isinstance(exc, RateLimitError) and exc.retry_after is not None
                    else 2.0 * (attempt + 1)
                )
                self._log("WARN", f"Temporary scan error on folder {folder_id}: {exc} — retrying in {wait_s:.1f}s")
                _interruptible_wait(wait_s, self.stop_event, self.pause_event)
        if last_err:
            raise last_err
        raise TransientNetworkError(f"Failed to list folder {folder_id}")

    def _verify_downloaded_files(
        self,
        store: StateStore,
        settings: AppSettings,
        root_ids: Optional[list[str]] = None,
    ) -> dict[str, int]:
        """Verify all completed files in parallel (native OpenSSL C releases the GIL) and flag damage."""
        hw = detect_hardware_profile()
        workers = settings.verify_parallel_workers or hw.verify_workers
        done_items = [
            it for it in store.get_items(statuses=[ItemStatus.DONE], root_ids=root_ids)
            if it.kind != ItemKind.UNSUPPORTED and it.local_rel_path
        ]
        summary = {"checked": 0, "healthy": 0, "corrupt": 0, "missing": 0, "baselined": 0}
        total = len(done_items)
        if total == 0:
            self._log("INFO", "No completed files to verify yet.")
            return summary

        self._log(
            "INFO",
            f"Verifying {total} downloaded file(s) using {workers} worker(s) ({hw.hash_backend})...",
        )

        def _check_one(it: DownloadItem) -> tuple[DownloadItem, str, Optional[str], str]:
            if self.stop_event.is_set() or self.pause_event.is_set():
                return it, "cancelled", None, ""
            try:
                final_path = safe_resolve_dest_path(store.dest_dir, it.local_rel_path)
            except ValueError as exc:
                return it, "corrupt", None, f"Invalid path: {exc}"
            if not os.path.isfile(final_path):
                return it, "missing", None, "Missing on disk — queued to re-download"
            local_size = os.path.getsize(final_path)
            if it.expected_size is not None and local_size != it.expected_size:
                return (
                    it,
                    "corrupt",
                    None,
                    f"Size mismatch ({local_size} vs {it.expected_size} bytes)",
                )
            need_md5 = bool(it.md5_checksum)
            # Resume integrity is mandatory, even when optional transfer verification was disabled.
            need_sha = True
            if need_md5 or need_sha:
                try:
                    got_md5, got_sha = compute_file_hashes(
                        final_path,
                        need_md5=need_md5,
                        need_sha256=need_sha,
                        stop_event=self.stop_event,
                    )
                except InterruptedError:
                    return it, "cancelled", None, ""
                except OSError as exc:
                    return it, "corrupt", None, f"Read error: {exc}"
                if need_md5 and got_md5 and got_md5.lower() != it.md5_checksum.lower():  # type: ignore[union-attr]
                    return (
                        it,
                        "corrupt",
                        None,
                        f"MD5 mismatch (expected {it.md5_checksum}, got {got_md5})",
                    )
                if it.local_sha256 and got_sha and got_sha.lower() != it.local_sha256.lower():
                    return (
                        it,
                        "corrupt",
                        None,
                        "SHA-256 mismatch (file corrupted on disk) — auto-repair queued",
                    )
                # A file without a saved SHA-256 or Drive MD5 has no trusted content identity.
                if not it.local_sha256 and not it.md5_checksum:
                    return it, "corrupt", None, "No trusted checksum baseline; re-downloading to verify actual contents"
                return it, "healthy", got_sha, ""
            return it, "healthy", None, ""

        with ThreadPoolExecutor(max_workers=max(1, min(workers, total))) as pool:
            futures = [pool.submit(_check_one, it) for it in done_items]
            for fut in as_completed(futures):
                if self.stop_event.is_set():
                    raise DownloadCancelledError()
                if self.pause_event.is_set():
                    raise DownloadPausedError()
                it, verdict, got_sha, err_msg = fut.result()
                if verdict == "cancelled":
                    continue
                summary["checked"] += 1
                now_ts = time.time()
                if verdict == "healthy":
                    summary["healthy"] += 1
                    had_sha = bool(it.local_sha256)
                    if got_sha and not had_sha:
                        summary["baselined"] += 1
                    store.update_item(
                        it.item_uid,
                        local_sha256=got_sha or it.local_sha256,
                        last_verified_at=now_ts,
                        integrity_status="ok",
                    )
                elif verdict == "missing":
                    summary["missing"] += 1
                    store.update_item(
                        it.item_uid,
                        status=ItemStatus.PENDING,
                        bytes_downloaded=0,
                        clear_etag=True,
                        clear_local_sha256=True,
                        clear_part_blocks=True,
                        integrity_status="corrupt",
                        last_error=err_msg,
                    )
                    self._log("WARN", f"Missing file detected: {it.local_rel_path}")
                else:
                    summary["corrupt"] += 1
                    store.update_item(
                        it.item_uid,
                        status=ItemStatus.PENDING,
                        bytes_downloaded=0,
                        clear_etag=True,
                        clear_local_sha256=True,
                        clear_part_blocks=True,
                        integrity_status="corrupt",
                        last_error=err_msg,
                    )
                    self._log("WARN", f"Corrupted file detected: {it.local_rel_path} ({err_msg})")

                self._emit(
                    "verify_progress",
                    checked=summary["checked"],
                    total=total,
                    name=it.local_rel_path or it.name,
                    healthy=summary["healthy"],
                    corrupt=summary["corrupt"],
                    missing=summary["missing"],
                )

        return summary

    def _download_pending(
        self,
        store: StateStore,
        client: DriveClient,
        settings: AppSettings,
        *,
        root_ids: Optional[list[str]] = None,
    ) -> tuple[str, str]:
        all_items = store.get_items(root_ids=root_ids)
        queue_items = [
            it
            for it in all_items
            if it.status in (ItemStatus.PENDING, ItemStatus.PAUSED, ItemStatus.DOWNLOADING)
            or (it.kind == ItemKind.UNSUPPORTED and it.status != ItemStatus.SKIPPED and not it.last_error)
        ]

        if not queue_items:
            summary = store.get_summary(root_ids=root_ids)
            msg = (
                f"Nothing pending! {summary['done']} done, {summary['failed']} failed, "
                f"{summary['quota_exceeded']} quota-limited, {summary['unsupported']} unsupported."
            )
            self._log("OK", msg)
            return "completed", msg

        # Keep the visible counter anchored to the complete indexed file list.  A
        # resumed run therefore starts at (for example) 51 of 100, not 1 of 50.
        total_items = len(all_items)
        item_positions = {it.item_uid: pos for pos, it in enumerate(all_items, start=1)}
        self._log(
            "INFO",
            f"Continuing sequential download: {len(queue_items)} of {total_items} item(s) need work.",
        )

        def _on_progress(
            item: DownloadItem,
            downloaded: int,
            total: Optional[int],
            speed: float,
            eta: Optional[float],
        ) -> None:
            self._emit(
                "file_progress",
                item_uid=item.item_uid,
                name=item.local_rel_path or item.name,
                downloaded=downloaded,
                total=total,
                speed=speed,
                eta=eta,
            )

        downloader = FileDownloader(
            client=client,
            store=store,
            settings=settings,
            stop_event=self.stop_event,
            pause_event=self.pause_event,
            progress_cb=_on_progress,
            log_cb=self._log,
        )

        consecutive_net_failures = 0
        for queue_idx, item in enumerate(queue_items, start=1):
            if self.stop_event.is_set():
                raise DownloadCancelledError()
            if self.pause_event.is_set():
                raise DownloadPausedError()

            overall_index = item_positions.get(item.item_uid, queue_idx)
            self._emit(
                "item_started",
                index=overall_index,
                total_queue=total_items,
                queue_index=queue_idx,
                queue_total=len(queue_items),
                item_uid=item.item_uid,
                name=item.local_rel_path or item.name,
            )
            status = downloader.download_item(item)
            self._emit_snapshot(store, root_ids=root_ids)

            if status == ItemStatus.DONE:
                consecutive_net_failures = 0
            elif status == ItemStatus.FAILED:
                consecutive_net_failures += 1
                if consecutive_net_failures >= settings.stop_on_consecutive_network_errors:
                    msg = (
                        f"Paused after {consecutive_net_failures} consecutive failures. "
                        "Check your internet connection, then click Download Files to continue."
                    )
                    self._log("ERROR", msg)
                    return "paused_errors", msg
            else:
                consecutive_net_failures = 0

            # Gentle spacing between files to avoid Google rate limits.
            if queue_idx < len(queue_items) and settings.delay_between_files > 0:
                _interruptible_wait(
                    settings.delay_between_files, self.stop_event, self.pause_event
                )

        summary = store.get_summary(root_ids=root_ids)
        msg = (
            f"Finished queue: {summary['done']} done, {summary['failed']} failed, "
            f"{summary['quota_exceeded']} quota-limited, {summary['access_denied']} access-denied, "
            f"{summary['not_found']} not-found, {summary['unsupported']} unsupported."
        )
        self._log("OK", msg)
        return "completed", msg


def export_report(dest_dir: str, output_path: str) -> int:
    """Export the current manifest state to CSV or JSON. Returns row count."""
    store = StateStore(dest_dir)
    try:
        items = store.get_items()
        summary = store.get_summary()
        roots = store.get_roots()
    finally:
        store.close()

    if output_path.lower().endswith(".json"):
        payload = {
            "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "destination": os.path.abspath(dest_dir),
            "summary": summary,
            "roots": [
                {
                    "root_id": r.root_id,
                    "url": r.url,
                    "name": r.name,
                    "kind": r.kind.value,
                    "status": r.status,
                    "error": r.error,
                }
                for r in roots
            ],
            "items": [
                {
                    "name": it.name,
                    "local_rel_path": it.local_rel_path,
                    "kind": it.kind.value,
                    "status": it.status.value,
                    "expected_size": it.expected_size,
                    "bytes_downloaded": it.bytes_downloaded,
                    "drive_url": it.drive_url,
                    "attempts": it.attempts,
                    "local_sha256": it.local_sha256 or "",
                    "integrity_status": it.integrity_status or "",
                    "last_error": it.last_error,
                }
                for it in items
            ],
        }
        with open(output_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
    else:
        with open(output_path, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(
                [
                    "Name",
                    "Local Relative Path",
                    "Type",
                    "Status",
                    "Expected Bytes",
                    "Downloaded Bytes",
                    "Attempts",
                    "Local SHA-256",
                    "Integrity",
                    "Drive URL",
                    "Details / Error",
                ]
            )
            for it in items:
                writer.writerow(
                    [
                        it.name,
                        it.local_rel_path,
                        it.kind.value,
                        it.status.value,
                        "" if it.expected_size is None else it.expected_size,
                        it.bytes_downloaded,
                        it.attempts,
                        it.local_sha256 or "",
                        it.integrity_status or "",
                        it.drive_url,
                        it.last_error,
                    ]
                )
    return len(items)
