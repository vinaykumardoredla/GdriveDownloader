"""Unit tests for dynamic cross-platform shortcut detection and move-repair."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from gdrive_dl import shortcuts


class TestShortcutsDynamicSync(unittest.TestCase):
    def test_linux_desktop_entry_detects_moved_folder_and_repairs(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_dir = Path(tmp) / "old_loc" / "GdriveDownloader"
            new_dir = Path(tmp) / "new_loc" / "GdriveDownloader"
            (new_dir / "assets").mkdir(parents=True)
            (new_dir / "assets" / "app_icon.png").write_bytes(b"png")
            (new_dir / "Run_Linux.sh").write_text("#!/bin/sh\n", encoding="utf-8")

            desktop_entry = Path(tmp) / "gdrivedownloader.desktop"
            desktop_entry.write_text(
                f"[Desktop Entry]\n"
                f"Type=Application\n"
                f"Name=Google Drive Bulk Downloader\n"
                f'Exec="{old_dir}/Run_Linux.sh"\n'
                f"Path={old_dir}\n"
                f"Icon={old_dir}/assets/app_icon.png\n",
                encoding="utf-8",
            )

            with (
                patch.object(shortcuts, "get_current_project_root", return_value=new_dir),
                patch.object(
                    shortcuts,
                    "get_resource_path",
                    side_effect=lambda rel: new_dir / rel,
                ),
            ):
                exists, is_cur, recorded = shortcuts._shortcut_points_to_current(
                    desktop_entry, platform_override="linux"
                )
                self.assertTrue(exists)
                self.assertFalse(is_cur)
                self.assertEqual(recorded, str(old_dir))

                shortcuts._create_linux_desktop_entry(desktop_entry)
                exists2, is_cur2, recorded2 = shortcuts._shortcut_points_to_current(
                    desktop_entry, platform_override="linux"
                )
                self.assertTrue(exists2)
                self.assertTrue(is_cur2)
                self.assertEqual(recorded2, str(new_dir))

    def test_macos_app_bundle_creation_and_move_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_dir = Path(tmp) / "old_mac"
            new_dir = Path(tmp) / "new_mac"
            (old_dir / "assets").mkdir(parents=True)
            (new_dir / "assets").mkdir(parents=True)
            (old_dir / "assets" / "app_icon.icns").write_bytes(b"icns")
            (new_dir / "assets" / "app_icon.icns").write_bytes(b"icns")
            (old_dir / "Run_macOS.command").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            (new_dir / "Run_macOS.command").write_text("#!/usr/bin/env bash\n", encoding="utf-8")

            bundle = Path(tmp) / "Google Drive Bulk Downloader.app"

            with (
                patch.object(shortcuts, "get_macos_app_bundle", return_value=None),
                patch.object(shortcuts, "get_current_project_root", return_value=old_dir),
                patch.object(shortcuts, "get_resource_path", side_effect=lambda rel: old_dir / rel),
            ):
                shortcuts._build_macos_app_bundle(bundle)
                self.assertTrue((bundle / "Contents" / "Info.plist").is_file())
                self.assertTrue((bundle / "Contents" / "MacOS" / "launch").is_file())
                self.assertTrue((bundle / "Contents" / "Resources" / "app_icon.icns").is_file())

            # Now simulate folder moved to new_dir
            with (
                patch.object(shortcuts, "get_macos_app_bundle", return_value=None),
                patch.object(shortcuts, "get_current_project_root", return_value=new_dir),
                patch.object(shortcuts, "get_resource_path", side_effect=lambda rel: new_dir / rel),
            ):
                exists, is_cur, recorded = shortcuts._shortcut_points_to_current(
                    bundle, platform_override="darwin"
                )
                self.assertTrue(exists)
                self.assertFalse(is_cur)
                self.assertEqual(recorded, str(old_dir))

                shortcuts._build_macos_app_bundle(bundle)
                exists2, is_cur2, recorded2 = shortcuts._shortcut_points_to_current(
                    bundle, platform_override="darwin"
                )
                self.assertTrue(exists2)
                self.assertTrue(is_cur2)
                self.assertEqual(recorded2, str(new_dir))

    @unittest.skipUnless(sys.platform == "win32", "Windows-only COM shortcut test")
    def test_windows_lnk_detects_moved_folder_and_repairs_in_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_dir = Path(tmp) / "old_win"
            new_dir = Path(tmp) / "new_win"
            (old_dir / "assets").mkdir(parents=True)
            (new_dir / "assets").mkdir(parents=True)
            old_ico = old_dir / "assets" / "app_icon.ico"
            new_ico = new_dir / "assets" / "app_icon.ico"
            old_ico.write_bytes(b"ico")
            new_ico.write_bytes(b"ico")
            lnk = Path(tmp) / "Google Drive Bulk Downloader.lnk"

            shortcuts._create_windows_shortcut(
                lnk, sys.executable, f'"{old_dir / "main.py"}"', str(old_dir), str(old_ico)
            )

            with (
                patch.object(shortcuts, "get_current_project_root", return_value=new_dir),
                patch.object(
                    shortcuts,
                    "get_launch_target",
                    return_value=(sys.executable, f'"{new_dir / "main.py"}"', str(new_dir), str(new_ico)),
                ),
                patch.object(shortcuts, "get_desktop_shortcut_path", return_value=lnk),
                patch.object(shortcuts, "get_start_menu_shortcut_path", return_value=Path(tmp) / "none.lnk"),
            ):
                exists, is_cur, recorded = shortcuts._shortcut_points_to_current(lnk, platform_override="win32")
                self.assertTrue(exists)
                self.assertFalse(is_cur)
                self.assertEqual(Path(recorded), old_dir)

                updated = shortcuts.sync_existing_shortcuts_if_moved()
                self.assertEqual(updated, ["Desktop"])

                exists2, is_cur2, recorded2 = shortcuts._shortcut_points_to_current(lnk, platform_override="win32")
                self.assertTrue(exists2)
                self.assertTrue(is_cur2)
                self.assertEqual(Path(recorded2), new_dir)

                # Calling again when up to date performs zero unnecessary updates.
                self.assertEqual(shortcuts.sync_existing_shortcuts_if_moved(), [])

    def test_quick_shortcut_exists_is_fast_and_accurate(self):
        import time

        with tempfile.TemporaryDirectory() as tmp:
            desk = Path(tmp) / "desk.lnk"
            menu = Path(tmp) / "menu.lnk"
            local = Path(tmp) / "local.lnk"
            desk.write_bytes(b"x")
            with (
                patch.object(shortcuts, "get_desktop_shortcut_path", return_value=desk),
                patch.object(shortcuts, "get_start_menu_shortcut_path", return_value=menu),
                patch.object(shortcuts, "get_local_shortcut_path", return_value=local),
            ):
                t0 = time.perf_counter()
                res = shortcuts.quick_shortcut_exists()
                dt_ms = (time.perf_counter() - t0) * 1000.0
                self.assertEqual(res, {"desktop": True, "start_menu": False, "local": False})
                self.assertLess(dt_ms, 50.0)

    def test_shortcut_fingerprint_detects_change_without_reading_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            desk = Path(tmp) / "desk.lnk"
            menu = Path(tmp) / "menu.lnk"
            local = Path(tmp) / "local.lnk"
            desk.write_bytes(b"v1")
            with (
                patch.object(shortcuts, "get_desktop_shortcut_path", return_value=desk),
                patch.object(shortcuts, "get_start_menu_shortcut_path", return_value=menu),
                patch.object(shortcuts, "get_local_shortcut_path", return_value=local),
            ):
                fp1 = shortcuts.get_shortcut_fingerprint()
                fp2 = shortcuts.get_shortcut_fingerprint()
                self.assertEqual(fp1, fp2)
                # Mutating shortcut file changes fingerprint immediately.
                desk.write_bytes(b"v2-longer")
                fp3 = shortcuts.get_shortcut_fingerprint()
                self.assertNotEqual(fp1, fp3)
                # Deleting shortcut also changes fingerprint immediately.
                desk.unlink()
                fp4 = shortcuts.get_shortcut_fingerprint()
                self.assertNotEqual(fp3, fp4)


if __name__ == "__main__":
    unittest.main()
