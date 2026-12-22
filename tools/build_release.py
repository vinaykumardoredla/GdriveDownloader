"""Cross-platform portable release builder for Windows, macOS, and Linux.

Outputs (inside dist/):
- Portable folder: dist/GdriveDownloader/ (with portable.flag & .app_manifest.json)
- Portable archive:
    - Windows: GdriveDownloader-v<ver>-Windows-<arch>-Portable.zip
    - macOS:   GdriveDownloader-v<ver>-macOS-<arch>-Portable.zip
    - Linux:   GdriveDownloader-v<ver>-Linux-<arch>-Portable.tar.gz
- SHA256SUMS.txt covering the portable archive
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gdrive_dl.app_info import APP_NAME, APP_VERSION, DEFAULT_GITHUB_REPO, PORTABLE_FLAG_NAME
from gdrive_dl.updater import write_folder_manifest

BUILD_DIR = ROOT / "build"
DIST_DIR = ROOT / "dist"
ASSETS_DIR = ROOT / "assets"
ICON_ICO = ASSETS_DIR / "app_icon.ico"
ICON_PNG = ASSETS_DIR / "app_icon.png"
ICON_ICNS = ASSETS_DIR / "app_icon.icns"

EXCLUDES = [
    "numpy",
    "pandas",
    "scipy",
    "matplotlib",
    "cv2",
    "torch",
    "tensorflow",
    "ctranslate2",
    "faster_whisper",
    "av",
    "PIL",
    "google",
    "googleapiclient",
    "pytest",
    "unittest",
    "IPython",
    "miniaudio",
    "aiohttp",
    "httpx",
    "keyring",
    "cryptography",
    "fsspec",
    "huggingface_hub",
]


def _run(cmd: list[str]) -> None:
    print("+", " ".join(cmd))
    subprocess.run(cmd, cwd=str(ROOT), check=True)


def _detect_arch() -> str:
    m = platform.machine().lower()
    if "arm" in m or "aarch" in m:
        return "arm64"
    return "x64"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _zip_directory(src_dir: Path, zip_path: Path, root_prefix: str = "") -> None:
    """Create a zip archive preserving Unix executable mode bits."""
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(src_dir.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(src_dir).as_posix()
            arc = f"{root_prefix}/{rel}" if root_prefix else rel
            info = zipfile.ZipInfo.from_file(file_path, arcname=arc)
            info.compress_type = zipfile.ZIP_DEFLATED
            if os.name != "nt":
                mode = file_path.stat().st_mode
                info.external_attr = (mode & 0xFFFF) << 16
            with open(file_path, "rb") as fh:
                zf.writestr(info, fh.read())


def _tar_gz_directory(src_dir: Path, tar_path: Path, root_prefix: str = "GdriveDownloader") -> None:
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.add(src_dir, arcname=root_prefix)


def _write_helper_scripts(app_out_dir: Path) -> None:
    """Add friendly zero-dependency helper scripts inside portable folders."""
    (app_out_dir / PORTABLE_FLAG_NAME).write_text(
        "Portable mode enabled: settings are stored in ./data/\n", encoding="utf-8"
    )
    if sys.platform == "win32":
        # Windows shortcuts are built directly into the app (Settings -> Shortcuts)
        # using in-process COM so users never see a black cmd.exe window flash.
        pass
    elif sys.platform == "darwin":
        note = app_out_dir / "README-macOS.txt"
        note.write_text(
            f"{APP_NAME} (macOS Portable)\n"
            "================================\n"
            "1. First time opening: right-click GdriveDownloader.app -> Open -> Open\n"
            "   (macOS Gatekeeper prompts once for unsigned open-source apps).\n"
            "2. If macOS says the app is damaged, run this once in Terminal:\n"
            "   xattr -cr \"GdriveDownloader.app\"\n"
            "3. Settings are kept right beside the app inside ./data/ (portable mode).\n",
            encoding="utf-8",
        )
    else:
        add_sh = app_out_dir / "Add_Shortcut.sh"
        add_sh.write_text(
            "#!/bin/sh\n"
            "DIR=\"$(cd \"$(dirname \"$0\")\" && pwd)\"\n"
            "\"$DIR/GdriveDownloader\" --create-shortcuts --quiet\n"
            "echo \"Added Desktop and Application Menu shortcut!\"\n",
            encoding="utf-8",
        )
        add_sh.chmod(add_sh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def main() -> None:
    parser = argparse.ArgumentParser(description="Build portable GdriveDownloader packages.")
    parser.add_argument("--version", default=APP_VERSION, help="Version string (without leading v)")
    parser.add_argument("--repo", default=DEFAULT_GITHUB_REPO, help="GitHub repo slug (owner/repo)")
    parser.add_argument("--arch", default=_detect_arch(), help="Target arch tag (x64 or arm64)")
    args = parser.parse_args()

    version = args.version.strip().lstrip("vV")
    repo = args.repo.strip()
    arch = args.arch.strip().lower()

    # 1. Regenerate icons
    _run([sys.executable, str(ROOT / "tools" / "generate_icon.py")])

    # 2. Clean build/dist dirs
    for p in (BUILD_DIR, DIST_DIR):
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    # 3. Write release_info.json into build/ (keeps source tree clean!)
    release_info_path = BUILD_DIR / "release_info.json"
    release_info_path.write_text(
        json.dumps({"version": version, "github_repo": repo}, indent=2), encoding="utf-8"
    )

    sep = os.pathsep  # ';' on Windows, ':' on macOS/Linux
    icon_arg = str(ICON_ICO) if sys.platform == "win32" else (
        str(ICON_ICNS) if (sys.platform == "darwin" and ICON_ICNS.exists()) else str(ICON_PNG)
    )

    app_cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name",
        "GdriveDownloader",
        "--icon",
        icon_arg,
        "--add-data",
        f"{ICON_ICO}{sep}assets",
        "--add-data",
        f"{ICON_PNG}{sep}assets",
        "--add-data",
        f"{release_info_path}{sep}assets",
        "--hidden-import",
        "bs4",
        "--hidden-import",
        "requests",
        "--hidden-import",
        "urllib3",
        "--workpath",
        str(BUILD_DIR / "app"),
        "--specpath",
        str(BUILD_DIR),
        "--distpath",
        str(DIST_DIR),
    ]
    if sys.platform == "darwin" and ICON_ICNS.exists():
        app_cmd.extend(["--add-data", f"{ICON_ICNS}{sep}assets"])
    if sys.platform == "win32":
        app_cmd.extend(["--hidden-import", "win32com.client"])
    for mod in EXCLUDES:
        app_cmd.extend(["--exclude-module", mod])
    app_cmd.append(str(ROOT / "main.py"))
    _run(app_cmd)

    # 4. Prepare portable folder + helpers + .app_manifest.json
    if sys.platform == "darwin":
        bundle = DIST_DIR / "GdriveDownloader.app"
        if not bundle.exists():
            raise RuntimeError(f"Expected macOS bundle missing: {bundle}")
        portable_dir = DIST_DIR / "GdriveDownloader-Portable"
        portable_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(bundle), str(portable_dir / "GdriveDownloader.app"))
        _write_helper_scripts(portable_dir)
        write_folder_manifest(portable_dir, version)
        archive_path = DIST_DIR / f"GdriveDownloader-v{version}-macOS-{arch}-Portable.zip"
        _zip_directory(portable_dir, archive_path, root_prefix="GdriveDownloader")
        app_out_dir = portable_dir
    elif sys.platform == "win32":
        app_out_dir = DIST_DIR / "GdriveDownloader"
        if not (app_out_dir / "GdriveDownloader.exe").exists():
            raise RuntimeError("Expected GdriveDownloader.exe missing!")
        _write_helper_scripts(app_out_dir)
        write_folder_manifest(app_out_dir, version)
        archive_path = DIST_DIR / f"GdriveDownloader-v{version}-Windows-{arch}-Portable.zip"
        _zip_directory(app_out_dir, archive_path, root_prefix="GdriveDownloader")
    else:
        app_out_dir = DIST_DIR / "GdriveDownloader"
        if not (app_out_dir / "GdriveDownloader").exists():
            raise RuntimeError("Expected Linux GdriveDownloader binary missing!")
        _write_helper_scripts(app_out_dir)
        write_folder_manifest(app_out_dir, version)
        archive_path = DIST_DIR / f"GdriveDownloader-v{version}-Linux-{arch}-Portable.tar.gz"
        _tar_gz_directory(app_out_dir, archive_path, root_prefix="GdriveDownloader")

    artifacts = [archive_path]

    # 5. Write SHA256SUMS.txt
    sums_lines = [f"{_sha256_file(art)}  {art.name}" for art in artifacts if art.exists()]
    sums_path = DIST_DIR / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    print("\n=== RELEASE BUILD COMPLETE ===")
    for art in artifacts + [sums_path]:
        mb = art.stat().st_size / (1024 * 1024)
        print(f"  {art.name}  ({mb:.2f} MB)")


if __name__ == "__main__":
    main()
