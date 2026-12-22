"""Tests for smart task detection, interrupted-download inspection, and orphan part files."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gdrive_dl.models import (
    AppSettings,
    ConflictPolicy,
    DownloadItem,
    ItemKind,
    ItemStatus,
    RootRecord,
    load_settings,
    save_settings,
)
from gdrive_dl.path_utils import get_part_path
from gdrive_dl.state_store import (
    StateStore,
    find_orphan_part_files,
    inspect_task_progress,
)


class TestSmartTaskInspection(unittest.TestCase):
    def setUp(self):
        self.data_tmp = tempfile.TemporaryDirectory()
        self.data_patch = patch(
            "gdrive_dl.state_store.get_data_dir", return_value=self.data_tmp.name
        )
        self.data_patch.start()

    def tearDown(self):
        self.data_patch.stop()
        self.data_tmp.cleanup()

    def test_empty_folder_reports_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            info = inspect_task_progress(tmp)
            self.assertFalse(info["has_db"])
            self.assertFalse(info["has_interrupted"])
            self.assertEqual(info["status"], "none")
            self.assertEqual(info["total"], 0)

    def test_detects_orphan_part_files_without_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub = os.path.join(tmp, "FolderA")
            os.makedirs(sub)
            p = get_part_path(os.path.join(sub, "movie.mp4"))
            with open(p, "wb") as fh:
                fh.write(b"X" * 4096)

            found = find_orphan_part_files(tmp)
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0][1], 4096)

            info = inspect_task_progress(tmp)
            self.assertFalse(info["has_db"])
            self.assertTrue(info["has_interrupted"])
            self.assertEqual(info["status"], "orphan_parts")
            self.assertEqual(info["orphan_parts"], 1)
            self.assertEqual(info["part_bytes"], 4096)

    def test_power_cut_per_root_progress_uses_actual_part_bytes_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(tmp)
            try:
                store.upsert_root(
                    RootRecord(
                        root_id="rootA",
                        url="https://drive.google.com/drive/folders/rootA1234567890",
                        kind=ItemKind.FOLDER,
                        name="Course Pack",
                    )
                )
                store.upsert_root(
                    RootRecord(
                        root_id="rootB",
                        url="https://drive.google.com/drive/folders/rootB1234567890",
                        kind=ItemKind.FOLDER,
                        name="Done Pack",
                    )
                )
                store.upsert_discovered_item(
                    DownloadItem(
                        item_uid="a1",
                        root_id="rootA",
                        item_id="fa1",
                        parent_id="ROOT",
                        name="done.bin",
                        kind=ItemKind.FILE,
                        expected_size=1000,
                        local_rel_path="Course Pack/done.bin",
                        status=ItemStatus.DONE,
                        bytes_downloaded=1000,
                    )
                )
                # Simulate sudden power cut while 'video.mp4' was still 'downloading'
                # and disk has MORE bytes than last SQLite checkpoint!
                store.upsert_discovered_item(
                    DownloadItem(
                        item_uid="a2",
                        root_id="rootA",
                        item_id="fa2",
                        parent_id="ROOT",
                        name="video.mp4",
                        kind=ItemKind.FILE,
                        expected_size=10000,
                        local_rel_path="Course Pack/video.mp4",
                        status=ItemStatus.DOWNLOADING,
                        bytes_downloaded=2000,
                    )
                )
                vid_final = os.path.join(tmp, "Course Pack", "video.mp4")
                os.makedirs(os.path.dirname(vid_final), exist_ok=True)
                with open(get_part_path(vid_final), "wb") as fh:
                    fh.write(b"V" * 6500)

                store.upsert_discovered_item(
                    DownloadItem(
                        item_uid="b1",
                        root_id="rootB",
                        item_id="fb1",
                        parent_id="ROOT",
                        name="notes.pdf",
                        kind=ItemKind.FILE,
                        expected_size=500,
                        local_rel_path="Done Pack/notes.pdf",
                        status=ItemStatus.DONE,
                        bytes_downloaded=500,
                    )
                )
            finally:
                store.close()

            info = inspect_task_progress(tmp)
            self.assertTrue(info["has_db"])
            self.assertTrue(info["has_interrupted"])
            self.assertEqual(info["status"], "interrupted")
            self.assertEqual(info["total"], 3)
            self.assertEqual(info["done"], 2)
            self.assertEqual(info["left"], 1)
            self.assertEqual(info["downloading"], 1)
            self.assertEqual(info["part_count"], 1)
            self.assertEqual(info["part_bytes"], 6500)
            # Uses actual disk part bytes (6500) rather than stale SQLite checkpoint (2000)!
            self.assertEqual(info["bytes_done"], 1000 + 6500 + 500)

            by_root = info["by_root"]
            self.assertEqual(by_root["rootA"]["status"], "interrupted")
            self.assertEqual(by_root["rootA"]["bytes_done"], 7500)
            self.assertEqual(by_root["rootB"]["status"], "complete")

            # Filtering by root_id works cleanly.
            only_b = inspect_task_progress(tmp, item_ids=["rootB"])
            self.assertEqual(only_b["status"], "complete")
            self.assertFalse(only_b["has_interrupted"])

    def test_recent_tasks_normalization(self):
        s = AppSettings(recent_tasks={f"r{i}": f"D:\\Dir{i}" for i in range(50)}).normalized()
        self.assertEqual(len(s.recent_tasks), 40)

    def test_legacy_preferences_are_ignored_and_removed_on_save(self):
        removed_keys = (
            "auto_resume_on_launch",
            "auto_resume_on_reconnect",
            "save_url_shortcuts_for_unsupported",
            "shortcut_prompt_dismissed",
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(
                json.dumps({
                    "theme_mode": "dark",
                    "auto_resume_on_launch": True,
                    "auto_resume_on_reconnect": False,
                    "save_url_shortcuts_for_unsupported": False,
                    "shortcut_prompt_dismissed": False,
                }),
                encoding="utf-8",
            )

            settings = load_settings(path)
            self.assertEqual(settings.theme_mode, "dark")
            self.assertFalse(any(hasattr(settings, key) for key in removed_keys))
            save_settings(settings, path)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(all(key not in saved for key in removed_keys))

    def test_legacy_conflict_preferences_normalize_to_smart_resume(self):
        for policy in (ConflictPolicy.SKIP_EXISTING, ConflictPolicy.OVERWRITE):
            with self.subTest(policy=policy.value):
                settings = AppSettings(conflict_policy=policy.value).normalized()
                self.assertEqual(settings.conflict_policy, ConflictPolicy.SMART_RESUME.value)


if __name__ == "__main__":
    unittest.main()
