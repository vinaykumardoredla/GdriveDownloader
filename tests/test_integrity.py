"""Unit and end-to-end tests for integrity verification, storage probes, v2 migration, and auto-repair."""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import queue
import re
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from gdrive_dl.downloader import (
    FileDownloader,
    _complete_range_size,
    _require_identity_encoding,
)
from gdrive_dl.drive_client import DriveClient
from gdrive_dl.engine import DownloadEngine
from gdrive_dl.integrity import (
    BlockHashTracker,
    DEFAULT_BLOCK_SIZE,
    check_storage_health,
    compute_file_hashes,
    detect_hardware_profile,
    verify_partial_blocks,
)
from gdrive_dl.models import (
    AppSettings,
    DownloadItem,
    EngineEvent,
    ItemKind,
    ItemStatus,
    ConflictPolicy,
    TransientNetworkError,
)
from gdrive_dl.path_utils import get_part_path
from gdrive_dl.state_store import (
    SCHEMA_VERSION,
    StateStore,
    get_legacy_state_db_path,
)
from gdrive_dl.url_parser import parse_urls_from_text


class TestIntegrityHelpers(unittest.TestCase):
    def setUp(self):
        self.data_tmp = tempfile.TemporaryDirectory()
        self.data_patch = patch(
            "gdrive_dl.state_store.get_data_dir", return_value=self.data_tmp.name
        )
        self.data_patch.start()

    def tearDown(self):
        self.data_patch.stop()
        self.data_tmp.cleanup()

    def test_detect_hardware_profile(self):
        hw = detect_hardware_profile()
        self.assertGreaterEqual(hw.cpu_cores, 1)
        self.assertGreaterEqual(hw.verify_workers, 1)
        self.assertGreaterEqual(hw.io_buffer_bytes, 1024 * 1024)
        self.assertTrue(hw.platform_label)
        self.assertTrue(hw.hash_backend)

    def test_storage_health_probe_and_warnings(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok = check_storage_health(tmp, min_free_disk_mb=1, do_write_probe=True)
            self.assertTrue(ok.ok)
            self.assertTrue(ok.writable)
            self.assertTrue(ok.roundtrip_verified)
            self.assertGreater(ok.free_bytes, 0)

            low = check_storage_health(tmp, min_free_disk_mb=999_999_999, do_write_probe=False)
            self.assertFalse(low.ok)
            self.assertIn("disk space", low.error.lower())

            with patch("gdrive_dl.integrity.get_filesystem_type", return_value="FAT32"):
                fat = check_storage_health(
                    tmp,
                    min_free_disk_mb=1,
                    expected_max_file_size=5 * 1024 * 1024 * 1024,
                    do_write_probe=False,
                )
                self.assertTrue(fat.ok)
                self.assertTrue(any("FAT32" in w and "4 GB" in w for w in fat.warnings))

    def test_single_pass_dual_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "sample.bin")
            data = os.urandom(3 * 1024 * 1024 + 77)
            with open(p, "wb") as fh:
                fh.write(data)
            md5_hex, sha_hex = compute_file_hashes(p, need_md5=True, need_sha256=True)
            self.assertEqual(md5_hex, hashlib.md5(data).hexdigest())
            self.assertEqual(sha_hex, hashlib.sha256(data).hexdigest())

    def test_binary_range_validation_requires_exact_complete_suffix(self):
        self.assertEqual(_complete_range_size("bytes 0-9/10", 10, 0, 10), 10)
        self.assertEqual(_complete_range_size("bytes 4-9/10", 6, 4, 10), 10)
        self.assertEqual(_complete_range_size("bytes 4-9/*", 6, 4, 10), 10)
        for header, length, start, expected in (
            ("bytes 0-8/10", 9, 0, 10),  # incomplete suffix
            ("bytes 3-9/10", 7, 4, 10),  # wrong starting byte
            ("bytes 4-9/10", 5, 4, 10),  # inconsistent Content-Length
            ("bytes 4-9/11", 7, 4, 10),  # changed remote size
            ("bytes 4-9/*", 6, 4, None),  # cannot prove EOF
        ):
            with self.subTest(header=header):
                with self.assertRaises(TransientNetworkError):
                    _complete_range_size(header, length, start, expected)

    def test_binary_transfer_rejects_compressed_http_representation(self):
        class ResponseStub:
            headers = {"Content-Encoding": "gzip"}

        with self.assertRaises(TransientNetworkError):
            _require_identity_encoding(ResponseStub(), "archive.bin")  # type: ignore[arg-type]

    def test_block_hash_tracker_detects_flipped_byte_and_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            bs = 65536
            blocks = [b"A" * bs, b"B" * bs, b"C" * bs]
            payload = b"".join(blocks)
            tracker = BlockHashTracker(block_size=bs)
            tracker.update(payload)
            restored = BlockHashTracker.from_json(tracker.to_json())
            self.assertEqual(len(restored.completed_hashes), 3)

            part = os.path.join(tmp, "file.bin.gdrive_part")
            with open(part, "wb") as fh:
                fh.write(payload)
            self.assertEqual(verify_partial_blocks(part, restored), [])

            # Flip 1 byte in block #1.
            with open(part, "r+b") as fh:
                fh.seek(bs + 100)
                fh.write(b"Z")
            self.assertEqual(verify_partial_blocks(part, restored), [1])

            # Truncate mid-block #2 -> both 1 (corrupt) and 2 (truncated) flagged.
            with open(part, "r+b") as fh:
                fh.truncate(bs * 2 + 500)
            self.assertEqual(verify_partial_blocks(part, restored), [1, 2])

    def test_state_store_migrates_v1_schema_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = get_legacy_state_db_path(tmp)
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
                INSERT INTO meta(key, value) VALUES('schema_version', '1');
                CREATE TABLE roots (
                    root_id TEXT PRIMARY KEY, url TEXT NOT NULL, kind TEXT NOT NULL,
                    resource_key TEXT, name TEXT DEFAULT '', local_rel_dir TEXT DEFAULT '',
                    status TEXT DEFAULT 'pending', error TEXT DEFAULT '', last_scanned_at REAL DEFAULT 0
                );
                CREATE TABLE folders (
                    folder_id TEXT NOT NULL, root_id TEXT NOT NULL, parent_id TEXT NOT NULL,
                    name TEXT NOT NULL, local_rel_path TEXT NOT NULL, resource_key TEXT,
                    scanned INTEGER DEFAULT 0, scan_error TEXT DEFAULT '', entry_count INTEGER DEFAULT 0,
                    truncated_warning TEXT DEFAULT '', PRIMARY KEY (root_id, parent_id, folder_id)
                );
                CREATE TABLE items (
                    item_uid TEXT PRIMARY KEY, root_id TEXT NOT NULL, item_id TEXT NOT NULL,
                    parent_id TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL,
                    mime_type TEXT DEFAULT '', resource_key TEXT, target_id TEXT,
                    expected_size INTEGER, md5_checksum TEXT, modified_time TEXT,
                    local_rel_path TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                    bytes_downloaded INTEGER DEFAULT 0, etag TEXT, accept_ranges INTEGER,
                    attempts INTEGER DEFAULT 0, last_error TEXT DEFAULT '', updated_at REAL DEFAULT 0
                );
                INSERT INTO items(item_uid, root_id, item_id, parent_id, name, kind, local_rel_path, status)
                VALUES('u1', 'r1', 'f1', 'ROOT', 'legacy.bin', 'file', 'legacy.bin', 'done');
                """
            )
            conn.commit()
            conn.close()

            store = StateStore(tmp)
            try:
                self.assertEqual(store.get_meta("schema_version"), SCHEMA_VERSION)
                it = store.get_item("u1")
                self.assertIsNotNone(it)
                self.assertEqual(it.name, "legacy.bin")  # type: ignore[union-attr]
                self.assertIsNone(it.local_sha256)  # type: ignore[union-attr]
                self.assertEqual(it.integrity_status, "")  # type: ignore[union-attr]
            finally:
                store.close()


class TestCorruptionAutoRepairE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dest = self.tmp.name
        self.data_tmp = tempfile.TemporaryDirectory()
        self.data_patch = patch(
            "gdrive_dl.state_store.get_data_dir", return_value=self.data_tmp.name
        )
        self.data_patch.start()

        # Build a 12 MiB deterministic binary payload (3 x 4 MiB blocks) + 2 small files.
        b0 = bytes((i * 17 + 3) % 256 for i in range(65536)) * 64  # 4 MiB
        b1 = bytes((i * 31 + 7) % 256 for i in range(65536)) * 64  # 4 MiB
        b2 = bytes((i * 47 + 11) % 256 for i in range(65536)) * 64  # 4 MiB
        self.big_data = b0 + b1 + b2
        self.small_a = b"alpha-healthy-file" * 200
        self.small_b = b"beta-corruptible-file" * 200
        self.small_c = b"gamma-deletable-file" * 200

        state = {
            "files": {
                "1BigRepair1234567890": ("big_repair.bin", self.big_data),
                "1SmallAlpha123456789": ("alpha.bin", self.small_a),
                "1SmallBeta1234567890": ("beta.bin", self.small_b),
                "1SmallGamma123456789": ("gamma.bin", self.small_c),
            },
            "ranges_seen": [],
            "full_hits": {},
            "allow_closed_range": True,
        }
        self.state = state

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                if parsed.path == "/embeddedfolderview":
                    fid = qs.get("id", [""])[0]
                    if fid == "1IntegrityFolder1234":
                        entries = [
                            ("1SmallAlpha123456789", "alpha.bin"),
                            ("1SmallBeta1234567890", "beta.bin"),
                            ("1SmallGamma123456789", "gamma.bin"),
                        ]
                        html = (
                            '<html><head><title>IntegrityPack - Google Drive</title></head><body><div class="flip-entries">'
                            + "".join(
                                f'<div class="flip-entry" id="entry-{eid}">'
                                f'<a href="https://drive.google.com/file/d/{eid}/view">'
                                f'<div class="flip-entry-title">{ename}</div></a></div>'
                                for eid, ename in entries
                            )
                            + "</div></body></html>"
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(html)))
                        self.end_headers()
                        self.wfile.write(html)
                        return
                    self.send_response(404)
                    self.end_headers()
                    return

                if parsed.path.startswith("/drive/folders/"):
                    self.send_response(404)
                    self.end_headers()
                    return

                if parsed.path in ("/download", "/uc"):
                    fid = qs.get("id", [""])[0]
                    if fid not in state["files"]:
                        self.send_response(404)
                        self.end_headers()
                        return
                    fname, data = state["files"][fid]
                    total = len(data)
                    etag = f'"{hashlib.md5(data).hexdigest()}"'
                    rng = self.headers.get("Range")
                    if rng:
                        state["ranges_seen"].append((fid, rng))
                        m = re.match(r"bytes=(\d+)-(\d*)", rng)
                        if m:
                            start = int(m.group(1))
                            end_str = m.group(2)
                            if end_str and not state["allow_closed_range"]:
                                # Simulate server refusing closed-range repair (falls back cleanly).
                                state["full_hits"][fid] = state["full_hits"].get(fid, 0) + 1
                                self.send_response(200)
                                self.send_header("Content-Type", "application/octet-stream")
                                self.send_header("Content-Length", str(total))
                                self.send_header("ETag", etag)
                                self.send_header("Accept-Ranges", "bytes")
                                self.end_headers()
                                self.wfile.write(data)
                                return
                            end = int(end_str) if end_str else total - 1
                            if start >= total or end >= total or end < start:
                                self.send_response(416)
                                self.send_header("Content-Range", f"bytes */{total}")
                                self.end_headers()
                                return
                            chunk = data[start : end + 1]
                            self.send_response(206)
                            self.send_header("Content-Type", "application/octet-stream")
                            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                            self.send_header("Content-Length", str(len(chunk)))
                            self.send_header("ETag", etag)
                            self.send_header("Accept-Ranges", "bytes")
                            self.end_headers()
                            self.wfile.write(chunk)
                            return

                    state["full_hits"][fid] = state["full_hits"].get(fid, 0) + 1
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                    self.send_header("Content-Length", str(total))
                    self.send_header("ETag", etag)
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    self.wfile.write(data)
                    return

                self.send_response(404)
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.data_patch.stop()
        self.tmp.cleanup()
        self.data_tmp.cleanup()

    def _make_client(self, _settings=None) -> DriveClient:
        return DriveClient(
            drive_base_url=self.base_url,
            docs_base_url=self.base_url,
            usercontent_base_url=self.base_url,
            timeout_s=10,
            enrich_with_ivd=False,
        )

    def test_in_place_range_repairs_corrupted_partial_block(self):
        store = StateStore(self.dest)
        client = self._make_client()
        try:
            fid = "1BigRepair1234567890"
            expected_md5 = hashlib.md5(self.big_data).hexdigest()
            expected_sha = hashlib.sha256(self.big_data).hexdigest()
            etag = f'"{expected_md5}"'

            # Seed partial file with first 10 MiB (2 full 4 MiB blocks + 2 MiB tail).
            seed_len = 10 * 1024 * 1024
            tracker = BlockHashTracker(block_size=DEFAULT_BLOCK_SIZE)
            tracker.update(self.big_data[:seed_len])

            final_path = os.path.join(self.dest, "big_repair.bin")
            part_path = get_part_path(final_path)
            corrupted = bytearray(self.big_data[:seed_len])
            corrupted[12345] ^= 0xFF  # flip 1 byte in block #0!
            with open(part_path, "wb") as fh:
                fh.write(corrupted)

            item = DownloadItem(
                item_uid=f"r:{fid}",
                root_id="r",
                item_id=fid,
                parent_id="ROOT",
                name="big_repair.bin",
                kind=ItemKind.FILE,
                expected_size=len(self.big_data),
                md5_checksum=expected_md5,
                local_rel_path="big_repair.bin",
                status=ItemStatus.PAUSED,
                bytes_downloaded=seed_len,
                etag=etag,
                part_blocks_json=tracker.to_json(),
            )
            store.upsert_discovered_item(item)

            settings = AppSettings(
                delay_between_files=0.0,
                max_retries=2,
                min_free_disk_mb=0,
                verify_md5=True,
                verify_integrity=True,
                auto_repair_corrupt=True,
            )
            dl = FileDownloader(client, store, settings)
            status = dl.download_item(store.get_item(item.item_uid))  # type: ignore[arg-type]
            self.assertEqual(status, ItemStatus.DONE)

            with open(final_path, "rb") as fh:
                actual = fh.read()
            self.assertEqual(hashlib.sha256(actual).hexdigest(), expected_sha)

            saved = store.get_item(item.item_uid)
            self.assertEqual(saved.integrity_status, "repaired")  # type: ignore[union-attr]
            self.assertEqual(saved.local_sha256, expected_sha)  # type: ignore[union-attr]
            # Verified: ONLY block 0 (0-4194303) was patched + tail (10 MiB-) resumed; NO full 12 MiB fetch!
            ranges = [r for i, r in self.state["ranges_seen"] if i == fid]
            self.assertIn(f"bytes=0-{DEFAULT_BLOCK_SIZE - 1}", ranges)
            self.assertIn(f"bytes={seed_len}-", ranges)
            self.assertEqual(self.state["full_hits"].get(fid, 0), 0)
        finally:
            client.session.close()
            store.close()

    def test_verify_and_repair_fixes_silent_bit_rot_and_missing_file(self):
        ev_q: "queue.Queue[EngineEvent]" = queue.Queue()
        engine = DownloadEngine(ev_q, client_factory=self._make_client)
        urls, _ = parse_urls_from_text("https://drive.google.com/drive/folders/1IntegrityFolder1234")
        settings = AppSettings(
            delay_between_files=0.0,
            max_retries=1,
            min_free_disk_mb=0,
            verify_integrity=True,
            auto_repair_corrupt=True,
            storage_health_check=True,
        )
        engine.start(mode="scan_and_download", dest_dir=self.dest, settings=settings, urls=urls)
        engine.wait(timeout=15)

        alpha_path = os.path.join(self.dest, "IntegrityPack", "alpha.bin")
        beta_path = os.path.join(self.dest, "IntegrityPack", "beta.bin")
        gamma_path = os.path.join(self.dest, "IntegrityPack", "gamma.bin")
        self.assertTrue(os.path.isfile(alpha_path))
        self.assertTrue(os.path.isfile(beta_path))
        self.assertTrue(os.path.isfile(gamma_path))

        alpha_hits_before = self.state["full_hits"].get("1SmallAlpha123456789", 0)

        # Inject silent 1-byte bit rot (same exact file size!) into beta.bin, and delete gamma.bin.
        with open(beta_path, "r+b") as fh:
            fh.seek(100)
            fh.write(b"\xFF")
        os.remove(gamma_path)

        # Drain old events, run Verify & Repair.
        while not ev_q.empty():
            ev_q.get_nowait()
        engine.start(mode="verify_and_repair", dest_dir=self.dest, settings=settings, urls=[])
        engine.wait(timeout=15)

        events = []
        while not ev_q.empty():
            events.append(ev_q.get_nowait())
        finished = [e for e in events if e.type == "finished"][-1]
        vs = finished.payload.get("verify_summary")
        self.assertIsNotNone(vs)
        self.assertEqual(vs["healthy"], 1)
        self.assertEqual(vs["corrupt"], 1)
        self.assertEqual(vs["missing"], 1)

        # Healthy file was NOT re-downloaded; corrupted + missing files were restored byte-for-byte!
        self.assertEqual(self.state["full_hits"].get("1SmallAlpha123456789", 0), alpha_hits_before)
        with open(beta_path, "rb") as fh:
            self.assertEqual(fh.read(), self.small_b)
        with open(gamma_path, "rb") as fh:
            self.assertEqual(fh.read(), self.small_c)

    def test_scan_hashes_same_size_file_and_queues_repair_without_size_trust(self):
        ev_q: "queue.Queue[EngineEvent]" = queue.Queue()
        engine = DownloadEngine(ev_q, client_factory=self._make_client)
        urls, _ = parse_urls_from_text("https://drive.google.com/drive/folders/1IntegrityFolder1234")
        settings = AppSettings(delay_between_files=0.0, max_retries=1, min_free_disk_mb=0)
        engine.start(mode="scan_and_download", dest_dir=self.dest, settings=settings, urls=urls)
        engine.wait(timeout=15)

        target = os.path.join(self.dest, "IntegrityPack", "beta.bin")
        with open(target, "r+b") as fh:
            fh.seek(20)
            fh.write(b"\x00")
        full_hits_before = self.state["full_hits"].get("1SmallBeta1234567890", 0)

        while not ev_q.empty():
            ev_q.get_nowait()
        engine.start(mode="scan_only", dest_dir=self.dest, settings=settings, urls=urls)
        engine.wait(timeout=15)

        store = StateStore(self.dest)
        try:
            items = store.get_items()
            beta = next(it for it in items if it.item_id == "1SmallBeta1234567890")
            self.assertEqual(beta.status, ItemStatus.PENDING)
            self.assertEqual(beta.integrity_status, "corrupt")
        finally:
            store.close()
        # Scan detects content corruption but does not perform the repair transfer.
        self.assertEqual(self.state["full_hits"].get("1SmallBeta1234567890", 0), full_hits_before)

    def test_skip_existing_policy_still_validates_content(self):
        ev_q: "queue.Queue[EngineEvent]" = queue.Queue()
        engine = DownloadEngine(ev_q, client_factory=self._make_client)
        urls, _ = parse_urls_from_text("https://drive.google.com/drive/folders/1IntegrityFolder1234")
        base = AppSettings(delay_between_files=0.0, max_retries=1, min_free_disk_mb=0)
        engine.start(mode="scan_and_download", dest_dir=self.dest, settings=base, urls=urls)
        engine.wait(timeout=15)
        beta_path = os.path.join(self.dest, "IntegrityPack", "beta.bin")
        with open(beta_path, "r+b") as fh:
            fh.seek(10)
            fh.write(b"\xFF")
        beta_hits = self.state["full_hits"].get("1SmallBeta1234567890", 0)
        strict = AppSettings(
            delay_between_files=0.0, max_retries=1, min_free_disk_mb=0,
            conflict_policy=ConflictPolicy.SKIP_EXISTING.value,
        )
        engine.start(mode="scan_and_download", dest_dir=self.dest, settings=strict, urls=urls)
        engine.wait(timeout=15)
        self.assertEqual(self.state["full_hits"].get("1SmallBeta1234567890", 0), beta_hits + 1)
        with open(beta_path, "rb") as fh:
            self.assertEqual(fh.read(), self.small_b)

    def test_closed_range_refusal_falls_back_cleanly(self):
        self.state["allow_closed_range"] = False
        store = StateStore(self.dest)
        client = self._make_client()
        try:
            fid = "1BigRepair1234567890"
            expected_md5 = hashlib.md5(self.big_data).hexdigest()
            expected_sha = hashlib.sha256(self.big_data).hexdigest()
            seed_len = 10 * 1024 * 1024
            tracker = BlockHashTracker(block_size=DEFAULT_BLOCK_SIZE)
            tracker.update(self.big_data[:seed_len])

            final_path = os.path.join(self.dest, "big_repair.bin")
            part_path = get_part_path(final_path)
            corrupted = bytearray(self.big_data[:seed_len])
            corrupted[DEFAULT_BLOCK_SIZE + 50] ^= 0xFF  # corrupt block #1 (keeps block #0 valid!)
            with open(part_path, "wb") as fh:
                fh.write(corrupted)

            item = DownloadItem(
                item_uid=f"r:{fid}",
                root_id="r",
                item_id=fid,
                parent_id="ROOT",
                name="big_repair.bin",
                kind=ItemKind.FILE,
                expected_size=len(self.big_data),
                md5_checksum=expected_md5,
                local_rel_path="big_repair.bin",
                status=ItemStatus.PAUSED,
                bytes_downloaded=seed_len,
                etag=f'"{expected_md5}"',
                part_blocks_json=tracker.to_json(),
            )
            store.upsert_discovered_item(item)

            settings = AppSettings(
                delay_between_files=0.0,
                max_retries=2,
                min_free_disk_mb=0,
                verify_md5=True,
                verify_integrity=True,
                auto_repair_corrupt=True,
            )
            dl = FileDownloader(client, store, settings)
            status = dl.download_item(store.get_item(item.item_uid))  # type: ignore[arg-type]
            self.assertEqual(status, ItemStatus.DONE)
            with open(final_path, "rb") as fh:
                self.assertEqual(hashlib.sha256(fh.read()).hexdigest(), expected_sha)
            # Verified fallback truncated to block #1 boundary (4 MiB) and resumed — preserved block #0!
            ranges = [r for i, r in self.state["ranges_seen"] if i == fid]
            self.assertIn(f"bytes={DEFAULT_BLOCK_SIZE}-", ranges)
        finally:
            client.session.close()
            store.close()


if __name__ == "__main__":
    unittest.main()
