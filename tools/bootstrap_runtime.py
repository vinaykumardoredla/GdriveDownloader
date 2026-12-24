"""Prepare and validate the Python runtime used by the source launchers.

This module intentionally uses only Python's standard library so it can run before
third-party dependencies are installed. It prefers a healthy project-local
environment, repairs broken app-managed environments, and falls back to a writable
per-user cache when the project folder is read-only.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid

MIN_PYTHON = (3, 10)
REQUIRED_IMPORTS = ("requests", "bs4", "tkinter")
MINIMUM_PACKAGE_VERSIONS = {"requests": (2, 31, 0), "beautifulsoup4": (4, 12, 0)}
REQUIREMENTS = "requirements.txt"


def _python_path(env_dir: Path) -> Path:
    if os.name == "nt":
        return env_dir / "Scripts" / "python.exe"
    return env_dir / "bin" / "python"


def _run(executable: Path | str, args: list[str], *, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(executable), *args],
        cwd=str(_project_root()),
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _is_python_usable(executable: Path | str) -> bool:
    try:
        result = _run(
            executable,
            [
                "-c",
                "import sys, tkinter; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)",
            ],
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _version_at_least(installed: str, minimum: tuple[int, ...]) -> bool:
    """Compare stable numeric package releases without requiring packaging."""
    match = re.fullmatch(r"(\d+(?:\.\d+)*)(?:\.post\d+)?", installed)
    if match is None:
        # Do not treat prereleases or unrecognized version formats as satisfying
        # a stable minimum; the requirements installer can replace them.
        return False
    installed_parts = tuple(int(part) for part in match.group(1).split("."))
    width = max(len(installed_parts), len(minimum))
    installed_parts += (0,) * (width - len(installed_parts))
    minimum_parts = minimum + (0,) * (width - len(minimum))
    return installed_parts >= minimum_parts


def _has_required_imports(executable: Path | str) -> bool:
    code = (
        "import importlib.metadata as metadata, json, requests, bs4, tkinter; "
        "print(json.dumps({name: metadata.version(name) for name in "
        "('requests', 'beautifulsoup4')}))"
    )
    try:
        result = _run(executable, ["-c", code], timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    try:
        versions = json.loads(result.stdout)
        return all(
            _version_at_least(versions[name], minimum)
            for name, minimum in MINIMUM_PACKAGE_VERSIONS.items()
        )
    except (KeyError, TypeError, ValueError):
        return False


def _pip(executable: Path | str, args: list[str], *, timeout: int = 600) -> bool:
    try:
        result = _run(executable, ["-m", "pip", *args], timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[WARN] pip could not be started: {exc}", file=sys.stderr)
        return False
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        if detail:
            print(f"[WARN] {detail[-1]}", file=sys.stderr)
    return result.returncode == 0


def _ensure_pip(executable: Path | str) -> bool:
    if _pip(executable, ["--version"], timeout=30):
        return True
    try:
        result = _run(executable, ["-m", "ensurepip", "--upgrade"], timeout=180)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and _pip(executable, ["--version"], timeout=30)


def _install_requirements(executable: Path | str, root: Path) -> bool:
    requirements = root / REQUIREMENTS
    if not requirements.is_file():
        print(f"[ERROR] Missing {REQUIREMENTS} in {root}", file=sys.stderr)
        return False
    if not _ensure_pip(executable):
        print("[WARN] pip is unavailable for the selected Python environment.", file=sys.stderr)
        return False
    # Do not upgrade pip or every package on each app launch. pip leaves already
    # satisfied requirements alone, allowing an offline restart of a working app.
    return _pip(
        executable,
        ["install", "--disable-pip-version-check", "-r", str(requirements)],
        timeout=900,
    )


def _create_or_repair_venv(base_python: Path, env_dir: Path, root: Path) -> Path | None:
    """Build a working venv while retaining the old one until replacement succeeds."""
    backup_dir = env_dir.with_name(f"{env_dir.name}.backup-{uuid.uuid4().hex}")
    moved_old_env = False
    try:
        env_dir.parent.mkdir(parents=True, exist_ok=True)
        if env_dir.is_symlink():
            print(f"[WARN] Refusing to replace symlinked environment: {env_dir}", file=sys.stderr)
            return None
        if env_dir.exists():
            try:
                Path(base_python).resolve().relative_to(env_dir.resolve())
            except ValueError:
                pass
            else:
                # Do not move the interpreter that is currently running this
                # bootstrap. Try the per-user cache environment instead.
                print(
                    f"[WARN] The active Python is inside {env_dir}; leaving it in place and trying a fallback.",
                    file=sys.stderr,
                )
                return None
            # Preserve a manually/broken installed environment until the new
            # interpreter, Tk, pip, and requirements have all been verified.
            env_dir.rename(backup_dir)
            moved_old_env = True
        result = _run(base_python, ["-m", "venv", str(env_dir)], timeout=240)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            if detail:
                print(f"[WARN] Could not create {env_dir}: {detail[-1]}", file=sys.stderr)
            raise RuntimeError("venv creation failed")
        executable = _python_path(env_dir)
        if not _is_python_usable(executable):
            raise RuntimeError("new venv could not import Python/Tkinter")
        if not _install_requirements(executable, root) or not _has_required_imports(executable):
            raise RuntimeError("new venv could not install or import required packages")
        if moved_old_env:
            shutil.rmtree(backup_dir, ignore_errors=True)
        return executable
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        print(f"[WARN] Could not prepare {env_dir}: {exc}", file=sys.stderr)
        if env_dir.exists() and not env_dir.is_symlink():
            shutil.rmtree(env_dir, ignore_errors=True)
        if moved_old_env and backup_dir.exists():
            try:
                backup_dir.rename(env_dir)
            except OSError as restore_exc:
                print(
                    f"[ERROR] Could not restore the previous environment at {env_dir}: {restore_exc}",
                    file=sys.stderr,
                )
                print(f"[ERROR] The preserved backup remains at {backup_dir}", file=sys.stderr)
        return None


def _candidate_local_envs(root: Path) -> list[Path]:
    candidates: list[Path] = []
    for name in (".venv", "venv", ".env"):
        path = root / name
        if _python_path(path).is_file():
            candidates.append(path)
    return candidates


def _candidate_portable_pythons(root: Path) -> list[Path]:
    """Find an explicitly bundled interpreter without searching the whole disk.

    A project may ship a runtime under ``runtime/`` or ``.runtime/``.  Check
    common CPython layouts on all supported platforms, including versioned
    python-build-standalone executables.  Every candidate is later validated
    for Python >= 3.10 and working Tk before it can be selected.
    """
    runtime_roots = (root / "runtime", root / ".runtime", root / "python")
    names: list[Path] = []
    if os.name == "nt":
        names.extend((root / "python.exe",))
        for base in runtime_roots:
            names.extend((base / "python.exe", base / "python" / "python.exe"))
    else:
        for base in runtime_roots:
            bin_dirs = (base / "bin", base / "python" / "bin")
            for bin_dir in bin_dirs:
                names.extend(
                    bin_dir / executable
                    for executable in (
                        "python",
                        "python3",
                        "python3.14",
                        "python3.13",
                        "python3.12",
                        "python3.11",
                        "python3.10",
                    )
                )
    return list(dict.fromkeys(path for path in names if path.is_file()))


def _user_runtime_dir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "GdriveDownloader" / "venv"


def _prepare(base_python: Path, root: Path) -> Path | None:
    # Reuse local environments first, including environments created manually.
    # A failed environment is repaired below instead of being trusted blindly.
    for env_dir in _candidate_local_envs(root):
        executable = _python_path(env_dir)
        if not _is_python_usable(executable):
            continue
        if _install_requirements(executable, root) and _has_required_imports(executable):
            return executable
        if _has_required_imports(executable):
            print("[WARN] Dependency update failed; using the existing working environment.", file=sys.stderr)
            return executable

    # A bundled/portable interpreter is useful when a user placed one beside the
    # project. It can run directly, but dependencies are still installed/verified.
    for executable in _candidate_portable_pythons(root):
        if _is_python_usable(executable):
            if _install_requirements(executable, root) and _has_required_imports(executable):
                return executable
            if _has_required_imports(executable):
                return executable

    # Prefer an isolated project-local environment for normal writable folders.
    for env_dir in (root / ".venv", _user_runtime_dir()):
        try:
            executable = _create_or_repair_venv(base_python, env_dir, root)
        except OSError as exc:
            print(f"[WARN] Cannot use runtime folder {env_dir}: {exc}", file=sys.stderr)
            continue
        if executable:
            return executable

    # Last resort: use the validated system interpreter if its dependencies are
    # already installed. This keeps offline launches working without hiding errors.
    if _is_python_usable(base_python) and _has_required_imports(base_python):
        print("[WARN] Using the system Python because a local environment could not be prepared.", file=sys.stderr)
        return base_python
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Prepare the GdriveDownloader Python runtime.")
    parser.add_argument("--print-python", action="store_true", help="print the selected interpreter path")
    args = parser.parse_args()
    root = _project_root()
    selected = _prepare(Path(sys.executable).resolve(), root)
    if selected is None:
        print("[ERROR] Could not prepare a working Python environment.", file=sys.stderr)
        print("[ERROR] Install Python 3.10+ with Tkinter and check internet/package permissions.", file=sys.stderr)
        return 1
    if args.print_python:
        print(str(selected))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
