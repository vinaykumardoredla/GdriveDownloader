"""Tests for clear, non-premature progress percentages in the desktop UI."""

import unittest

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


if __name__ == "__main__":
    unittest.main()
