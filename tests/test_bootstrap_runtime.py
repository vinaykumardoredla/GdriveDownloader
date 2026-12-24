"""Tests for source-runtime discovery and validation."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tools import bootstrap_runtime


class TestBootstrapRuntimeDiscovery(unittest.TestCase):
    def test_local_virtual_environments_are_discovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            envs = []
            for name in (".venv", "venv", ".env"):
                env_dir = root / name
                interpreter = bootstrap_runtime._python_path(env_dir)
                interpreter.parent.mkdir(parents=True)
                interpreter.touch()
                envs.append(env_dir)

            self.assertEqual(bootstrap_runtime._candidate_local_envs(root), envs)

    def test_bundled_runtime_layouts_are_discovered_without_system_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if os.name == "nt":
                expected = [
                    root / "python.exe",
                    root / "runtime" / "python.exe",
                    root / "runtime" / "python" / "python.exe",
                    root / ".runtime" / "python.exe",
                    root / ".runtime" / "python" / "python.exe",
                    root / "python" / "python.exe",
                ]
            else:
                expected = [
                    root / "runtime" / "bin" / "python3.12",
                    root / "runtime" / "python" / "bin" / "python3",
                    root / ".runtime" / "bin" / "python3.10",
                    root / "python" / "bin" / "python3",
                ]
            for interpreter in expected:
                interpreter.parent.mkdir(parents=True, exist_ok=True)
                interpreter.touch()

            self.assertEqual(bootstrap_runtime._candidate_portable_pythons(root), expected)

    def test_running_interpreter_has_python_tk_and_project_imports(self):
        self.assertTrue(bootstrap_runtime._is_python_usable(Path(sys.executable)))
        self.assertTrue(bootstrap_runtime._has_required_imports(Path(sys.executable)))

    def test_package_version_floors_are_checked(self):
        self.assertTrue(bootstrap_runtime._version_at_least("2.31.0", (2, 31, 0)))
        self.assertTrue(bootstrap_runtime._version_at_least("2.31.1", (2, 31, 0)))
        self.assertTrue(bootstrap_runtime._version_at_least("4.12.0.post1", (4, 12, 0)))
        self.assertFalse(bootstrap_runtime._version_at_least("2.30.9", (2, 31, 0)))
        self.assertFalse(bootstrap_runtime._version_at_least("4.12.0rc1", (4, 12, 0)))
        self.assertFalse(bootstrap_runtime._version_at_least("unknown", (1, 0, 0)))

    def test_import_check_rejects_dependencies_below_required_floors(self):
        process = SimpleNamespace(
            returncode=0,
            stdout='{"requests": "2.30.0", "beautifulsoup4": "4.12.0"}',
        )
        with patch.object(bootstrap_runtime, "_run", return_value=process):
            self.assertFalse(bootstrap_runtime._has_required_imports(Path("python")))

    def test_import_check_accepts_dependencies_at_required_floors(self):
        process = SimpleNamespace(
            returncode=0,
            stdout='{"requests": "2.31.0", "beautifulsoup4": "4.12.0"}',
        )
        with patch.object(bootstrap_runtime, "_run", return_value=process):
            self.assertTrue(bootstrap_runtime._has_required_imports(Path("python")))

    def test_failed_repair_restores_preexisting_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_dir = root / ".venv"
            env_dir.mkdir()
            marker = env_dir / "keep-if-repair-fails.txt"
            marker.write_text("old environment", encoding="utf-8")

            with patch.object(bootstrap_runtime, "_install_requirements", return_value=False):
                executable = bootstrap_runtime._create_or_repair_venv(
                    Path(sys.executable), env_dir, root
                )

            self.assertIsNone(executable)
            self.assertEqual(marker.read_text(encoding="utf-8"), "old environment")
            self.assertEqual(list(root.glob(".venv.backup-*")), [])

    def test_successful_repair_replaces_environment_only_after_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_dir = root / ".venv"
            env_dir.mkdir()
            (env_dir / "old-env-marker").write_text("old", encoding="utf-8")

            with (
                patch.object(bootstrap_runtime, "_install_requirements", return_value=True),
                patch.object(bootstrap_runtime, "_has_required_imports", return_value=True),
            ):
                executable = bootstrap_runtime._create_or_repair_venv(
                    Path(sys.executable), env_dir, root
                )

            self.assertEqual(executable, bootstrap_runtime._python_path(env_dir))
            self.assertTrue(executable.is_file())
            self.assertFalse((env_dir / "old-env-marker").exists())
            self.assertEqual(list(root.glob(".venv.backup-*")), [])


if __name__ == "__main__":
    unittest.main()
