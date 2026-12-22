"""End-to-end integration tests against a local mock Google Drive HTTP server."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import queue
import re
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from gdrive_dl.drive_client import DriveClient
from gdrive_dl.engine import (
    DownloadEngine,
    LEGACY_LOCK_FILENAME,
    LOCK_FILENAME,
    clear_session,
    export_report,
)
from gdrive_dl.models import AppSettings, EngineEvent, ItemStatus
from gdrive_dl.path_utils import get_part_path
from gdrive_dl.state_store import StateStore, get_state_db_path, get_state_dir
from gdrive_dl.url_parser import parse_urls_from_text


def _build_mock_server():
    """Create a stateful mock Google Drive server simulating real edge cases."""
    state = {
        "base_url": "",
        "rate_limit_hits": {},
        "confirm_required": {"1LargeFile1234567890"},
        "quota_files": {"1QuotaFile1234567890"},
        "private_files": {"1PrivateFile12345678"},
        "private_folders": {"1PrivateFolder123456"},
        "drop_once": {"1DropFile12345678900"},
        "dropped_already": set(),
        "download_requests": {},
        "range_headers_seen": {},
        "files": {},
        "folders": {},
    }

    # Populate binary files
    state["files"]["1SmallFile1234567890"] = {
        "name": "hello.txt",
        "data": b"Hello Google Drive!",
        "mime": "text/plain",
    }
    large_data = (b"0123456789ABCDEF" * 16384)  # 256 KB
    state["files"]["1LargeFile1234567890"] = {
        "name": "big:video?.bin",
        "data": large_data,
        "mime": "application/octet-stream",
    }
    drop_data = (b"ABCDEFGHIJKLMNOP" * 16384)  # 256 KB
    state["files"]["1DropFile12345678900"] = {
        "name": "resumable.bin",
        "data": drop_data,
        "mime": "application/octet-stream",
    }
    dup_data = b"DUPLICATE_CONTENT_A" * 100
    state["files"]["1DupFileA12345678901"] = {
        "name": "same.dat",
        "data": dup_data,
        "mime": "application/octet-stream",
    }
    state["files"]["1DupFileB12345678902"] = {
        "name": "same.dat",
        "data": b"DIFFERENT_CONTENT_B" * 100,
        "mime": "application/octet-stream",
    }
    # 429 retry file
    state["files"]["1RateFile12345678901"] = {
        "name": "retry_me.txt",
        "data": b"Recovered after 429!",
        "mime": "text/plain",
    }
    # Real .html file served as attachment
    state["files"]["1HtmlFile12345678901"] = {
        "name": "notes.html",
        "data": b"<html><body><h1>My real note</h1></body></html>",
        "mime": "text/html",
    }
    # 60 small files to verify >50-file folder listing!
    many_entries = []
    for i in range(60):
        fid = f"1ManyFile{i:010d}X"
        state["files"][fid] = {
            "name": f"part_{i:02d}.txt",
            "data": f"chunk-{i:02d}".encode("utf-8"),
            "mime": "text/plain",
        }
        many_entries.append((fid, f"part_{i:02d}.txt", "file"))

    # Folder structure:
    # ROOT_FOLDER -> small, large, drop, quota, private, dupA, dupB, rate429, real html, doc, form, SubFolder, EmptyFolder, ManyFolder
    # SubFolder -> cyclic link back to ROOT_FOLDER + shortcut/copy to small file (via same id)
    state["folders"]["1RootFolder123456789"] = {
        "title": "My: Backup/Pack",
        "entries": [
            ("1SmallFile1234567890", "hello.txt", "file"),
            ("1LargeFile1234567890", "big:video?.bin", "file"),
            ("1DropFile12345678900", "resumable.bin", "file"),
            ("1QuotaFile1234567890", "popular.zip", "file"),
            ("1PrivateFile12345678", "secret.pdf", "file"),
            ("1DupFileA12345678901", "same.dat", "file"),
            ("1DupFileB12345678902", "same.dat", "file"),
            ("1RateFile12345678901", "retry_me.txt", "file"),
            ("1HtmlFile12345678901", "notes.html", "file"),
            ("1DocFileId1234567890", "Project Plan", "doc"),
            ("1FormFileId123456789", "Survey Form", "form"),
            ("1SubFolder1234567890", "Subdir", "folder"),
            ("1EmptyFolder12345678", "Empty", "folder"),
            ("1ManyFolder123456789", "SixtyFiles", "folder"),
        ],
    }
    state["folders"]["1SubFolder1234567890"] = {
        "title": "Subdir",
        "entries": [
            ("1RootFolder123456789", "CycleBack", "folder"),
            ("1SmallFile1234567890", "hello_copy.txt", "file"),
        ],
    }
    state["folders"]["1EmptyFolder12345678"] = {"title": "Empty", "entries": []}
    state["folders"]["1ManyFolder123456789"] = {"title": "SixtyFiles", "entries": many_entries}

    # Small public folder reused by resume, lock, and mixed-access tests
    state["folders"]["1PairFolder123456789"] = {
        "title": "Sample Pair",
        "entries": [
            ("1SmallFile1234567890", "hello.txt", "file"),
            ("1LargeFile1234567890", "big:video?.bin", "file"),
            ("1EmptyFolder12345678", "Empty", "folder"),
        ],
    }

    def _render_embedded(folder_id: str) -> bytes:
        info = state["folders"][folder_id]
        base = state["base_url"]
        parts = [
            f"<html><head><title>{info['title']} - Google Drive</title></head><body>",
            '<div class="flip-entries">',
        ]
        for eid, ename, ekind in info["entries"]:
            if ekind == "folder":
                href = f"https://drive.google.com/drive/folders/{eid}"
            elif ekind == "doc":
                href = f"https://docs.google.com/document/d/{eid}/edit"
            elif ekind == "form":
                href = f"https://docs.google.com/forms/d/{eid}/viewform"
            else:
                href = f"https://drive.google.com/file/d/{eid}/view"
            parts.append(
                f'<div class="flip-entry" id="entry-{eid}">'
                f'<a href="{href}"><div class="flip-entry-title">{ename}</div></a></div>'
            )
        parts.append("</div></body></html>")
        return "\n".join(parts).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            path = parsed.path

            # Embedded folder view
            if path == "/embeddedfolderview":
                fid = qs.get("id", [""])[0]
                if fid in state["private_folders"]:
                    body = b"<html><body>You need access to view this folder.</body></html>"
                    self.send_response(403)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if fid not in state["folders"]:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = _render_embedded(fid)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            # Standard folder page (_DRIVE_ivd enrichment)
            if path.startswith("/drive/folders/"):
                fid = path.rsplit("/", 1)[-1]
                if fid in state["private_folders"]:
                    body = b"<html><body>You need access to view this folder.</body></html>"
                    self.send_response(403)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if fid not in state["folders"]:
                    self.send_response(404)
                    self.end_headers()
                    return
                rows = []
                for eid, ename, ekind in state["folders"][fid]["entries"][:50]:
                    if ekind == "file" and eid in state["files"]:
                        sz = str(len(state["files"][eid]["data"]))
                        rows.append([eid, None, ename, state["files"][eid]["mime"], None, None, None, None, None, None, None, None, None, sz])
                    elif ekind == "folder":
                        rows.append([eid, None, ename, "application/vnd.google-apps.folder"])
                encoded = json.dumps([rows]).replace('"', r"\x22").replace("[", r"\x5b").replace("]", r"\x5d")
                body = f"<html><head><title>{state['folders'][fid]['title']} - Google Drive</title></head><script>window['_DRIVE_ivd'] = '{encoded}';</script></html>".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            # Workspace export (Google Doc)
            m_doc = re.match(r"^/document/d/([^/]+)/export$", path)
            if m_doc:
                fmt = qs.get("format", ["docx"])[0]
                body = f"Exported Google Doc in {fmt}".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
                self.send_header("Content-Disposition", f'attachment; filename="Project Plan.{fmt}"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            # Probe /file/d/<id>/view
            m_view = re.match(r"^/file/d/([^/]+)/view$", path)
            if m_view:
                fid = m_view.group(1)
                if fid in state["private_files"]:
                    body = b"<html><body>You need access to view this file.</body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if fid in state["files"]:
                    name = state["files"][fid]["name"]
                    body = f"<html><head><title>{name} - Google Drive</title></head></html>".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()
                return

            # Binary download endpoint
            if path in ("/download", "/uc"):
                fid = qs.get("id", [""])[0]
                state["download_requests"][fid] = state["download_requests"].get(fid, 0) + 1

                if fid in state["quota_files"]:
                    body = b"<html><body>Too many users have viewed or downloaded this file recently.</body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if fid in state["private_files"]:
                    body = b"<html><body>You need access to view this file.</body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if fid == "1RateFile12345678901":
                    hits = state["rate_limit_hits"].get(fid, 0)
                    state["rate_limit_hits"][fid] = hits + 1
                    if hits == 0:
                        self.send_response(429)
                        self.send_header("Retry-After", "0")
                        self.end_headers()
                        return

                if fid not in state["files"]:
                    self.send_response(404)
                    self.end_headers()
                    return

                # Large file confirm page
                if fid in state["confirm_required"] and qs.get("confirm", [""])[0] != "t":
                    body = (
                        f'<html><body><form id="download-form" action="{state["base_url"]}/download" method="get">'
                        f'<input type="hidden" name="id" value="{fid}">'
                        '<input type="hidden" name="export" value="download">'
                        '<input type="hidden" name="confirm" value="t">'
                        '<input type="hidden" name="uuid" value="mock-uuid-123">'
                        "</form></body></html>"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                finfo = state["files"][fid]
                data = finfo["data"]
                total = len(data)
                rng = self.headers.get("Range")
                if rng:
                    state["range_headers_seen"][fid] = rng
                    m = re.match(r"bytes=(\d+)-", rng)
                    if m:
                        start = int(m.group(1))
                        if start >= total:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{total}")
                            self.end_headers()
                            return
                        slice_bytes = data[start:]
                        self.send_response(206)
                        self.send_header("Content-Type", finfo["mime"])
                        self.send_header("Content-Disposition", f'attachment; filename="{finfo["name"]}"')
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{total - 1}/{total}")
                        self.send_header("Content-Length", str(len(slice_bytes)))
                        self.send_header("ETag", '"mock-etag-v1"')
                        self.end_headers()
                        self.wfile.write(slice_bytes)
                        return

                # Simulate mid-stream connection drop once on resumable file
                if fid in state["drop_once"] and fid not in state["dropped_already"]:
                    state["dropped_already"].add(fid)
                    half = total // 2
                    self.send_response(200)
                    self.send_header("Content-Type", finfo["mime"])
                    self.send_header("Content-Disposition", f'attachment; filename="{finfo["name"]}"')
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(total))
                    self.send_header("ETag", '"mock-etag-v1"')
                    self.end_headers()
                    self.wfile.write(data[:half])
                    self.wfile.flush()
                    # Drop abruptly without sending remaining bytes!
                    return

                self.send_response(200)
                self.send_header("Content-Type", finfo["mime"])
                self.send_header("Content-Disposition", f'attachment; filename="{finfo["name"]}"')
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(total))
                self.send_header("ETag", '"mock-etag-v1"')
                self.end_headers()
                self.wfile.write(data)
                return

            self.send_response(404)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    state["base_url"] = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, state


class TestDownloaderEngineE2E(unittest.TestCase):
    def setUp(self):
        self.server, self.state = _build_mock_server()
        self.base = self.state["base_url"]
        self.tmp = tempfile.TemporaryDirectory()
        self.dest = self.tmp.name
        self.data_tmp = tempfile.TemporaryDirectory()
        self.data_patch = patch(
            "gdrive_dl.state_store.get_data_dir", return_value=self.data_tmp.name
        )
        self.data_patch.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.data_patch.stop()
        self.tmp.cleanup()
        self.data_tmp.cleanup()

    def _make_engine(self):
        ev_q: "queue.Queue[EngineEvent]" = queue.Queue()

        def factory(settings: AppSettings) -> DriveClient:
            return DriveClient(
                timeout_s=15,
                drive_base_url=self.base,
                docs_base_url=self.base,
                usercontent_base_url=self.base,
            )

        return DownloadEngine(ev_q, client_factory=factory), ev_q

    def _drain_events(self, ev_q: "queue.Queue[EngineEvent]") -> list[EngineEvent]:
        events = []
        while True:
            try:
                events.append(ev_q.get_nowait())
            except queue.Empty:
                break
        return events

    def test_full_folder_scan_and_download_edge_cases(self):
        engine, ev_q = self._make_engine()
        urls, _ = parse_urls_from_text("https://drive.google.com/drive/folders/1RootFolder123456789")
        settings = AppSettings(
            delay_between_files=0.0,
            max_retries=2,
            min_free_disk_mb=0,
            chunk_size_kb=32,
        )
        ok = engine.start(mode="scan_and_download", dest_dir=self.dest, settings=settings, urls=urls)
        self.assertTrue(ok)
        engine.wait(timeout=30)
        events = self._drain_events(ev_q)
        finished = [e for e in events if e.type == "finished"]
        self.assertEqual(finished[-1].payload["outcome"], "completed")

        root_dir = os.path.join(self.dest, "My_ Backup_Pack")
        self.assertTrue(os.path.isdir(root_dir))
        # Empty folder preserved!
        self.assertTrue(os.path.isdir(os.path.join(root_dir, "Empty")))
        # >50-file folder: all 60 files downloaded!
        many_dir = os.path.join(root_dir, "SixtyFiles")
        self.assertEqual(len(os.listdir(many_dir)), 60)
        # Confirm-bypassed large file sanitized & complete!
        large_path = os.path.join(root_dir, "big_video_.bin")
        self.assertTrue(os.path.isfile(large_path))
        with open(large_path, "rb") as fh:
            self.assertEqual(fh.read(), self.state["files"]["1LargeFile1234567890"]["data"])
        # Dropped mid-stream file resumed via HTTP Range!
        drop_path = os.path.join(root_dir, "resumable.bin")
        self.assertTrue(os.path.isfile(drop_path))
        with open(drop_path, "rb") as fh:
            self.assertEqual(fh.read(), self.state["files"]["1DropFile12345678900"]["data"])
        self.assertIn("1DropFile12345678900", self.state["range_headers_seen"])
        # Quota & private files NOT saved as fake HTML files!
        self.assertFalse(os.path.exists(os.path.join(root_dir, "popular.zip")))
        self.assertFalse(os.path.exists(os.path.join(root_dir, "secret.pdf")))
        # Real .html attachment IS saved!
        self.assertTrue(os.path.isfile(os.path.join(root_dir, "notes.html")))
        # 429 retry succeeded!
        with open(os.path.join(root_dir, "retry_me.txt"), "rb") as fh:
            self.assertEqual(fh.read(), b"Recovered after 429!")
        # Google Doc exported with .docx extension!
        self.assertTrue(os.path.isfile(os.path.join(root_dir, "Project Plan.docx")))
        # Unsupported Google Form is preserved as a real clickable .url shortcut.
        form_shortcut = os.path.join(root_dir, "Survey Form.url")
        self.assertTrue(os.path.isfile(form_shortcut))
        with open(form_shortcut, "r", encoding="utf-8") as fh:
            self.assertIn("[InternetShortcut]", fh.read())
        # Duplicate Drive names both preserved cleanly!
        self.assertTrue(os.path.isfile(os.path.join(root_dir, "same.dat")))
        self.assertTrue(os.path.isfile(os.path.join(root_dir, "same (1DupFi).dat")))
        # Subfolder duplicate file ID copied locally (not downloaded twice from Drive)!
        self.assertTrue(os.path.isfile(os.path.join(root_dir, "Subdir", "hello_copy.txt")))
        self.assertEqual(self.state["download_requests"].get("1SmallFile1234567890"), 1)

        # Verify statuses in SQLite
        store = StateStore(self.dest)
        try:
            items = {it.item_id: it for it in store.get_items()}
            self.assertEqual(items["1QuotaFile1234567890"].status, ItemStatus.QUOTA_EXCEEDED)
            self.assertEqual(items["1PrivateFile12345678"].status, ItemStatus.ACCESS_DENIED)
            self.assertEqual(items["1FormFileId123456789"].status, ItemStatus.DONE)
            self.assertIn("Saved .url link shortcut", items["1FormFileId123456789"].last_error)
            self.assertEqual(store.get_summary()["unsupported"], 0)
            self.assertEqual(items["1LargeFile1234567890"].status, ItemStatus.DONE)
            self.assertEqual(items["1DropFile12345678900"].status, ItemStatus.DONE)
        finally:
            store.close()

        # Export CSV and JSON reports
        csv_path = os.path.join(self.dest, "report.csv")
        json_path = os.path.join(self.dest, "report.json")
        self.assertGreater(export_report(self.dest, csv_path), 70)
        self.assertGreater(export_report(self.dest, json_path), 70)
        self.assertTrue(os.path.isfile(csv_path))
        self.assertTrue(os.path.isfile(json_path))

        # Re-run resume -> should skip all completed files without re-downloading!
        prev_reqs = dict(self.state["download_requests"])
        engine.start(mode="resume", dest_dir=self.dest, settings=settings)
        engine.wait(timeout=15)
        self.assertEqual(
            self.state["download_requests"].get("1LargeFile1234567890"),
            prev_reqs.get("1LargeFile1234567890"),
        )

    def test_preexisting_partial_file_resumes_via_public_listing(self):
        # Test manual .gdrive_part resume (simulating app kill mid-download).
        engine, _ = self._make_engine()
        urls, _ = parse_urls_from_text("https://drive.google.com/drive/folders/1PairFolder123456789")
        settings = AppSettings(
            delay_between_files=0.0,
            max_retries=1,
            min_free_disk_mb=0,
            verify_md5=True,
        )
        # Pre-seed a half-downloaded .gdrive_part file for big:video?.bin
        pair_dir = os.path.join(self.dest, "Sample Pair")
        os.makedirs(pair_dir)
        full_data = self.state["files"]["1LargeFile1234567890"]["data"]
        part_file = get_part_path(os.path.join(pair_dir, "big_video_.bin"))
        with open(part_file, "wb") as fh:
            fh.write(full_data[:100000])

        engine.start(mode="scan_and_download", dest_dir=self.dest, settings=settings, urls=urls)
        engine.wait(timeout=20)
        self.assertEqual(self.state["range_headers_seen"].get("1LargeFile1234567890"), "bytes=100000-")
        final_path = os.path.join(pair_dir, "big_video_.bin")
        with open(final_path, "rb") as fh:
            self.assertEqual(fh.read(), full_data)
        self.assertFalse(os.path.exists(part_file))

    def test_missing_state_db_smart_resume_and_stop(self):
        # First download a folder completely, then delete the state DB and re-scan -> no corrupt overwrite.
        engine, _ = self._make_engine()
        urls, _ = parse_urls_from_text("https://drive.google.com/drive/folders/1ManyFolder123456789")
        settings = AppSettings(delay_between_files=0.0, max_retries=1, min_free_disk_mb=0)
        engine.start(mode="scan_and_download", dest_dir=self.dest, settings=settings, urls=urls)
        engine.wait(timeout=20)
        self.assertEqual(len(os.listdir(os.path.join(self.dest, "SixtyFiles"))), 60)

        # Delete state DB to simulate lost manifest; delete one local file to simulate missing item.
        db_file = get_state_db_path(self.dest)
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(db_file + suffix):
                os.remove(db_file + suffix)
        missing_one = os.path.join(self.dest, "SixtyFiles", "part_05.txt")
        os.remove(missing_one)
        reqs_before = dict(self.state["download_requests"])

        engine.start(mode="scan_and_download", dest_dir=self.dest, settings=settings, urls=urls)
        engine.wait(timeout=20)
        self.assertTrue(os.path.isfile(missing_one))
        # The lost manifest had no trusted checksum baseline; equal size alone is
        # insufficient, so existing data is fetched again and freshly SHA-256 baselined.
        self.assertEqual(
            self.state["download_requests"].get("1ManyFile0000000000X"),
            reqs_before.get("1ManyFile0000000000X", 0) + 1,
        )
        # part_05 WAS re-downloaded!
        self.assertEqual(
            self.state["download_requests"].get("1ManyFile0000000005X"),
            reqs_before.get("1ManyFile0000000005X", 0) + 1,
        )

    def test_clear_session_keeps_saved_files_and_lock_guards_concurrent_runs(self):
        # 1. Create a completed file, an incomplete .gdrive_part file, and a manifest DB.
        saved_file = os.path.join(self.dest, "saved.txt")
        part_file = os.path.join(self.dest, "incomplete.bin.gdrive_part")
        with open(saved_file, "wb") as fh:
            fh.write(b"keep-me-forever")
        with open(part_file, "wb") as fh:
            fh.write(b"temp-bytes")
        store = StateStore(self.dest)
        store.close()
        self.assertTrue(os.path.isfile(get_state_db_path(self.dest)))
        self.assertFalse(os.path.exists(os.path.join(self.dest, ".gdrive_dl_state.sqlite")))

        stats = clear_session(self.dest, remove_part_files=True)
        self.assertEqual(stats["removed_parts"], 1)
        self.assertTrue(os.path.isfile(saved_file))
        self.assertFalse(os.path.exists(part_file))
        self.assertFalse(os.path.exists(get_state_db_path(self.dest)))
        self.assertFalse(os.path.exists(os.path.join(self.dest, ".gdrive_dl_state.sqlite")))

        # 2. Verify active foreign PID lock blocks concurrent run safely.
        import subprocess, sys

        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        try:
            lock_path = os.path.join(self.dest, LEGACY_LOCK_FILENAME)
            with open(lock_path, "w", encoding="utf-8") as fh:
                fh.write(str(sleeper.pid))
            engine, ev_q = self._make_engine()
            urls, _ = parse_urls_from_text("https://drive.google.com/drive/folders/1PairFolder123456789")
            engine.start(
                mode="scan_and_download",
                dest_dir=self.dest,
                settings=AppSettings(delay_between_files=0.0, min_free_disk_mb=0),
                urls=urls,
            )
            engine.wait(timeout=10)
            events = self._drain_events(ev_q)
            finished = [e for e in events if e.type == "finished"]
            self.assertEqual(finished[-1].payload["outcome"], "locked")
        finally:
            sleeper.terminate()
            sleeper.wait(timeout=5)

        # 3. Once that PID is gone (stale lock), the engine takes over and cleans the lock on finish.
        engine2, ev_q2 = self._make_engine()
        urls, _ = parse_urls_from_text("https://drive.google.com/drive/folders/1EmptyFolder12345678")
        engine2.start(
            mode="scan_only",
            dest_dir=self.dest,
            settings=AppSettings(delay_between_files=0.0, min_free_disk_mb=0),
            urls=urls,
        )
        engine2.wait(timeout=10)
        events2 = self._drain_events(ev_q2)
        finished2 = [e for e in events2 if e.type == "finished"]
        self.assertEqual(finished2[-1].payload["outcome"], "scan_complete")
        self.assertFalse(os.path.exists(os.path.join(self.dest, LEGACY_LOCK_FILENAME)))
        self.assertFalse(os.path.exists(os.path.join(get_state_dir(self.dest), LOCK_FILENAME)))

    def test_mixed_public_locked_and_missing_urls_report_exact_issues(self):
        public_url = "https://drive.google.com/drive/folders/1PairFolder123456789"
        locked_folder_url = "https://drive.google.com/drive/folders/1PrivateFolder123456"
        locked_file_url = "https://drive.google.com/file/d/1PrivateFile12345678/view"
        missing_folder_url = "https://drive.google.com/drive/folders/1MissingFolder123456"
        urls, invalid = parse_urls_from_text(
            "\n".join([public_url, locked_folder_url, locked_file_url, missing_folder_url])
        )
        self.assertEqual(invalid, [])
        self.assertEqual(len(urls), 4)

        engine, ev_q = self._make_engine()
        settings = AppSettings(delay_between_files=0.0, max_retries=1, min_free_disk_mb=0)
        engine.start(mode="scan_and_download", dest_dir=self.dest, settings=settings, urls=urls)
        engine.wait(timeout=20)
        events = self._drain_events(ev_q)
        finished = [e for e in events if e.type == "finished"][-1]
        self.assertEqual(finished.payload["outcome"], "completed")

        # Public folder downloaded cleanly despite locked/missing siblings.
        self.assertTrue(os.path.isfile(os.path.join(self.dest, "Sample Pair", "hello.txt")))
        self.assertTrue(os.path.isfile(os.path.join(self.dest, "Sample Pair", "big_video_.bin")))

        issues = finished.payload.get("access_issues", [])
        by_url = {entry["url"]: entry["reason"] for entry in issues}
        self.assertNotIn(public_url, by_url)
        self.assertEqual(by_url.get(locked_folder_url), "locked")
        self.assertEqual(by_url.get(locked_file_url), "locked")
        self.assertEqual(by_url.get(missing_folder_url), "not_found")
        self.assertEqual(len(issues), 3)

    def test_preview_indexes_without_creating_download_folders_and_reuses_manifest(self):
        engine, ev_q = self._make_engine()
        urls, _ = parse_urls_from_text("https://drive.google.com/drive/folders/1PairFolder123456789")
        settings = AppSettings(delay_between_files=0.0, min_free_disk_mb=0)

        self.assertTrue(engine.start(mode="scan_only", dest_dir=self.dest, settings=settings, urls=urls))
        engine.wait(timeout=15)
        preview_events = self._drain_events(ev_q)
        self.assertEqual([e for e in preview_events if e.type == "finished"][-1].payload["outcome"], "scan_complete")
        self.assertFalse(os.path.exists(os.path.join(self.dest, "Sample Pair")))
        self.assertEqual(os.listdir(self.dest), [])  # Preview state stays out of the download folder.
        scan_progress = [e.payload for e in preview_events if e.type == "scan_progress"]
        self.assertTrue(scan_progress)
        self.assertGreaterEqual(max(int(e.get("files_found", 0)) for e in scan_progress), 2)
        self.assertTrue(all("root_index" in e and "root_total" in e for e in scan_progress))

        # Downloading the exact preview should use its saved manifest and create only real output paths.
        self.assertTrue(engine.start(mode="download_preview", dest_dir=self.dest, settings=settings, urls=urls))
        engine.wait(timeout=15)
        download_events = self._drain_events(ev_q)
        self.assertEqual([e for e in download_events if e.type == "finished"][-1].payload["outcome"], "completed")
        self.assertTrue(os.path.isfile(os.path.join(self.dest, "Sample Pair", "hello.txt")))
        self.assertTrue(os.path.isfile(os.path.join(self.dest, "Sample Pair", "big_video_.bin")))
        self.assertTrue(os.path.isdir(os.path.join(self.dest, "Sample Pair", "Empty")))
        self.assertEqual(os.listdir(self.dest), ["Sample Pair"])

        # Re-scanning an already downloaded root must reuse its existing output folder,
        # not create an unnecessary `Sample Pair (1PairF...)` sibling.
        reqs_before = dict(self.state["download_requests"])
        self.assertTrue(engine.start(mode="scan_and_download", dest_dir=self.dest, settings=settings, urls=urls))
        engine.wait(timeout=15)
        rescan_events = self._drain_events(ev_q)
        self.assertEqual([e for e in rescan_events if e.type == "finished"][-1].payload["outcome"], "completed")
        self.assertEqual(os.listdir(self.dest), ["Sample Pair"])
        self.assertEqual(self.state["download_requests"], reqs_before)
        self.assertFalse(os.path.exists(os.path.join(self.dest, ".gdrive_dl_state.sqlite")))
        self.assertFalse(os.path.exists(os.path.join(self.dest, ".gdrive_dl.lock")))

    def test_single_locked_folder_reports_access_issue(self):
        locked_url = "https://drive.google.com/drive/folders/1PrivateFolder123456"
        urls, _ = parse_urls_from_text(locked_url)
        engine, ev_q = self._make_engine()
        settings = AppSettings(delay_between_files=0.0, max_retries=1, min_free_disk_mb=0)
        engine.start(mode="scan_only", dest_dir=self.dest, settings=settings, urls=urls)
        engine.wait(timeout=15)
        events = self._drain_events(ev_q)
        finished = [e for e in events if e.type == "finished"][-1]
        self.assertEqual(finished.payload["outcome"], "scan_complete")
        issues = finished.payload.get("access_issues", [])
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["url"], locked_url)
        self.assertEqual(issues[0]["reason"], "locked")

    def test_extensionless_and_no_format_files_preserve_exact_name_and_bytes(self):
        extless_files = [
            ("1NoExtMake1234567890", "Makefile", b"all:\n\t@echo ok\n", "text/plain"),
            ("1NoExtItem1234567890", "item_data", b"\x00\x01\x02RAW_BYTES\xff", "text/plain"),
            ("1NoExtFile1234567890", "file_01", b"BINARY_BLOB_WITHOUT_EXT", "application/octet-stream"),
            ("1NoExtDot12345678901", ".env", b"KEY=VALUE\n", "application/octet-stream"),
        ]
        entries = []
        for fid, fname, data, mime in extless_files:
            self.state["files"][fid] = {"name": fname, "data": data, "mime": mime}
            entries.append((fid, fname, "file"))
        self.state["folders"]["1NoExtFolder12345678"] = {
            "title": "NoFormatPack",
            "entries": entries,
        }

        engine, ev_q = self._make_engine()
        urls, _ = parse_urls_from_text("https://drive.google.com/drive/folders/1NoExtFolder12345678")
        settings = AppSettings(delay_between_files=0.0, max_retries=1, min_free_disk_mb=0)
        engine.start(mode="scan_and_download", dest_dir=self.dest, settings=settings, urls=urls)
        engine.wait(timeout=15)
        events = self._drain_events(ev_q)
        finished = [e for e in events if e.type == "finished"][-1]
        self.assertEqual(finished.payload["outcome"], "completed")

        out_dir = os.path.join(self.dest, "NoFormatPack")
        self.assertEqual(sorted(os.listdir(out_dir)), sorted(fname for _, fname, _, _ in extless_files))
        for _, fname, expected_data, _ in extless_files:
            with open(os.path.join(out_dir, fname), "rb") as fh:
                self.assertEqual(fh.read(), expected_data)


if __name__ == "__main__":
    unittest.main()
