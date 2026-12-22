"""Tests for clear, non-premature progress percentages in the desktop UI."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from gui.app import GdriveDownloaderApp


class TestGuiProgress(unittest.TestCase):
    def test_incomplete_finalization_never_displays_one_hundred_percent(self):
        summary = {
            "total": 5,
            "done": 4,
            "bytes_total_known": 115_000,
            "bytes_done": 115_000,
            "unknown_size_count": 0,
        }
        self.assertEqual(GdriveDownloaderApp._overall_percent(summary), 99.0)

    def test_all_saved_displays_one_hundred_percent(self):
        summary = {
            "total": 5,
            "done": 5,
            "bytes_total_known": 115_000,
            "bytes_done": 115_000,
            "unknown_size_count": 0,
        }
        self.assertEqual(GdriveDownloaderApp._overall_percent(summary), 100.0)

    def test_unknown_size_uses_completed_file_count(self):
        summary = {
            "total": 4,
            "done": 1,
            "bytes_total_known": 0,
            "bytes_done": 0,
            "unknown_size_count": 3,
        }
        self.assertEqual(GdriveDownloaderApp._overall_percent(summary), 25.0)

    def test_empty_url_input_clears_displayed_file_list_when_idle(self):
        app = GdriveDownloaderApp.__new__(GdriveDownloaderApp)
        app.engine = SimpleNamespace(is_running=False)
        app._get_url_text = Mock(return_value="")
        app._cancel_net_retry = Mock()
        app._clear_displayed_files = Mock()
        app._update_url_badge = Mock()
        app._refresh_smart_detection = Mock()
        app._update_buttons = Mock()
        app._schedule_access_check = Mock()

        app._on_url_changed()

        app._clear_displayed_files.assert_called_once_with()

    def test_clearing_displayed_files_resets_list_and_preview_state(self):
        app = GdriveDownloaderApp.__new__(GdriveDownloaderApp)
        app._items_list = [object()]
        app._items_by_uid = {"file-1": object()}
        app._summary = {"total": 1}
        app._preview_ready_key = ("destination", ("url",))
        app._preview_pending_key = ("destination", ("url",))
        app._pending_progress = {"item_uid": "file-1"}
        app._refresh_tree = Mock()
        app._set_progress_summary = Mock()

        app._clear_displayed_files()

        self.assertEqual(app._items_list, [])
        self.assertEqual(app._items_by_uid, {})
        self.assertEqual(app._summary, {})
        self.assertIsNone(app._preview_ready_key)
        self.assertIsNone(app._preview_pending_key)
        self.assertIsNone(app._pending_progress)
        app._refresh_tree.assert_called_once_with()
        app._set_progress_summary.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
