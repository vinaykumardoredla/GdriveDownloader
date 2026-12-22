"""Crash-safe SQLite manifest store and local filesystem reconciliation."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
from typing import Optional

from .app_info import get_data_dir

from .models import (
    ConflictPolicy,
    DownloadItem,
    FolderRecord,
    ItemKind,
    ItemStatus,
    PART_SUFFIX,
    RootRecord,
    STATE_DB_NAME,
)
from .path_utils import (
    get_part_path,
    normalize_rel_path,
    safe_resolve_dest_path,
    to_fs_path,
)

SCHEMA_VERSION = "2"
STATE_DIR_NAME = "download_state"


def _destination_key(dest_dir: str) -> str:
    """Return a stable, privacy-preserving key for a destination directory."""
    normalized = os.path.normcase(os.path.realpath(os.path.abspath(os.path.expanduser(dest_dir))))
    return hashlib.sha256(normalized.encode("utf-8", errors="surrogatepass")).hexdigest()


def get_state_dir(dest_dir: str) -> str:
    """Return per-destination recovery storage outside the user's download folder."""
    return os.path.join(os.fspath(get_data_dir()), STATE_DIR_NAME, _destination_key(dest_dir))


def get_state_db_path(dest_dir: str) -> str:
    return os.path.join(get_state_dir(dest_dir), STATE_DB_NAME)


def get_legacy_state_db_path(dest_dir: str) -> str:
    """Return the old manifest location used by versions before external state storage."""
    return os.path.join(os.path.abspath(dest_dir), STATE_DB_NAME)


def _remove_db_files(base: str) -> None:
    for suffix in ("", "-wal", "-shm"):
        target = to_fs_path(base + suffix)
        if os.path.isfile(target):
            try:
                os.remove(target)
            except OSError:
                pass


def _migrate_legacy_state_db(dest_dir: str, new_path: str) -> str:
    """Move a legacy in-folder database out safely, preserving committed WAL data."""
    old_path = get_legacy_state_db_path(dest_dir)
    old_fs_path = to_fs_path(old_path)
    new_fs_path = to_fs_path(new_path)
    if not os.path.isfile(old_fs_path):
        return new_path

    # If the external database already exists, it is authoritative; clean up any
    # leftover legacy files from an interrupted/previous migration.
    if os.path.isfile(new_fs_path):
        _remove_db_files(old_path)
        return new_path

    try:
        os.makedirs(to_fs_path(os.path.dirname(new_path)), exist_ok=True)
        temp_path = new_path + ".migrating"
        _remove_db_files(temp_path)
        source = sqlite3.connect(old_fs_path, timeout=30.0)
        target = sqlite3.connect(to_fs_path(temp_path), timeout=30.0)
        try:
            source.backup(target)
            target.commit()
        finally:
            target.close()
            source.close()
        os.replace(to_fs_path(temp_path), new_fs_path)
        _remove_db_files(old_path)
        return new_path
    except (OSError, sqlite3.Error):
        # Preserve compatibility and all user state if the external data folder
        # cannot be written or the old database cannot be copied.
        _remove_db_files(new_path + ".migrating")
        return old_path


def has_state_db(dest_dir: str) -> bool:
    if not dest_dir:
        return False
    return any(
        os.path.isfile(to_fs_path(path))
        for path in (get_state_db_path(dest_dir), get_legacy_state_db_path(dest_dir))
    )


def remove_state_db(dest_dir: str) -> None:
    """Delete current and legacy SQLite manifests, including WAL/SHM sidecars."""
    if not dest_dir:
        return
    _remove_db_files(get_state_db_path(dest_dir))
    _remove_db_files(get_legacy_state_db_path(dest_dir))
    try:
        os.rmdir(to_fs_path(get_state_dir(dest_dir)))
    except OSError:
        pass


