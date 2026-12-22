"""Unit tests for gdrive_dl.url_parser."""

import unittest

from gdrive_dl.models import ItemKind
from gdrive_dl.url_parser import parse_drive_url, parse_urls_from_text


class TestUrlParser(unittest.TestCase):
    def test_folder_variants(self):
        cases = [
            "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQrStUv",
            "https://drive.google.com/drive/u/0/folders/1AbCdEfGhIjKlMnOpQrStUv?usp=sharing",
            "https://drive.google.com/drive/u/2/mobile/folders/1AbCdEfGhIjKlMnOpQrStUv?usp=drive_link",
            "https://drive.google.com/embeddedfolderview?id=1AbCdEfGhIjKlMnOpQrStUv#list",
            "drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQrStUv",
        ]
        for url in cases:
            with self.subTest(url=url):
                p = parse_drive_url(url)
                self.assertIsNotNone(p)
                self.assertEqual(p.item_id, "1AbCdEfGhIjKlMnOpQrStUv")
                self.assertEqual(p.kind, ItemKind.FOLDER)

    def test_resource_key_preserved(self):
        p = parse_drive_url(
            "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQrStUv?resourcekey=0-MyKey123&usp=sharing"
        )
        self.assertIsNotNone(p)
        self.assertEqual(p.resource_key, "0-MyKey123")
        self.assertIn("resourcekey=0-MyKey123", p.canonical_url)

    def test_file_and_workspace_urls(self):
        file_p = parse_drive_url("https://drive.google.com/file/d/1FileId1234567890abcd/view?usp=sharing")
        self.assertEqual(file_p.kind, ItemKind.FILE)
        self.assertEqual(file_p.item_id, "1FileId1234567890abcd")

        uc_p = parse_drive_url("https://drive.usercontent.google.com/download?id=1FileId1234567890abcd&export=download")
        self.assertEqual(uc_p.kind, ItemKind.FILE)

        open_p = parse_drive_url("https://drive.google.com/open?id=1OpenId1234567890abcd")
        self.assertEqual(open_p.kind, ItemKind.AUTO)

        doc_p = parse_drive_url("https://docs.google.com/document/d/1DocId1234567890abcde/edit")
        self.assertEqual(doc_p.kind, ItemKind.GOOGLE_DOC)

        sheet_p = parse_drive_url("https://docs.google.com/spreadsheets/d/1SheetId1234567890abc/edit#gid=0")
        self.assertEqual(sheet_p.kind, ItemKind.GOOGLE_SHEET)

        slide_p = parse_drive_url("https://docs.google.com/presentation/d/1SlideId1234567890abc/edit")
        self.assertEqual(slide_p.kind, ItemKind.GOOGLE_SLIDE)

        draw_p = parse_drive_url("https://docs.google.com/drawings/d/1DrawId1234567890abcd/edit")
        self.assertEqual(draw_p.kind, ItemKind.GOOGLE_DRAWING)

        form_p = parse_drive_url("https://docs.google.com/forms/d/e/1FormId1234567890abcd/viewform")
        self.assertEqual(form_p.kind, ItemKind.UNSUPPORTED)

        colab_p = parse_drive_url("https://colab.research.google.com/drive/1ColabId1234567890abc?usp=sharing#scrollTo=x")
        self.assertIsNotNone(colab_p)
        self.assertEqual(colab_p.kind, ItemKind.FILE)
        self.assertEqual(colab_p.item_id, "1ColabId1234567890abc")

        script_p = parse_drive_url("https://script.google.com/d/1ScriptId1234567890abc/edit?usp=drive_web")
        self.assertIsNotNone(script_p)
        self.assertEqual(script_p.kind, ItemKind.UNSUPPORTED)
        self.assertEqual(script_p.canonical_url, "https://script.google.com/d/1ScriptId1234567890abc/edit")

    def test_multi_url_dedup_and_comments(self):
        raw = """
        # My backup links
        https://drive.google.com/open?id=1SameId1234567890abcd
        https://drive.google.com/drive/folders/1SameId1234567890abcd?resourcekey=0-RK
        https://drive.google.com/file/d/1OtherFile1234567890a/view, not-a-url
        https://example.com/unrelated
        """
        parsed, invalid = parse_urls_from_text(raw)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0].kind, ItemKind.FOLDER)
        self.assertEqual(parsed[0].resource_key, "0-RK")
        self.assertEqual(parsed[1].item_id, "1OtherFile1234567890a")
        self.assertEqual(invalid, ["not-a-url", "https://example.com/unrelated"])


if __name__ == "__main__":
    unittest.main()
