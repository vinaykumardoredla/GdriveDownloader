"""Unit tests for gdrive_dl.drive_client parsers, classifiers, and public-access checks."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
import unittest
from urllib.parse import parse_qs, urlparse

from gdrive_dl.drive_client import (
    DriveClient,
    classify_html_page,
    extract_confirm_request,
    parse_content_disposition_filename,
    parse_content_range,
    parse_drive_ivd,
    parse_embedded_folder_view,
)
from gdrive_dl.models import ItemKind


class TestDriveClientParsers(unittest.TestCase):
    def test_content_disposition_utf8_and_basic(self):
        self.assertEqual(
            parse_content_disposition_filename("attachment; filename*=UTF-8''my%20video%20%E2%9C%93.mp4"),
            "my video ✓.mp4",
        )
        self.assertEqual(
            parse_content_disposition_filename('attachment; filename="report.pdf"'),
            "report.pdf",
        )

    def test_content_range(self):
        self.assertEqual(parse_content_range("bytes 100-199/500"), (100, 199, 500))
        self.assertEqual(parse_content_range("bytes */500"), (None, None, 500))
        self.assertEqual(parse_content_range("bytes 0-9/*"), (0, 9, None))

    def test_classify_html_pages(self):
        self.assertEqual(
            classify_html_page("Sorry, too many users have viewed or downloaded this file recently."),
            "quota",
        )
        self.assertEqual(
            classify_html_page("<html><body>You need access to view this folder</body></html>"),
            "access_denied",
        )
        self.assertEqual(
            classify_html_page("<html></html>", "https://accounts.google.com/ServiceLogin?continue=x"),
            "access_denied",
        )
        self.assertEqual(
            classify_html_page("Our systems have detected unusual traffic from your computer network."),
            "captcha",
        )
        confirm_html = (
            '<form id="download-form" action="https://drive.usercontent.google.com/download" method="get">'
            '<input type="hidden" name="id" value="abc1234567890">'
            '<input type="hidden" name="export" value="download">'
            '<input type="hidden" name="confirm" value="t">'
            '<input type="hidden" name="uuid" value="uuid-999">'
            "</form>"
        )
        self.assertEqual(classify_html_page(confirm_html), "confirm")
        url, params = extract_confirm_request(confirm_html, "https://drive.usercontent.google.com/download")
        self.assertEqual(url, "https://drive.usercontent.google.com/download")
        self.assertEqual(params["confirm"], "t")
        self.assertEqual(params["uuid"], "uuid-999")

    def test_parse_embedded_folder_view_and_empty(self):
        html = """
        <html><head><title>Course Pack - Google Drive</title></head><body>
        <div class="flip-entries">
          <div class="flip-entry" id="entry-1FolderSub1234567890">
            <a href="https://drive.google.com/drive/folders/1FolderSub1234567890?resourcekey=0-SubRK">
              <div class="flip-entry-title">Week 1</div>
            </a>
          </div>
          <div class="flip-entry" id="entry-1DocFileId1234567890">
            <a href="https://docs.google.com/document/d/1DocFileId1234567890/edit">
              <div class="flip-entry-title">Syllabus</div>
            </a>
          </div>
          <div class="flip-entry" id="entry-1BinFileId1234567890">
            <a href="https://drive.google.com/file/d/1BinFileId1234567890/view">
              <div class="flip-entry-title">Lecture: 01?.mp4</div>
            </a>
          </div>
        </div></body></html>
        """
        title, entries, recognized = parse_embedded_folder_view(html, "1RootFolder1234567890")
        self.assertTrue(recognized)
        self.assertEqual(title, "Course Pack")
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0].kind, ItemKind.FOLDER)
        self.assertEqual(entries[0].resource_key, "0-SubRK")
        self.assertEqual(entries[1].kind, ItemKind.GOOGLE_DOC)
        self.assertEqual(entries[2].kind, ItemKind.FILE)
        self.assertEqual(entries[2].name, "Lecture: 01?.mp4")

        empty_html = '<html><head><title>Empty - Google Drive</title></head><body><div class="flip-entries"></div></body></html>'
        t2, e2, r2 = parse_embedded_folder_view(empty_html, "1RootFolder1234567890")
        self.assertTrue(r2)
        self.assertEqual(t2, "Empty")
        self.assertEqual(e2, [])

    def test_parse_drive_ivd(self):
        payload = [
            [
                ["1IvdFileId1234567890", None, "archive.zip", "application/zip", None, None, None, None, None, None, None, None, None, "1048576"],
                ["1IvdFolder1234567890", None, "Assets", "application/vnd.google-apps.folder"],
            ]
        ]
        encoded = json.dumps(payload).replace('"', r"\x22").replace("[", r"\x5b").replace("]", r"\x5d")
        html = f"<html><head><title>IVD Folder - Google Drive</title></head><script>window['_DRIVE_ivd'] = '{encoded}';</script></html>"
        title, entries = parse_drive_ivd(html)
        self.assertEqual(title, "IVD Folder")
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].size, 1048576)
        self.assertEqual(entries[0].kind, ItemKind.FILE)
        self.assertEqual(entries[1].kind, ItemKind.FOLDER)
        self.assertIsNone(entries[1].size)

    def test_icon_hint_does_not_misclassify_format_or_formula_files(self):
        from bs4 import BeautifulSoup
        from gdrive_dl.drive_client import _kind_from_icon_hint, _kind_from_mime

        soup_fmt = BeautifulSoup('<div class="flip-entry"><img src="/icons/format_file.png" alt="information sheet"></div>', "html.parser")
        self.assertIsNone(_kind_from_icon_hint(soup_fmt.find("div")))

        soup_form = BeautifulSoup('<div class="flip-entry"><img src="/icons/icon_1_form_list16.png" alt="Google Form"></div>', "html.parser")
        self.assertEqual(_kind_from_icon_hint(soup_form.find("div")), ItemKind.UNSUPPORTED)

        soup_script = BeautifulSoup(
            '<div class="flip-entry"><img src="https://drive-thirdparty.googleusercontent.com/128/type/application/vnd.google-apps.script" alt="Script"></div>',
            "html.parser",
        )
        self.assertEqual(_kind_from_icon_hint(soup_script.find("div")), ItemKind.UNSUPPORTED)

        for mime in (
            "application/octet-stream",
            "application/x-7z-compressed",
            "application/vnd.google.colaboratory",
            "application/x-blender",
            "model/gltf-binary",
            "",
        ):
            with self.subTest(mime=mime):
                self.assertEqual(_kind_from_mime(mime), ItemKind.FILE)


class TestCheckLinkAccess(unittest.TestCase):
    def setUp(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send(self, code: int, body: bytes, content_type: str = "text/html; charset=utf-8"):
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                if parsed.path == "/embeddedfolderview":
                    fid = qs.get("id", [""])[0]
                    if fid == "1PublicFolder123456":
                        self._send(200, b'<html><title>Public - Google Drive</title><div class="flip-entries"></div></html>')
                    elif fid == "1Locked403Folder123":
                        self._send(403, b"<html><body>Forbidden</body></html>")
                    elif fid == "1LockedHtmlFolder12":
                        self._send(200, b"<html><body>You need access to view this folder.</body></html>")
                    elif fid == "1CaptchaFolder12345":
                        self._send(200, b"<html><body>Our systems have detected unusual traffic.</body></html>")
                    elif fid == "1RateLimitFolder123":
                        self._send(429, b"<html><body>Too Many Requests</body></html>")
                    else:
                        self._send(404, b"<html><body>Not Found</body></html>")
                    return
                if parsed.path == "/file/d/1PublicFile12345678/view":
                    self._send(200, b"<html><title>report.pdf - Google Drive</title></html>")
                    return
                if parsed.path == "/file/d/1PrivateFile1234567/view":
                    self._send(200, b"<html><body>Request access to view this file.</body></html>")
                    return
                if parsed.path == "/file/d/1MissingFile1234567/view":
                    self._send(404, b"<html><body>Not Found</body></html>")
                    return
                self._send(404, b"<html><body>Not Found</body></html>")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.client = DriveClient(
            drive_base_url=self.base_url,
            docs_base_url=self.base_url,
            usercontent_base_url=self.base_url,
            timeout_s=10,
        )

    def tearDown(self):
        self.client.session.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def test_folder_states(self):
        st, _ = self.client.check_link_access("1PublicFolder123456", hint_kind=ItemKind.FOLDER)
        self.assertEqual(st, "public")
        st, _ = self.client.check_link_access("1Locked403Folder123", hint_kind=ItemKind.FOLDER)
        self.assertEqual(st, "locked")
        st, _ = self.client.check_link_access("1LockedHtmlFolder12", hint_kind=ItemKind.FOLDER)
        self.assertEqual(st, "locked")
        st, _ = self.client.check_link_access("1MissingFolder12345", hint_kind=ItemKind.FOLDER)
        self.assertEqual(st, "not_found")
        st, _ = self.client.check_link_access("1CaptchaFolder12345", hint_kind=ItemKind.FOLDER)
        self.assertEqual(st, "unknown")
        st, _ = self.client.check_link_access("1RateLimitFolder123", hint_kind=ItemKind.FOLDER)
        self.assertEqual(st, "unknown")

    def test_file_states(self):
        st, _ = self.client.check_link_access("1PublicFile12345678", hint_kind=ItemKind.FILE)
        self.assertEqual(st, "public")
        st, _ = self.client.check_link_access("1PrivateFile1234567", hint_kind=ItemKind.FILE)
        self.assertEqual(st, "locked")
        st, _ = self.client.check_link_access("1MissingFile1234567", hint_kind=ItemKind.FILE)
        self.assertEqual(st, "not_found")

    def test_unreachable_server_returns_unknown_not_locked(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
        sock.close()
        dead_client = DriveClient(
            drive_base_url=f"http://127.0.0.1:{dead_port}",
            docs_base_url=f"http://127.0.0.1:{dead_port}",
            usercontent_base_url=f"http://127.0.0.1:{dead_port}",
            timeout_s=10,
        )
        try:
            st, _ = dead_client.check_link_access("1AnyFolder123456789", hint_kind=ItemKind.FOLDER)
            self.assertEqual(st, "unknown")
            st2, _ = dead_client.check_link_access("1AnyFile12345678901", hint_kind=ItemKind.FILE)
            self.assertEqual(st2, "unknown")
        finally:
            dead_client.session.close()


if __name__ == "__main__":
    unittest.main()
