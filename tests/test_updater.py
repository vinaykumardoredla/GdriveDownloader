"""Unit & integration tests for gdrive_dl.updater and gdrive_dl.app_info."""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tarfile
import tempfile
import threading
import unittest
import zipfile

from gdrive_dl.app_info import MANIFEST_FILENAME, normalize_repo_slug
from gdrive_dl.updater import (
    UpdateError,
    check_for_updates,
    download_and_verify_update,
    is_newer_version,
    is_protected_rel_path,
    parse_sha256_sums,
    safe_extract_archive,
    select_asset_for_platform,
    sync_folder_update,
    write_folder_manifest,
)


class TestUpdater(unittest.TestCase):
    def test_version_and_repo_normalization(self):
        self.assertTrue(is_newer_version("v1.1.0", "1.0.0"))
        self.assertTrue(is_newer_version("1.0.0", "1.0.0-beta.1"))
        self.assertFalse(is_newer_version("1.0.0", "v1.0.0"))
        self.assertFalse(is_newer_version("1.2", "1.2.0"))
        self.assertEqual(normalize_repo_slug("https://github.com/alice/my-repo.git"), "alice/my-repo")
        self.assertEqual(normalize_repo_slug("alice/my-repo/"), "alice/my-repo")
        self.assertEqual(normalize_repo_slug("not valid"), "")

    def test_platform_asset_selection(self):
        assets = [
            {"name": "GdriveDownloader-v1.1.0-Windows-x64-Setup.exe"},
            {"name": "GdriveDownloader-v1.1.0-Windows-x64-Portable.zip"},
            {"name": "GdriveDownloader-v1.1.0-macOS-arm64-Portable.zip"},
            {"name": "GdriveDownloader-v1.1.0-macOS-x64-Portable.zip"},
            {"name": "GdriveDownloader-v1.1.0-Linux-x64-Portable.tar.gz"},
            {"name": "SHA256SUMS.txt"},
        ]
        self.assertEqual(
            select_asset_for_platform(assets, "Windows", "AMD64")["name"],
            "GdriveDownloader-v1.1.0-Windows-x64-Portable.zip",
        )
        self.assertEqual(
            select_asset_for_platform(assets, "Darwin", "arm64")["name"],
            "GdriveDownloader-v1.1.0-macOS-arm64-Portable.zip",
        )
        self.assertEqual(
            select_asset_for_platform(assets, "Darwin", "x86_64")["name"],
            "GdriveDownloader-v1.1.0-macOS-x64-Portable.zip",
        )
        self.assertEqual(
            select_asset_for_platform(assets, "Linux", "x86_64")["name"],
            "GdriveDownloader-v1.1.0-Linux-x64-Portable.tar.gz",
        )

    def test_protected_paths_and_sha_sums(self):
        self.assertTrue(is_protected_rel_path("data/settings.json"))
        self.assertTrue(is_protected_rel_path("downloads/video.mp4"))
        self.assertTrue(is_protected_rel_path("runtime/python.exe"))
        self.assertTrue(is_protected_rel_path(".runtime/bin/python3"))
        self.assertTrue(is_protected_rel_path(".env/Scripts/python.exe"))
        self.assertTrue(is_protected_rel_path("python/python.exe"))
        self.assertTrue(is_protected_rel_path("python.exe"))
        self.assertTrue(is_protected_rel_path("portable.flag"))
        self.assertTrue(is_protected_rel_path(".gdrive_dl_state.sqlite"))
        self.assertTrue(is_protected_rel_path("../outside.txt"))
        self.assertTrue(is_protected_rel_path(r"folder\\..\\outside.txt"))
        self.assertTrue(is_protected_rel_path("C:/outside.txt"))
        self.assertFalse(is_protected_rel_path("_internal/requests/__init__.py"))
        digest = "a" * 64
        parsed = parse_sha256_sums(f"{digest}  GdriveDownloader-v1.1.0-Windows-x64-Portable.zip\n")
        self.assertEqual(parsed["GdriveDownloader-v1.1.0-Windows-x64-Portable.zip"], digest)

    def test_zip_slip_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_zip = Path(tmp) / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.txt", "pwned")
            with self.assertRaises(UpdateError):
                safe_extract_archive(bad_zip, Path(tmp) / "out")

    def test_sync_add_overwrite_remove_and_preserve_user_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "app"
            staged = Path(tmp) / "staged"
            (target / "_internal" / "old_mod").mkdir(parents=True)
            (target / "data").mkdir(parents=True)
            (target / "downloads").mkdir(parents=True)
            (target / "runtime").mkdir(parents=True)
            (target / "runtime" / "python-user-data.marker").write_text("keep runtime", encoding="utf-8")

            # Old v1.0.0 shipped files
            (target / "app.exe").write_text("exe-v1", encoding="utf-8")
            (target / "_internal" / "core.py").write_text("core-v1", encoding="utf-8")
            (target / "_internal" / "old_mod" / "removed.dll").write_text("old-dll", encoding="utf-8")
            write_folder_manifest(target, "1.0.0")

            # Protected user data & personal file inside the portable folder
            (target / "portable.flag").write_text("keep", encoding="utf-8")
            (target / "data" / "settings.json").write_text('{"k":"v"}', encoding="utf-8")
            (target / "downloads" / "movie.mp4").write_bytes(b"movie-bytes")
            (target / "my_notes.txt").write_text("do not delete me", encoding="utf-8")

            # Staged v1.1.0 files (modified core & exe, removed old_mod/removed.dll, added new_feature.dll)
            (staged / "_internal").mkdir(parents=True)
            (staged / "app.exe").write_text("exe-v2", encoding="utf-8")
            (staged / "_internal" / "core.py").write_text("core-v2", encoding="utf-8")
            (staged / "_internal" / "new_feature.dll").write_text("new-dll", encoding="utf-8")
            # Even if archive accidentally had data/settings.json, protected rule must skip overwriting it.
            (staged / "data").mkdir(parents=True)
            (staged / "data" / "settings.json").write_text('{"bad":true}', encoding="utf-8")
            (staged / "runtime").mkdir(parents=True)
            (staged / "runtime" / "replace-me.py").write_text("should not replace local runtime", encoding="utf-8")

            result = sync_folder_update(staged, target, new_version="1.1.0")
            self.assertEqual(result["added"], ["_internal/new_feature.dll"])
            self.assertIn("app.exe", result["overwritten"])
            self.assertIn("_internal/core.py", result["overwritten"])
            self.assertEqual(result["removed"], ["_internal/old_mod/removed.dll"])

            # Verify files on disk
            self.assertEqual((target / "app.exe").read_text(encoding="utf-8"), "exe-v2")
            self.assertEqual((target / "_internal" / "new_feature.dll").read_text(encoding="utf-8"), "new-dll")
            self.assertFalse((target / "_internal" / "old_mod").exists())  # empty obsolete dir removed!
            self.assertEqual((target / "data" / "settings.json").read_text(encoding="utf-8"), '{"k":"v"}')
            self.assertEqual((target / "downloads" / "movie.mp4").read_bytes(), b"movie-bytes")
            self.assertEqual((target / "runtime" / "python-user-data.marker").read_text(encoding="utf-8"), "keep runtime")
            self.assertFalse((target / "runtime" / "replace-me.py").exists())
            self.assertEqual((target / "my_notes.txt").read_text(encoding="utf-8"), "do not delete me")

            manifest = json.loads((target / MANIFEST_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], "1.1.0")
            self.assertIn("_internal/new_feature.dll", manifest["files"])
            self.assertNotIn("_internal/old_mod/removed.dll", manifest["files"])

    def test_detached_updater_helper_has_safe_independent_lifecycle(self):
        import subprocess
        from unittest.mock import patch
        import gdrive_dl.updater as updater

        import shutil

        if updater.sys.platform != "win32" and not shutil.which("sh"):
            self.skipTest("No POSIX shell available for validating the detached helper")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "App 'quoted'"
            staged = base / "staged"
            target.mkdir()
            staged.mkdir()
            (target / "main.py").write_text("print('old')", encoding="utf-8")
            (target / "obsolete.py").write_text("remove me", encoding="utf-8")
            (target / MANIFEST_FILENAME).write_text(
                json.dumps({"version": "1.0.0", "files": ["main.py", "obsolete.py"]}),
                encoding="utf-8",
            )
            (staged / "main.py").write_text("print('new')", encoding="utf-8")
            with patch.object(updater, "get_data_dir", return_value=base / "user data"), patch.object(
                updater, "get_portable_root", return_value=target
            ), patch.object(updater.subprocess, "Popen"):
                updater.launch_detached_updater(staged, target, new_version="2.0.0")
            suffix = "apply_update.ps1" if updater.sys.platform == "win32" else "apply_update.sh"
            script = base / "user data" / ".update_tmp" / suffix
            self.assertTrue(script.is_file())
            body = script.read_text(encoding="utf-8")
            if updater.sys.platform == "win32":
                self.assertIn("WaitForExit(180000)", body)
                self.assertIn("Resolve-TargetPath", body)
                self.assertIn("App ''quoted''", body)
                powershell = shutil.which("powershell") or shutil.which("pwsh")
                if powershell:
                    ps_path = "'" + str(script).replace("'", "''") + "'"
                    command = (
                        "$tokens=$null; $errors=$null; "
                        f"[System.Management.Automation.Language.Parser]::ParseFile({ps_path},[ref]$tokens,[ref]$errors) | Out-Null; "
                        "if ($errors.Count -gt 0) { $errors | ForEach-Object { Write-Error $_.Message }; exit 1 }"
                    )
                    check = subprocess.run(
                        [powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(check.returncode, 0, check.stderr)
                # Also exercise POSIX script generation on Windows without spawning it.
                with patch.object(updater.sys, "platform", "linux"), patch.object(
                    updater, "get_data_dir", return_value=base / "user data"
                ), patch.object(updater, "get_portable_root", return_value=target), patch.object(
                    updater.subprocess, "Popen"
                ):
                    updater.launch_detached_updater(staged, target, new_version="2.0.0")
                posix_body = (base / "user data" / ".update_tmp" / "apply_update.sh").read_text(encoding="utf-8")
                self.assertIn("target_is_safe", posix_body)
                self.assertIn("NEW_MANIFEST=", posix_body)
            else:
                check = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True)
                self.assertEqual(check.returncode, 0, check.stderr)
                self.assertIn("target_is_safe", body)
                self.assertIn("App", body)
                # Exercise the complete POSIX apply in a disposable target: the generated
                # helper must preserve each manifest path while checking it (no rel-variable clobber).
                lines = body.replace(f"PID={updater.os.getpid()}", "PID=2147483647").splitlines()
                manifest_copy_idx = next(
                    i for i, line in enumerate(lines) if line.startswith('cp -f "$NEW_MANIFEST"')
                )
                lines[manifest_copy_idx + 1] = ":"  # Do not relaunch the fixture app.
                script.write_text("\n".join(lines) + "\n", encoding="utf-8")
                apply_result = subprocess.run(
                    ["sh", str(script)], capture_output=True, text=True, timeout=15
                )
                self.assertEqual(apply_result.returncode, 0, apply_result.stderr)
                self.assertEqual((target / "main.py").read_text(encoding="utf-8"), "print('new')")
                self.assertFalse((target / "obsolete.py").exists())
                manifest = json.loads((target / MANIFEST_FILENAME).read_text(encoding="utf-8"))
                self.assertEqual(manifest["files"], ["main.py"])

    def test_sync_refuses_target_symlink_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "app"
            staged = root / "staged"
            outside = root / "outside"
            target.mkdir()
            staged.mkdir()
            outside.mkdir()
            keep = outside / "keep.txt"
            keep.write_text("untouched", encoding="utf-8")
            try:
                (target / "link").symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"Directory symlinks unavailable: {exc}")
            (staged / "link").mkdir()
            (staged / "link" / "keep.txt").write_text("overwrite", encoding="utf-8")

            with self.assertRaises(UpdateError):
                sync_folder_update(staged, target, new_version="new")
            self.assertEqual(keep.read_text(encoding="utf-8"), "untouched")

    def test_sync_ignores_path_traversal_in_old_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "app"
            staged = root / "staged"
            target.mkdir()
            staged.mkdir()
            outside = root / "keep.txt"
            outside.write_text("user data", encoding="utf-8")
            (target / "legacy.py").write_text("obsolete", encoding="utf-8")
            (target / MANIFEST_FILENAME).write_text(
                json.dumps({"version": "old", "files": ["legacy.py", "../keep.txt", "C:/outside.txt"]}),
                encoding="utf-8",
            )
            (staged / "main.py").write_text("updated", encoding="utf-8")

            result = sync_folder_update(staged, target, new_version="new")
            self.assertEqual(result["removed"], ["legacy.py"])
            self.assertEqual(outside.read_text(encoding="utf-8"), "user data")
            self.assertEqual((target / "main.py").read_text(encoding="utf-8"), "updated")

    def test_mock_github_release_check_download_and_sha_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Build a fake portable asset for every runner platform.  The same
            # bytes are sufficient here; the asset names exercise the real
            # Windows, Linux, and macOS selection branches.
            zip_path = Path(tmp) / "GdriveDownloader-v2.0.0-Windows-x64-Portable.zip"
            portable_names = (
                zip_path.name,
                "GdriveDownloader-v2.0.0-macOS-arm64-Portable.zip",
                "GdriveDownloader-v2.0.0-macOS-x64-Portable.zip",
            )
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("GdriveDownloader/GdriveDownloader.exe", b"new-binary-v2")
                zf.writestr("GdriveDownloader/_internal/mod.py", b"v2-mod")
            zip_bytes = zip_path.read_bytes()
            good_sha = hashlib.sha256(zip_bytes).hexdigest()
            sums_bytes = "".join(f"{good_sha}  {name}\n" for name in portable_names).encode("utf-8")

            # Also linux tar.gz in case tests run on Linux CI
            tar_path = Path(tmp) / "GdriveDownloader-v2.0.0-Linux-x64-Portable.tar.gz"
            src_dir = Path(tmp) / "linux_src" / "GdriveDownloader"
            src_dir.mkdir(parents=True)
            (src_dir / "GdriveDownloader").write_bytes(b"new-linux-v2")
            with tarfile.open(tar_path, "w:gz") as tf:
                tf.add(src_dir, arcname="GdriveDownloader")
            tar_bytes = tar_path.read_bytes()
            tar_sha = hashlib.sha256(tar_bytes).hexdigest()
            sums_bytes += f"{tar_sha}  {tar_path.name}\n".encode("utf-8")

            state = {"base": ""}

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def do_GET(self):
                    if self.path == "/repos/alice/gdrive/releases/latest":
                        body = json.dumps(
                            {
                                "tag_name": "v2.0.0",
                                "html_url": f"{state['base']}/release",
                                "body": "Added portable multi-platform updates!",
                                "assets": [
                                    {
                                        "name": name,
                                        "size": len(zip_bytes),
                                        "browser_download_url": f"{state['base']}/{name}",
                                    }
                                    for name in portable_names
                                ] + [
                                    {
                                        "name": tar_path.name,
                                        "size": len(tar_bytes),
                                        "browser_download_url": f"{state['base']}/{tar_path.name}",
                                    },
                                    {
                                        "name": "SHA256SUMS.txt",
                                        "size": len(sums_bytes),
                                        "browser_download_url": f"{state['base']}/SHA256SUMS.txt",
                                    },
                                ],
                            }
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    elif self.path in {f"/{name}" for name in portable_names}:
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(zip_bytes)))
                        self.end_headers()
                        self.wfile.write(zip_bytes)
                    elif self.path == f"/{tar_path.name}":
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(tar_bytes)))
                        self.end_headers()
                        self.wfile.write(tar_bytes)
                    elif self.path == "/SHA256SUMS.txt":
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(sums_bytes)))
                        self.end_headers()
                        self.wfile.write(sums_bytes)
                    else:
                        self.send_response(404)
                        self.end_headers()

            srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            state["base"] = f"http://127.0.0.1:{srv.server_address[1]}"
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                info = check_for_updates("alice/gdrive", current_version="1.0.0", api_base_url=state["base"])
                self.assertTrue(info.has_update)
                self.assertEqual(info.latest_version, "2.0.0")
                self.assertTrue(bool(info.expected_sha256))

                staged = download_and_verify_update(info, staging_root=Path(tmp) / "stage")
                self.assertTrue(staged.is_dir())

                # Verify tampered checksum rejects update safely AND cleans staging dir!
                info.expected_sha256 = "0" * 64
                stage2 = Path(tmp) / "stage2"
                with self.assertRaises(UpdateError):
                    download_and_verify_update(info, staging_root=stage2)
                self.assertFalse(stage2.exists())

                # Verify cache hit avoids duplicate HTTP request and up-to-date skips SHA256SUMS.txt
                from gdrive_dl.updater import clear_update_cache

                clear_update_cache()
                hits = {"api": 0, "sums": 0}
                orig_do_get = Handler.do_GET

                def _counting_get(self_h):
                    if self_h.path == "/repos/alice/gdrive/releases/latest":
                        hits["api"] += 1
                    elif self_h.path == "/SHA256SUMS.txt":
                        hits["sums"] += 1
                    return orig_do_get(self_h)

                Handler.do_GET = _counting_get
                try:
                    up_to_date = check_for_updates(
                        "alice/gdrive", current_version="2.0.0", api_base_url=state["base"], use_cache=True
                    )
                    self.assertFalse(up_to_date.has_update)
                    self.assertEqual(hits["api"], 1)
                    self.assertEqual(hits["sums"], 0)
                    # Second call with use_cache=True returns cached result without another request.
                    up_to_date_2 = check_for_updates(
                        "alice/gdrive", current_version="2.0.0", api_base_url=state["base"], use_cache=True
                    )
                    self.assertFalse(up_to_date_2.has_update)
                    self.assertEqual(hits["api"], 1)
                finally:
                    Handler.do_GET = orig_do_get
            finally:
                srv.shutdown()
                srv.server_close()

    def test_repo_tree_diff_zipball_verify_and_sync(self):
        from gdrive_dl.updater import (
            UpdateInfo,
            check_for_repo_updates,
            clear_update_cache,
            compute_git_blob_sha1_bytes,
            download_and_verify_update,
            sync_folder_update,
            write_folder_manifest,
        )

        remote_files = {
            "main.py": b"print('v2')\nline2\n",
            "README.md": b"# Updated README\n",
            ".gitignore": b"__pycache__/\n",
            ".github/workflows/release.yml": b"name: release\n",
            "gdrive_dl/new_feature.py": b"def hello():\n    return 1\n",
            "data/should_be_ignored.json": b'{"bad": true}',
        }
        commit_sha = "abcdef1234567890abcdef1234567890abcdef12"
        tree_sha = "1111111111111111111111111111111111111111"

        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "app"
            app_dir.mkdir()
            # Local main.py has CRLF matching remote LF -> must NOT flag as changed!
            (app_dir / "main.py").write_bytes(b"print('v2')\r\nline2\r\n")
            (app_dir / "README.md").write_bytes(b"# Old README\n")
            (app_dir / ".gitignore").write_bytes(b"__pycache__/\n")
            (app_dir / ".github" / "workflows").mkdir(parents=True)
            (app_dir / ".github" / "workflows" / "release.yml").write_bytes(b"name: release\n")
            (app_dir / "obsolete").mkdir()
            (app_dir / "obsolete" / "old.py").write_bytes(b"# remove me\n")
            (app_dir / "data").mkdir()
            (app_dir / "data" / "settings.json").write_bytes(b'{"keep": true}')
            (app_dir / "App.lnk").write_bytes(b"shortcut")
            write_folder_manifest(app_dir, "1.0.0")
            # Simulate a BOM-prefixed manifest written by PowerShell 5.1 (must still parse!).
            mp = app_dir / ".app_manifest.json"
            mp.write_bytes(b"\xef\xbb\xbf" + mp.read_bytes())
            # User adds a personal file after install -> must NOT be tracked or removed!
            (app_dir / "my_notes.txt").write_bytes(b"personal")

            # Build GitHub-style zipball wrapped in single top directory.
            zip_path = Path(tmp) / "repo.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                for rel, data in remote_files.items():
                    zf.writestr(f"alice-GdriveDownloader-{commit_sha[:7]}/{rel}", data)
            zip_bytes = zip_path.read_bytes()

            tree_entries = [
                {
                    "path": rel,
                    "type": "blob",
                    "sha": compute_git_blob_sha1_bytes(data),
                }
                for rel, data in remote_files.items()
            ]

            class RepoHandler(BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def _json(self, obj: dict):
                    body = json.dumps(obj).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self):
                    if self.path == "/repos/vinaykumardoredla/GdriveDownloader/branches/main":
                        self._json({
                            "name": "main",
                            "commit": {
                                "sha": commit_sha,
                                "commit": {
                                    "message": "Update README & add new feature",
                                    "committer": {"date": "2026-12-22T09:00:00Z"},
                                    "tree": {"sha": tree_sha},
                                },
                            },
                        })
                        return
                    if self.path == f"/repos/vinaykumardoredla/GdriveDownloader/git/trees/{tree_sha}?recursive=1":
                        self._json({"tree": tree_entries})
                        return
                    if self.path == f"/vinaykumardoredla/GdriveDownloader/archive/{commit_sha}.zip":
                        self.send_response(200)
                        self.send_header("Content-Type", "application/zip")
                        self.send_header("Content-Length", str(len(zip_bytes)))
                        self.end_headers()
                        self.wfile.write(zip_bytes)
                        return
                    self.send_response(404)
                    self.end_headers()

            srv = ThreadingHTTPServer(("127.0.0.1", 0), RepoHandler)
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            clear_update_cache()
            try:
                info = check_for_repo_updates(
                    "https://github.com/vinaykumardoredla/GdriveDownloader",
                    target_dir=app_dir,
                    api_base_url=base,
                    archive_base_url=base,
                )
                self.assertTrue(info.has_update)
                self.assertEqual(info.update_mode, "repo_sync")
                self.assertEqual(list(info.added_files), ["gdrive_dl/new_feature.py"])
                self.assertEqual(list(info.changed_files), ["README.md"])
                self.assertEqual(list(info.removed_files), ["obsolete/old.py"])
                self.assertNotIn("main.py", info.changed_files)

                # Tampered blob SHA-1 aborts and cleans staging directory.
                bad_stage = Path(tmp) / "bad_stage"
                bad_info = UpdateInfo(**{**info.__dict__, "remote_tree_shas": {**info.remote_tree_shas, "README.md": "0" * 40}})
                with self.assertRaises(UpdateError):
                    download_and_verify_update(bad_info, staging_root=bad_stage)
                self.assertFalse(bad_stage.exists())

                # Valid download + verify + sync.
                staged = download_and_verify_update(info, staging_root=Path(tmp) / "stage")
                self.assertFalse((staged / "data" / "should_be_ignored.json").exists())
                res = sync_folder_update(staged, app_dir, new_version=info.latest_version, commit_sha=info.commit_sha)
                self.assertEqual(res["added"], ["gdrive_dl/new_feature.py"])
                self.assertEqual(res["removed"], ["obsolete/old.py"])
                self.assertIn("README.md", res["overwritten"])
                self.assertFalse((app_dir / "obsolete").exists())
                self.assertEqual((app_dir / "README.md").read_bytes(), b"# Updated README\n")
                self.assertEqual((app_dir / "data" / "settings.json").read_bytes(), b'{"keep": true}')
                self.assertEqual((app_dir / "my_notes.txt").read_bytes(), b"personal")
                self.assertEqual((app_dir / "App.lnk").read_bytes(), b"shortcut")

                # Second check after sync reports completely up to date!
                info2 = check_for_repo_updates(
                    "vinaykumardoredla/GdriveDownloader",
                    target_dir=app_dir,
                    api_base_url=base,
                    archive_base_url=base,
                    use_cache=False,
                )
                self.assertFalse(info2.has_update)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_repo_check_falls_back_to_public_archive_when_api_rate_limited(self):
        from gdrive_dl.updater import check_for_repo_updates, clear_update_cache

        remote_files = {
            "README.md": b"# New readme\n",
            "new.py": b"print('new')\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "app"
            app_dir.mkdir()
            (app_dir / "README.md").write_bytes(b"# Old readme\n")
            (app_dir / "obsolete.py").write_bytes(b"print('obsolete')\n")
            write_folder_manifest(app_dir, "old", tracked_files=["README.md", "obsolete.py"])

            archive_path = Path(tmp) / "repo.zip"
            with zipfile.ZipFile(archive_path, "w") as zf:
                for rel, data in remote_files.items():
                    zf.writestr(f"vinaykumardoredla-GdriveDownloader-main/{rel}", data)
            zip_bytes = archive_path.read_bytes()

            class RateLimitHandler(BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def do_GET(self):
                    if self.path == "/api/repos/vinaykumardoredla/GdriveDownloader/branches/main":
                        body = json.dumps({"message": "API rate limit exceeded"}).encode("utf-8")
                        self.send_response(403)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("X-RateLimit-Remaining", "0")
                        self.send_header("X-RateLimit-Reset", "9999999999")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if self.path == "/vinaykumardoredla/GdriveDownloader/archive/refs/heads/main.zip":
                        self.send_response(200)
                        self.send_header("Content-Type", "application/zip")
                        self.send_header("Content-Length", str(len(zip_bytes)))
                        self.end_headers()
                        self.wfile.write(zip_bytes)
                        return
                    self.send_response(404)
                    self.end_headers()

            server = ThreadingHTTPServer(("127.0.0.1", 0), RateLimitHandler)
            base = f"http://127.0.0.1:{server.server_address[1]}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            clear_update_cache()
            try:
                info = check_for_repo_updates(
                    "vinaykumardoredla/GdriveDownloader",
                    target_dir=app_dir,
                    api_base_url=f"{base}/api",
                    archive_base_url=base,
                    use_cache=False,
                )
                self.assertTrue(info.has_update)
                self.assertEqual(info.added_files, ("new.py",))
                self.assertEqual(info.changed_files, ("README.md",))
                self.assertEqual(info.removed_files, ("obsolete.py",))
                self.assertEqual(info.commit_sha, "")
                self.assertIn("archive/refs/heads/main.zip", info.asset_url)

                staged = download_and_verify_update(info, staging_root=Path(tmp) / "stage")
                self.assertEqual((staged / "README.md").read_bytes(), remote_files["README.md"])
                self.assertEqual((staged / "new.py").read_bytes(), remote_files["new.py"])
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