class StateStore:
    """Thread-safe SQLite manifest stored in per-destination application data."""

    def __init__(self, dest_dir: str):
        self.dest_dir = os.path.abspath(dest_dir)
        os.makedirs(to_fs_path(self.dest_dir), exist_ok=True)
        self.db_path = _migrate_legacy_state_db(self.dest_dir, get_state_db_path(self.dest_dir))
        os.makedirs(to_fs_path(os.path.dirname(self.db_path)), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.db_path,
            check_same_thread=False,
            timeout=30.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._normalize_saved_link_shortcuts()

    def _normalize_saved_link_shortcuts(self) -> None:
        """Count legacy, already-created .url shortcuts as completed saved files."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT item_uid, local_rel_path, status FROM items WHERE status IN (?, ?) AND last_error LIKE ?",
                (ItemStatus.UNSUPPORTED.value, ItemStatus.DONE.value, "Saved .url link shortcut%"),
            ).fetchall()
            for row in rows:
                item_uid = str(row["item_uid"])
                old_status = str(row["status"] or "")
                try:
                    path = safe_resolve_dest_path(self.dest_dir, str(row["local_rel_path"] or ""))
                    exists = os.path.isfile(path)
                    size = os.path.getsize(path) if exists else 0
                except (OSError, ValueError):
                    exists = False
                    size = 0
                if exists:
                    self._conn.execute(
                        "UPDATE items SET status = ?, bytes_downloaded = ?, expected_size = ?, updated_at = ? "
                        "WHERE item_uid = ? AND status = ?",
                        (ItemStatus.DONE.value, size, size, time.time(), item_uid, old_status),
                    )
                else:
                    self._conn.execute(
                        "UPDATE items SET status = ?, bytes_downloaded = 0, expected_size = NULL, last_error = '', updated_at = ? "
                        "WHERE item_uid = ? AND status = ?",
                        (ItemStatus.PENDING.value, time.time(), item_uid, old_status),
                    )
            self._conn.commit()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=15000;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );

                CREATE TABLE IF NOT EXISTS roots (
                    root_id TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    resource_key TEXT,
                    name TEXT DEFAULT '',
                    local_rel_dir TEXT DEFAULT '',
                    status TEXT DEFAULT 'pending',
                    error TEXT DEFAULT '',
                    last_scanned_at REAL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS folders (
                    folder_id TEXT NOT NULL,
                    root_id TEXT NOT NULL,
                    parent_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    local_rel_path TEXT NOT NULL,
                    resource_key TEXT,
                    scanned INTEGER DEFAULT 0,
                    scan_error TEXT DEFAULT '',
                    entry_count INTEGER DEFAULT 0,
                    truncated_warning TEXT DEFAULT '',
                    PRIMARY KEY (root_id, parent_id, folder_id)
                );

                CREATE TABLE IF NOT EXISTS items (
                    item_uid TEXT PRIMARY KEY,
                    root_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    parent_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    mime_type TEXT DEFAULT '',
                    resource_key TEXT,
                    target_id TEXT,
                    expected_size INTEGER,
                    md5_checksum TEXT,
                    modified_time TEXT,
                    local_rel_path TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    bytes_downloaded INTEGER DEFAULT 0,
                    etag TEXT,
                    accept_ranges INTEGER,
                    attempts INTEGER DEFAULT 0,
                    last_error TEXT DEFAULT '',
                    updated_at REAL DEFAULT 0,
                    local_sha256 TEXT,
                    part_blocks_json TEXT,
                    last_verified_at REAL DEFAULT 0,
                    integrity_status TEXT DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_items_status ON items(status);
                CREATE INDEX IF NOT EXISTS idx_items_root ON items(root_id);
                CREATE INDEX IF NOT EXISTS idx_items_item_id ON items(item_id);
                CREATE INDEX IF NOT EXISTS idx_items_parent ON items(root_id, parent_id);
                """
            )
            # Safe idempotent v1 -> v2 column migration for existing manifest databases.
            existing_cols = {
                row["name"] for row in self._conn.execute("PRAGMA table_info(items)").fetchall()
            }
            for col_name, col_ddl in (
                ("local_sha256", "TEXT"),
                ("part_blocks_json", "TEXT"),
                ("last_verified_at", "REAL DEFAULT 0"),
                ("integrity_status", "TEXT DEFAULT ''"),
            ):
                if col_name not in existing_cols:
                    self._conn.execute(f"ALTER TABLE items ADD COLUMN {col_name} {col_ddl}")
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (SCHEMA_VERSION,),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.commit()
            finally:
                self._conn.close()

    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
            return row["value"] if row else default

    # --- Roots ---

    def upsert_root(self, root: RootRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO roots(
                    root_id, url, kind, resource_key, name, local_rel_dir,
                    status, error, last_scanned_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(root_id) DO UPDATE SET
                    url = excluded.url,
                    kind = CASE WHEN excluded.kind != 'auto' THEN excluded.kind ELSE roots.kind END,
                    resource_key = COALESCE(excluded.resource_key, roots.resource_key),
                    name = CASE WHEN excluded.name != '' THEN excluded.name ELSE roots.name END,
                    local_rel_dir = CASE WHEN excluded.local_rel_dir != '' THEN excluded.local_rel_dir ELSE roots.local_rel_dir END,
                    status = excluded.status,
                    error = excluded.error,
                    last_scanned_at = CASE WHEN excluded.last_scanned_at > 0 THEN excluded.last_scanned_at ELSE roots.last_scanned_at END
                """,
                (
                    root.root_id,
                    root.url,
                    root.kind.value,
                    root.resource_key,
                    root.name,
                    normalize_rel_path(root.local_rel_dir),
                    root.status,
                    root.error,
                    root.last_scanned_at,
                ),
            )
            self._conn.commit()

    def get_roots(self) -> list[RootRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM roots ORDER BY rowid ASC"
            ).fetchall()
        return [
            RootRecord(
                root_id=r["root_id"],
                url=r["url"],
                kind=ItemKind(r["kind"]),
                resource_key=r["resource_key"],
                name=r["name"] or "",
                local_rel_dir=r["local_rel_dir"] or "",
                status=r["status"] or "pending",
                error=r["error"] or "",
                last_scanned_at=float(r["last_scanned_at"] or 0.0),
            )
            for r in rows
        ]

    def get_root(self, root_id: str) -> Optional[RootRecord]:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM roots WHERE root_id = ?", (root_id,)
            ).fetchone()
        if not r:
            return None
        return RootRecord(
            root_id=r["root_id"],
            url=r["url"],
            kind=ItemKind(r["kind"]),
            resource_key=r["resource_key"],
            name=r["name"] or "",
            local_rel_dir=r["local_rel_dir"] or "",
            status=r["status"] or "pending",
            error=r["error"] or "",
            last_scanned_at=float(r["last_scanned_at"] or 0.0),
        )

    # --- Folders ---

    def upsert_folder(self, folder: FolderRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO folders(
                    folder_id, root_id, parent_id, name, local_rel_path,
                    resource_key, scanned, scan_error, entry_count, truncated_warning
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(root_id, parent_id, folder_id) DO UPDATE SET
                    name = excluded.name,
                    local_rel_path = excluded.local_rel_path,
                    resource_key = COALESCE(excluded.resource_key, folders.resource_key),
                    scanned = excluded.scanned,
                    scan_error = excluded.scan_error,
                    entry_count = excluded.entry_count,
                    truncated_warning = excluded.truncated_warning
                """,
                (
                    folder.folder_id,
                    folder.root_id,
                    folder.parent_id,
                    folder.name,
                    normalize_rel_path(folder.local_rel_path),
                    folder.resource_key,
                    1 if folder.scanned else 0,
                    folder.scan_error,
                    folder.entry_count,
                    folder.truncated_warning,
                ),
            )
            self._conn.commit()

    def get_folders(self, root_ids: Optional[list[str]] = None) -> list[FolderRecord]:
        """Return scanned folder metadata, optionally limited to selected Drive roots."""
        params: list[object] = []
        where = ""
        if root_ids:
            placeholders = ",".join("?" for _ in root_ids)
            where = f"WHERE root_id IN ({placeholders})"
            params.extend(root_ids)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM folders {where} ORDER BY root_id, local_rel_path", params
            ).fetchall()
        return [
            FolderRecord(
                folder_id=str(row["folder_id"]),
                root_id=str(row["root_id"]),
                parent_id=str(row["parent_id"]),
                name=str(row["name"] or ""),
                local_rel_path=str(row["local_rel_path"] or ""),
                resource_key=row["resource_key"],
                scanned=bool(row["scanned"]),
                scan_error=str(row["scan_error"] or ""),
                entry_count=int(row["entry_count"] or 0),
                truncated_warning=str(row["truncated_warning"] or ""),
            )
            for row in rows
        ]

    def get_child_name_map(self, root_id: str, parent_id: str) -> dict[str, str]:
        """Return mapping `{child_id: basename}` already assigned in a folder."""
        mapping: dict[str, str] = {}
        with self._lock:
            f_rows = self._conn.execute(
                "SELECT folder_id, local_rel_path FROM folders WHERE root_id = ? AND parent_id = ?",
                (root_id, parent_id),
            ).fetchall()
            for r in f_rows:
                rel = normalize_rel_path(r["local_rel_path"])
                if rel:
                    mapping[r["folder_id"]] = rel.split("/")[-1]
            i_rows = self._conn.execute(
                "SELECT item_id, local_rel_path FROM items WHERE root_id = ? AND parent_id = ?",
                (root_id, parent_id),
            ).fetchall()
            for r in i_rows:
                rel = normalize_rel_path(r["local_rel_path"])
                if rel:
                    mapping[r["item_id"]] = rel.split("/")[-1]
        return mapping

    # --- Items ---

    @staticmethod
    def _row_to_item(r: sqlite3.Row) -> DownloadItem:
        accept = r["accept_ranges"]
        keys = set(r.keys())
        return DownloadItem(
            item_uid=r["item_uid"],
            root_id=r["root_id"],
            item_id=r["item_id"],
            parent_id=r["parent_id"],
            name=r["name"],
            kind=ItemKind(r["kind"]),
            mime_type=r["mime_type"] or "",
            resource_key=r["resource_key"],
            target_id=r["target_id"],
            expected_size=r["expected_size"],
            md5_checksum=r["md5_checksum"],
            modified_time=r["modified_time"],
            local_rel_path=r["local_rel_path"],
            status=ItemStatus(r["status"]),
            bytes_downloaded=int(r["bytes_downloaded"] or 0),
            etag=r["etag"],
            accept_ranges=None if accept is None else bool(accept),
            attempts=int(r["attempts"] or 0),
            last_error=r["last_error"] or "",
            updated_at=float(r["updated_at"] or 0.0),
            local_sha256=r["local_sha256"] if "local_sha256" in keys else None,
            part_blocks_json=r["part_blocks_json"] if "part_blocks_json" in keys else None,
            last_verified_at=float(r["last_verified_at"] or 0.0) if "last_verified_at" in keys else 0.0,
            integrity_status=(r["integrity_status"] or "") if "integrity_status" in keys else "",
        )

    def upsert_discovered_item(self, item: DownloadItem) -> DownloadItem:
        """Insert a newly scanned item or refresh metadata while preserving progress."""
        now = time.time()
        norm_path = normalize_rel_path(item.local_rel_path)
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM items WHERE item_uid = ?", (item.item_uid,)
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO items(
                        item_uid, root_id, item_id, parent_id, name, kind, mime_type,
                        resource_key, target_id, expected_size, md5_checksum,
                        modified_time, local_rel_path, status, bytes_downloaded,
                        etag, accept_ranges, attempts, last_error, updated_at,
                        local_sha256, part_blocks_json, last_verified_at, integrity_status
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.item_uid,
                        item.root_id,
                        item.item_id,
                        item.parent_id,
                        item.name,
                        item.kind.value,
                        item.mime_type,
                        item.resource_key,
                        item.target_id,
                        item.expected_size,
                        item.md5_checksum,
                        item.modified_time,
                        norm_path,
                        item.status.value,
                        item.bytes_downloaded,
                        item.etag,
                        None if item.accept_ranges is None else int(item.accept_ranges),
                        item.attempts,
                        item.last_error,
                        now,
                        item.local_sha256,
                        item.part_blocks_json,
                        item.last_verified_at,
                        item.integrity_status,
                    ),
                )
            else:
                # Preserve existing progress, status (unless user didn't finish or remote changed size),
                # and assigned local_rel_path so files don't silently rename across scans.
                old_size = existing["expected_size"]
                old_md5 = existing["md5_checksum"]
                old_status = existing["status"]
                new_status = old_status
                # If remote metadata proves the file changed since it finished, re-queue it.
                reset_integrity = False
                if old_status == ItemStatus.DONE.value:
                    if (
                        item.expected_size is not None
                        and old_size is not None
                        and item.expected_size != old_size
                    ) or (
                        item.md5_checksum
                        and old_md5
                        and item.md5_checksum.lower() != old_md5.lower()
                    ):
                        new_status = ItemStatus.PENDING.value
                        reset_integrity = True

                self._conn.execute(
                    """
                    UPDATE items SET
                        name = ?,
                        kind = CASE WHEN ? != 'auto' THEN ? ELSE kind END,
                        mime_type = CASE WHEN ? != '' THEN ? ELSE mime_type END,
                        resource_key = COALESCE(?, resource_key),
                        target_id = COALESCE(?, target_id),
                        expected_size = COALESCE(?, expected_size),
                        md5_checksum = COALESCE(?, md5_checksum),
                        modified_time = COALESCE(?, modified_time),
                        status = ?,
                        local_sha256 = CASE WHEN ? THEN NULL ELSE local_sha256 END,
                        part_blocks_json = CASE WHEN ? THEN NULL ELSE part_blocks_json END,
                        integrity_status = CASE WHEN ? THEN '' ELSE integrity_status END,
                        updated_at = ?
                    WHERE item_uid = ?
                    """,
                    (
                        item.name,
                        item.kind.value,
                        item.kind.value,
                        item.mime_type,
                        item.mime_type,
                        item.resource_key,
                        item.target_id,
                        item.expected_size,
                        item.md5_checksum,
                        item.modified_time,
                        new_status,
                        1 if reset_integrity else 0,
                        1 if reset_integrity else 0,
                        1 if reset_integrity else 0,
                        now,
                        item.item_uid,
                    ),
                )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM items WHERE item_uid = ?", (item.item_uid,)
            ).fetchone()
            return self._row_to_item(row)

    def update_item(
        self,
        item_uid: str,
        *,
        status: Optional[ItemStatus] = None,
        bytes_downloaded: Optional[int] = None,
        expected_size: Optional[int] = None,
        local_rel_path: Optional[str] = None,
        name: Optional[str] = None,
        kind: Optional[ItemKind] = None,
        mime_type: Optional[str] = None,
        etag: Optional[str] = None,
        accept_ranges: Optional[bool] = None,
        attempts: Optional[int] = None,
        last_error: Optional[str] = None,
        md5_checksum: Optional[str] = None,
        modified_time: Optional[str] = None,
        clear_etag: bool = False,
        local_sha256: Optional[str] = None,
        clear_local_sha256: bool = False,
        part_blocks_json: Optional[str] = None,
        clear_part_blocks: bool = False,
        last_verified_at: Optional[float] = None,
        integrity_status: Optional[str] = None,
    ) -> None:
        sets: list[str] = ["updated_at = ?"]
        params: list[object] = [time.time()]
        if status is not None:
            sets.append("status = ?")
            params.append(status.value)
        if bytes_downloaded is not None:
            sets.append("bytes_downloaded = ?")
            params.append(int(bytes_downloaded))
        if expected_size is not None:
            sets.append("expected_size = ?")
            params.append(int(expected_size))
        if local_rel_path is not None:
            sets.append("local_rel_path = ?")
            params.append(normalize_rel_path(local_rel_path))
        if name is not None:
            sets.append("name = ?")
            params.append(name)
        if kind is not None:
            sets.append("kind = ?")
            params.append(kind.value)
        if mime_type is not None:
            sets.append("mime_type = ?")
            params.append(mime_type)
        if clear_etag:
            sets.append("etag = NULL")
        elif etag is not None:
            sets.append("etag = ?")
            params.append(etag)
        if accept_ranges is not None:
            sets.append("accept_ranges = ?")
            params.append(int(accept_ranges))
        if attempts is not None:
            sets.append("attempts = ?")
            params.append(int(attempts))
        if last_error is not None:
            sets.append("last_error = ?")
            params.append(last_error)
        if md5_checksum is not None:
            sets.append("md5_checksum = ?")
            params.append(md5_checksum)
        if modified_time is not None:
            sets.append("modified_time = ?")
            params.append(modified_time)
        if clear_local_sha256:
            sets.append("local_sha256 = NULL")
        elif local_sha256 is not None:
            sets.append("local_sha256 = ?")
            params.append(local_sha256)
        if clear_part_blocks:
            sets.append("part_blocks_json = NULL")
        elif part_blocks_json is not None:
            sets.append("part_blocks_json = ?")
            params.append(part_blocks_json)
        if last_verified_at is not None:
            sets.append("last_verified_at = ?")
            params.append(float(last_verified_at))
        if integrity_status is not None:
            sets.append("integrity_status = ?")
            params.append(integrity_status)

        params.append(item_uid)
        sql = f"UPDATE items SET {', '.join(sets)} WHERE item_uid = ?"
        with self._lock:
            self._conn.execute(sql, params)
            self._conn.commit()

    def get_item(self, item_uid: str) -> Optional[DownloadItem]:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM items WHERE item_uid = ?", (item_uid,)
            ).fetchone()
        return self._row_to_item(r) if r else None

    def get_items(
        self,
        *,
        root_ids: Optional[list[str]] = None,
        statuses: Optional[list[ItemStatus]] = None,
    ) -> list[DownloadItem]:
        clauses: list[str] = []
        params: list[object] = []
        if root_ids:
            placeholders = ",".join("?" for _ in root_ids)
            clauses.append(f"root_id IN ({placeholders})")
            params.extend(root_ids)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(s.value for s in statuses)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM items {where} ORDER BY local_rel_path ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_item(r) for r in rows]

    def find_completed_by_effective_id(self, effective_id: str) -> Optional[DownloadItem]:
        """Find a verified completed item with the same Drive target/file ID."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM items
                WHERE status = ? AND (target_id = ? OR (target_id IS NULL AND item_id = ?))
                ORDER BY updated_at DESC
                """,
                (ItemStatus.DONE.value, effective_id, effective_id),
            ).fetchall()
        for r in rows:
            item = self._row_to_item(r)
            try:
                path = safe_resolve_dest_path(self.dest_dir, item.local_rel_path)
            except ValueError:
                continue
            if os.path.isfile(path):
                local_size = os.path.getsize(path)
                if item.expected_size is None or local_size == item.expected_size:
                    return item
        return None

    def reset_statuses_for_retry(
        self,
        statuses: Optional[list[ItemStatus]] = None,
        root_ids: Optional[list[str]] = None,
    ) -> int:
        targets = statuses or [
            ItemStatus.FAILED,
            ItemStatus.QUOTA_EXCEEDED,
            ItemStatus.ACCESS_DENIED,
            ItemStatus.PAUSED,
        ]
        placeholders = ",".join("?" for _ in targets)
        clauses = [f"status IN ({placeholders})"]
        params: list[object] = [s.value for s in targets]
        if root_ids:
            rp = ",".join("?" for _ in root_ids)
            clauses.append(f"root_id IN ({rp})")
            params.extend(root_ids)
        sql = f"""
            UPDATE items
            SET status = ?, last_error = '', attempts = 0, updated_at = ?
            WHERE {' AND '.join(clauses)}
        """
        with self._lock:
            cur = self._conn.execute(
                sql, [ItemStatus.PENDING.value, time.time(), *params]
            )
            self._conn.commit()
            return cur.rowcount

    def recover_interrupted_downloads(self) -> int:
        """Convert stale 'downloading' rows (left after crash/kill) back to 'paused'."""
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE items
                SET status = ?, updated_at = ?
                WHERE status = ?
                """,
                (ItemStatus.PAUSED.value, time.time(), ItemStatus.DOWNLOADING.value),
            )
            self._conn.commit()
            return cur.rowcount

    def reconcile_with_filesystem(
        self,
        conflict_policy: ConflictPolicy = ConflictPolicy.SMART_RESUME,
        root_ids: Optional[list[str]] = None,
    ) -> dict[str, int]:
        """Scan actual files on disk and reconcile every manifest record accurately.

        This guarantees resume accuracy even if the user manually moved, deleted,
        or copied files in the destination directory between sessions.
        """
        stats = {
            "checked": 0,
            "verified_done": 0,
            "resumable_part": 0,
            "requeued_missing": 0,
            "requeued_mismatch": 0,
            "skipped_existing": 0,
            "cleaned_stale_part": 0,
        }
        items = self.get_items(root_ids=root_ids)
        for item in items:
            if item.kind == ItemKind.UNSUPPORTED:
                continue
            if item.status == ItemStatus.SKIPPED:
                continue
            if not item.local_rel_path:
                continue
            stats["checked"] += 1
            try:
                final_path = safe_resolve_dest_path(self.dest_dir, item.local_rel_path)
            except ValueError:
                continue
            part_path = get_part_path(final_path)
            final_exists = os.path.isfile(final_path)
            part_exists = os.path.isfile(part_path)

            if conflict_policy == ConflictPolicy.OVERWRITE:
                if item.status == ItemStatus.DONE:
                    self.update_item(
                        item.item_uid,
                        status=ItemStatus.PENDING,
                        bytes_downloaded=os.path.getsize(part_path) if part_exists else 0,
                        last_error="",
                    )
                continue

            if final_exists:
                local_size = os.path.getsize(final_path)
                if conflict_policy == ConflictPolicy.SKIP_EXISTING and local_size > 0:
                    # Never treat a same-size/reserved/backup file as downloaded.
                    # Leave it in the queue so the downloader can validate a trusted
                    # MD5/SHA-256 reference or fetch and establish one.
                    if part_exists:
                        try:
                            os.remove(part_path)
                            stats["cleaned_stale_part"] += 1
                        except OSError:
                            pass
                    self.update_item(
                        item.item_uid,
                        status=ItemStatus.PENDING,
                        bytes_downloaded=0,
                        last_error="Existing file requires content verification",
                    )
                    stats["requeued_mismatch"] += 1
                    continue

                # SMART_RESUME: trust exact size match when expected_size is known.
                if item.expected_size is not None:
                    if local_size == item.expected_size:
                        if part_exists:
                            try:
                                os.remove(part_path)
                                stats["cleaned_stale_part"] += 1
                            except OSError:
                                pass
                        if item.status != ItemStatus.DONE or item.bytes_downloaded != local_size:
                            self.update_item(
                                item.item_uid,
                                status=ItemStatus.DONE,
                                bytes_downloaded=local_size,
                                last_error="",
                            )
                        stats["verified_done"] += 1
                    else:
                        # Truncated or changed file on disk -> re-download safely via .part.
                        self.update_item(
                            item.item_uid,
                            status=ItemStatus.PAUSED if part_exists else ItemStatus.PENDING,
                            bytes_downloaded=os.path.getsize(part_path) if part_exists else 0,
                            integrity_status="corrupt",
                            last_error=f"Size mismatch on disk ({local_size} vs {item.expected_size})",
                        )
                        stats["requeued_mismatch"] += 1
                else:
                    # Expected size unknown (e.g. Workspace export or embedded view without size).
                    if item.status == ItemStatus.DONE and (
                        local_size > 0 or item.bytes_downloaded == 0
                    ):
                        if part_exists:
                            try:
                                os.remove(part_path)
                                stats["cleaned_stale_part"] += 1
                            except OSError:
                                pass
                        stats["verified_done"] += 1
                    elif part_exists:
                        self.update_item(
                            item.item_uid,
                            status=ItemStatus.PAUSED,
                            bytes_downloaded=os.path.getsize(part_path),
                        )
                        stats["resumable_part"] += 1
                    elif local_size > 0 and item.status in (
                        ItemStatus.PENDING,
                        ItemStatus.PAUSED,
                        ItemStatus.DOWNLOADING,
                    ):
                        # Keep as pending so downloader probes server size before deciding.
                        pass
            else:
                # Final file does not exist on disk.
                if part_exists:
                    part_size = os.path.getsize(part_path)
                    if item.status in (
                        ItemStatus.QUOTA_EXCEEDED,
                        ItemStatus.ACCESS_DENIED,
                        ItemStatus.NOT_FOUND,
                        ItemStatus.FAILED,
                    ) and part_size == 0:
                        continue
                    if item.status != ItemStatus.PAUSED or item.bytes_downloaded != part_size:
                        self.update_item(
                            item.item_uid,
                            status=ItemStatus.PAUSED,
                            bytes_downloaded=part_size,
                            last_error="",
                        )
                    stats["resumable_part"] += 1
                elif item.status in (ItemStatus.DONE, ItemStatus.DOWNLOADING, ItemStatus.PAUSED):
                    self.update_item(
                        item.item_uid,
                        status=ItemStatus.PENDING,
                        bytes_downloaded=0,
                        clear_etag=True,
                        last_error="Missing on disk — queued to download",
                    )
                    stats["requeued_missing"] += 1

        return stats

    def get_summary(self, root_ids: Optional[list[str]] = None) -> dict[str, int]:
        items = self.get_items(root_ids=root_ids)
        counts: dict[str, int] = {
            "total": len(items),
            "pending": 0,
            "downloading": 0,
            "paused": 0,
            "done": 0,
            "failed": 0,
            "quota_exceeded": 0,
            "access_denied": 0,
            "not_found": 0,
            "skipped": 0,
            "unsupported": 0,
            "bytes_done": 0,
            "bytes_total_known": 0,
            "unknown_size_count": 0,
        }
        for it in items:
            counts[it.status.value] = counts.get(it.status.value, 0) + 1
            if it.status == ItemStatus.DONE:
                counts["bytes_done"] += max(0, it.bytes_downloaded)
            elif it.status in (ItemStatus.DOWNLOADING, ItemStatus.PAUSED):
                counts["bytes_done"] += max(0, it.bytes_downloaded)
            if it.expected_size is not None:
                counts["bytes_total_known"] += max(0, it.expected_size)
            elif it.kind not in (ItemKind.UNSUPPORTED,):
                counts["unknown_size_count"] += 1
        return counts


def find_orphan_part_files(
    dest_dir: str,
    *,
    max_depth: int = 6,
    max_results: int = 200,
) -> list[tuple[str, int]]:
    """Quick bounded scan for unfinished `.gdrive_part` files in `dest_dir`.

    Returns `[(path, size_bytes), ...]`. Works even if the SQLite manifest was deleted
    or a power cut happened before the first checkpoint.
    """
    results: list[tuple[str, int]] = []
    if not dest_dir or not os.path.isdir(to_fs_path(dest_dir)):
        return results
    root_abs = os.path.abspath(dest_dir)
    root_depth = root_abs.rstrip(os.sep).count(os.sep)
    try:
        for cur_dir, subdirs, files in os.walk(to_fs_path(root_abs)):
            depth = cur_dir.rstrip(os.sep).count(os.sep) - root_depth
            if depth >= max_depth:
                subdirs[:] = []
            for fname in files:
                if fname.endswith(PART_SUFFIX):
                    full = os.path.join(cur_dir, fname)
                    try:
                        sz = os.path.getsize(full)
                    except OSError:
                        sz = 0
                    results.append((full, sz))
                    if len(results) >= max_results:
                        return results
    except OSError:
        pass
    return results


def inspect_task_progress(
    dest_dir: str,
    *,
    item_ids: Optional[list[str]] = None,
) -> dict[str, object]:
    """Read-only fast inspection of saved/interrupted progress in `dest_dir`.

    Checks both the SQLite manifest and actual `.gdrive_part` sizes on disk so
    interrupted downloads (power cut / crash / internet drop) report accurate counts.
    """
    info: dict[str, object] = {
        "has_db": False,
        "dest_dir": os.path.abspath(dest_dir) if dest_dir else "",
        "roots": [],
        "by_root": {},
        "total": 0,
        "done": 0,
        "left": 0,
        "failed": 0,
        "downloading": 0,
        "paused": 0,
        "bytes_done": 0,
        "bytes_total_known": 0,
        "part_count": 0,
        "part_bytes": 0,
        "orphan_parts": 0,
        "has_interrupted": False,
        "status": "none",  # "none" | "interrupted" | "in_progress" | "failed" | "complete" | "orphan_parts"
    }
    if not dest_dir or not os.path.isdir(to_fs_path(dest_dir)):
        return info

    if not has_state_db(dest_dir):
        orphans = find_orphan_part_files(dest_dir)
        if orphans:
            info["orphan_parts"] = len(orphans)
            info["part_count"] = len(orphans)
            info["part_bytes"] = sum(sz for _, sz in orphans)
            info["has_interrupted"] = True
            info["status"] = "orphan_parts"
        return info

    filter_set = set(item_ids) if item_ids else None
    store = StateStore(dest_dir)
    try:
        roots = store.get_roots()
        items = store.get_items()
    finally:
        store.close()

    info["has_db"] = True
    items_by_root: dict[str, list[DownloadItem]] = {}
    for it in items:
        items_by_root.setdefault(it.root_id, []).append(it)

    total = done = left = failed = downloading = paused = 0
    bytes_done = bytes_total_known = part_count = part_bytes = 0
    by_root: dict[str, dict[str, object]] = {}
    root_entries: list[dict[str, object]] = []

    for r in roots:
        if filter_set is not None and r.root_id not in filter_set:
            continue
        r_items = items_by_root.get(r.root_id, [])
        r_total = len(r_items)
        r_done = r_left = r_failed = r_dl = r_paused = 0
        r_bytes_done = r_bytes_total = r_parts = r_part_bytes = 0
        for it in r_items:
            st = it.status
            disk_part_sz = 0
            if it.local_rel_path and st != ItemStatus.DONE:
                try:
                    fp = safe_resolve_dest_path(dest_dir, it.local_rel_path)
                    pp = get_part_path(fp)
                    if os.path.isfile(pp):
                        disk_part_sz = os.path.getsize(pp)
                        r_parts += 1
                        r_part_bytes += disk_part_sz
                except (ValueError, OSError):
                    pass
            if st == ItemStatus.DONE:
                r_done += 1
                r_bytes_done += max(0, it.bytes_downloaded)
            elif st == ItemStatus.DOWNLOADING:
                r_left += 1
                r_dl += 1
                r_bytes_done += max(it.bytes_downloaded, disk_part_sz)
            elif st == ItemStatus.PAUSED:
                r_left += 1
                r_paused += 1
                r_bytes_done += max(it.bytes_downloaded, disk_part_sz)
            elif st == ItemStatus.PENDING:
                r_left += 1
                r_bytes_done += disk_part_sz
            elif st in (ItemStatus.FAILED, ItemStatus.QUOTA_EXCEEDED):
                r_failed += 1
                r_bytes_done += max(it.bytes_downloaded, disk_part_sz)
            if it.expected_size is not None:
                r_bytes_total += max(0, it.expected_size)

        r_interrupted = bool(r_dl > 0 or r_parts > 0 or r_paused > 0)
        if r_total == 0:
            r_status = "empty"
        elif r_dl > 0 or r_parts > 0:
            r_status = "interrupted"
        elif r_left > 0:
            r_status = "in_progress"
        elif r_failed > 0:
            r_status = "failed"
        else:
            r_status = "complete"

        entry = {
            "root_id": r.root_id,
            "url": r.url,
            "name": r.name or r.root_id,
            "kind": r.kind.value,
            "total": r_total,
            "done": r_done,
            "left": r_left,
            "failed": r_failed,
            "downloading": r_dl,
            "paused": r_paused,
            "bytes_done": r_bytes_done,
            "bytes_total_known": r_bytes_total,
            "part_count": r_parts,
            "part_bytes": r_part_bytes,
            "has_interrupted": r_interrupted,
            "status": r_status,
        }
        by_root[r.root_id] = entry
        root_entries.append(entry)

        total += r_total
        done += r_done
        left += r_left
        failed += r_failed
        downloading += r_dl
        paused += r_paused
        bytes_done += r_bytes_done
        bytes_total_known += r_bytes_total
        part_count += r_parts
        part_bytes += r_part_bytes

    has_interrupted = bool(downloading > 0 or part_count > 0)
    if downloading > 0 or part_count > 0:
        status = "interrupted"
    elif left > 0:
        status = "in_progress"
    elif failed > 0:
        status = "failed"
    elif total > 0:
        status = "complete"
    else:
        status = "none"

    info.update(
        {
            "roots": root_entries,
            "by_root": by_root,
            "total": total,
            "done": done,
            "left": left,
            "failed": failed,
            "downloading": downloading,
            "paused": paused,
            "bytes_done": bytes_done,
            "bytes_total_known": bytes_total_known,
            "part_count": part_count,
            "part_bytes": part_bytes,
            "has_interrupted": has_interrupted,
            "status": status,
        }
    )
    return info
