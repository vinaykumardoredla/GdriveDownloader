"""Unit tests for gdrive_dl.state_store reconciliation."""

import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from gdrive_dl.models import ConflictPolicy, DownloadItem, ItemKind, ItemStatus
from gdrive_dl.path_utils import get_part_path
from gdrive_dl.state_store import (
    StateStore,
    get_legacy_state_db_path,
    get_state_db_path,
)


class TestStateStore(unittest.TestCase):
    def setUp(self):
        self.data_tmp = tempfile.TemporaryDirectory()
        self.data_patch = patch(
            "gdrive_dl.state_store.get_data_dir", return_value=self.data_tmp.name
        )
        self.data_patch.start()

    def tearDown(self):
        self.data_patch.stop()
        self.data_tmp.cleanup()

    def test_manifest_is_stored_outside_destination_and_legacy_state_migrates(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy_path = get_legacy_state_db_path(tmp)
            conn = sqlite3.connect(legacy_path)
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO meta(key, value) VALUES('legacy', 'preserved')")
            conn.commit()
            conn.close()

            store = StateStore(tmp)
            try:
                self.assertEqual(store.get_meta("legacy"), "preserved")
                self.assertEqual(store.db_path, get_state_db_path(tmp))
                self.assertFalse(os.path.exists(legacy_path))
                self.assertFalse(os.path.exists(os.path.join(tmp, ".gdrive_dl_state.sqlite-wal")))
                self.assertFalse(os.path.exists(os.path.join(tmp, ".gdrive_dl_state.sqlite-shm")))
            finally:
                store.close()

    def test_reconcile_done_missing_mismatch_and_part(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(tmp)
            try:
                it_done = store.upsert_discovered_item(
                    DownloadItem(
                        item_uid="r:p:1",
                        root_id="r",
                        item_id="1",
                        parent_id="p",
                        name="ok.bin",
                        kind=ItemKind.FILE,
                        expected_size=5,
                        local_rel_path="folder/ok.bin",
                        status=ItemStatus.PENDING,
                    )
                )
                it_missing = store.upsert_discovered_item(
                    DownloadItem(
                        item_uid="r:p:2",
                        root_id="r",
                        item_id="2",
                        parent_id="p",
                        name="gone.bin",
                        kind=ItemKind.FILE,
                        expected_size=10,
                        local_rel_path="folder/gone.bin",
                        status=ItemStatus.DONE,
                        bytes_downloaded=10,
                    )
                )
                it_mismatch = store.upsert_discovered_item(
                    DownloadItem(
                        item_uid="r:p:3",
                        root_id="r",
                        item_id="3",
                        parent_id="p",
                        name="bad.bin",
                        kind=ItemKind.FILE,
                        expected_size=100,
                        local_rel_path="folder/bad.bin",
                        status=ItemStatus.DONE,
                        bytes_downloaded=100,
                    )
                )
                it_part = store.upsert_discovered_item(
                    DownloadItem(
                        item_uid="r:p:4",
                        root_id="r",
                        item_id="4",
                        parent_id="p",
                        name="part.bin",
                        kind=ItemKind.FILE,
                        expected_size=100,
                        local_rel_path="folder/part.bin",
                        status=ItemStatus.DOWNLOADING,
                        bytes_downloaded=10,
                    )
                )

                fdir = os.path.join(tmp, "folder")
                os.makedirs(fdir)
                # ok.bin matches expected size 5 (+ stale part file to clean up)
                ok_path = os.path.join(fdir, "ok.bin")
                with open(ok_path, "wb") as fh:
                    fh.write(b"12345")
                with open(get_part_path(ok_path), "wb") as fh:
                    fh.write(b"12")
                # bad.bin has wrong size
                with open(os.path.join(fdir, "bad.bin"), "wb") as fh:
                    fh.write(b"short")
                # part.bin has 25 bytes partial
                with open(get_part_path(os.path.join(fdir, "part.bin")), "wb") as fh:
                    fh.write(b"x" * 25)

                it_quota_zero_part = store.upsert_discovered_item(
                    DownloadItem(
                        item_uid="r:p:5",
                        root_id="r",
                        item_id="5",
                        parent_id="p",
                        name="quota.bin",
                        kind=ItemKind.FILE,
                        expected_size=50,
                        local_rel_path="folder/quota.bin",
                        status=ItemStatus.QUOTA_EXCEEDED,
                        bytes_downloaded=0,
                    )
                )
                with open(get_part_path(os.path.join(fdir, "quota.bin")), "wb"):
                    pass

                stats = store.reconcile_with_filesystem(ConflictPolicy.SMART_RESUME)
                self.assertEqual(stats["verified_done"], 1)
                self.assertEqual(stats["cleaned_stale_part"], 1)
                self.assertEqual(stats["requeued_missing"], 1)
                self.assertEqual(stats["requeued_mismatch"], 1)
                self.assertEqual(stats["resumable_part"], 1)

                self.assertEqual(store.get_item(it_done.item_uid).status, ItemStatus.DONE)
                self.assertFalse(os.path.exists(get_part_path(ok_path)))
                self.assertEqual(store.get_item(it_missing.item_uid).status, ItemStatus.PENDING)
                self.assertEqual(store.get_item(it_mismatch.item_uid).status, ItemStatus.PENDING)
                part_after = store.get_item(it_part.item_uid)
                self.assertEqual(part_after.status, ItemStatus.PAUSED)
                self.assertEqual(part_after.bytes_downloaded, 25)
                # Zero-byte leftover part should NOT clear quota status.
                self.assertEqual(
                    store.get_item(it_quota_zero_part.item_uid).status,
                    ItemStatus.QUOTA_EXCEEDED,
                )
            finally:
                store.close()

    def test_legacy_saved_url_shortcut_is_counted_as_completed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(tmp)
            item = store.upsert_discovered_item(
                DownloadItem(
                    item_uid="root:parent:legacy-link",
                    root_id="root",
                    item_id="legacy-link",
                    parent_id="parent",
                    name="Project Site",
                    kind=ItemKind.UNSUPPORTED,
                    local_rel_path="Project Site.url",
                    status=ItemStatus.UNSUPPORTED,
                    last_error="Saved .url link shortcut (unsupported Google app type)",
                )
            )
            shortcut_path = os.path.join(tmp, item.local_rel_path)
            with open(shortcut_path, "wb") as fh:
                fh.write(b"[InternetShortcut]\\r\\nURL=https://example.test/\\r\\n")
            store.close()

            store = StateStore(tmp)
            try:
                saved = store.get_item(item.item_uid)
                self.assertEqual(saved.status, ItemStatus.DONE)
                self.assertEqual(saved.expected_size, os.path.getsize(shortcut_path))
                summary = store.get_summary()
                self.assertEqual(summary["done"], 1)
                self.assertEqual(summary["unsupported"], 0)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
