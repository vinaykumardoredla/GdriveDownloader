"""Unit tests for gdrive_dl.path_utils."""

import os
import tempfile
import unittest

from gdrive_dl.path_utils import (
    ensure_extension,
    resolve_unique_child_name,
    safe_resolve_dest_path,
    sanitize_name,
)


class TestPathUtils(unittest.TestCase):
    def test_sanitize_illegal_and_trailing(self):
        self.assertEqual(sanitize_name('a<b>c:d"e/f\\g|h?i*j. . '), "a_b_c_d_e_f_g_h_i_j")
        self.assertEqual(sanitize_name("..."), "unnamed_item")
        self.assertEqual(sanitize_name("CON.txt"), "_CON.txt")
        self.assertEqual(sanitize_name("nul"), "_nul")
        self.assertEqual(sanitize_name("com1.pdf"), "_com1.pdf")

    def test_long_filename_truncation_keeps_extension(self):
        long_name = "a" * 260 + ".mp4"
        out = sanitize_name(long_name, max_len=120)
        self.assertLessEqual(len(out), 120)
        self.assertTrue(out.endswith(".mp4"))

    def test_ensure_extension(self):
        self.assertEqual(ensure_extension("Report", "docx"), "Report.docx")
        self.assertEqual(ensure_extension("Report.DOCX", "docx"), "Report.DOCX")
        self.assertEqual(ensure_extension("Budget", ".xlsx"), "Budget.xlsx")

    def test_case_insensitive_collision_resolution(self):
        used: set[str] = set()
        first = resolve_unique_child_name("Report.pdf", "idAAAA1111", used)
        second = resolve_unique_child_name("report.pdf", "idBBBB2222", used)
        third = resolve_unique_child_name("Report.pdf", "idAAAA3333", used)
        self.assertEqual(first, "Report.pdf")
        self.assertNotEqual(first.lower(), second.lower())
        self.assertNotEqual(second.lower(), third.lower())
        self.assertIn("idBBBB", second)
        self.assertTrue(second.endswith(".pdf"))

    def test_safe_resolve_blocks_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = safe_resolve_dest_path(tmp, "sub/file.txt")
            self.assertTrue(p.lower().endswith(os.path.join("sub", "file.txt").lower()))
            # Normalized .. segments are stripped safely inside root.
            p2 = safe_resolve_dest_path(tmp, "../../etc/passwd")
            self.assertTrue(os.path.abspath(p2).startswith(os.path.abspath(tmp)))


if __name__ == "__main__":
    unittest.main()
