"""Create, inspect, auto-repair (on folder move), and remove Desktop & App-List shortcuts.

Supports Windows (.lnk via in-process COM), Linux (.desktop), and macOS (real .app bundle / .command).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from typing import Optional

from .app_info import (
    APP_ID,
    APP_NAME,
    APP_VERSION,
    get_macos_app_bundle,
    get_portable_root,
    get_resource_path,
)

APP_DISPLAY_NAME = APP_NAME
APP_SHORT_DESCRIPTION = "Download publicly shared Google Drive folders and files with safe resume"
APP_USER_MODEL_ID = "GdriveDownloader.DesktopApp.1"


def get_app_resource_path(relative_path: str) -> Path:
    """Backward-compatible wrapper around app_info.get_resource_path."""
    return get_resource_path(relative_path)


def get_current_project_root() -> Path:
    """Return the normalized current root folder of this app/project."""
    return get_portable_root().resolve()


def _norm_dir(value: str | Path) -> str:
    if not value:
        return ""
    raw = str(value).strip().strip('"').strip("'")
    if not raw:
        return ""
    return os.path.normcase(os.path.normpath(os.path.abspath(raw)))


def _get_desktop_dir() -> Path:
    user_profile = os.environ.get("USERPROFILE") or str(Path.home())
    desktop = Path(user_profile) / "Desktop"
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "Desktop")
                expanded = os.path.expandvars(str(val))
                if expanded:
                    desktop = Path(expanded)
        except OSError:
            pass
    elif sys.platform != "darwin":
        xdg_desk = os.environ.get("XDG_DESKTOP_DIR")
        if xdg_desk:
            desktop = Path(xdg_desk)
    return desktop


def get_desktop_shortcut_path() -> Path:
    desktop = _get_desktop_dir()
    if sys.platform == "win32":
        return desktop / f"{APP_DISPLAY_NAME}.lnk"
    if sys.platform == "darwin":
        return desktop / f"{APP_DISPLAY_NAME}.app"
    return desktop / f"{APP_ID.lower()}.desktop"


def get_start_menu_shortcut_path() -> Path:
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return (
            Path(appdata)
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs"
            / f"{APP_DISPLAY_NAME}.lnk"
        )
    if sys.platform == "darwin":
        return Path.home() / "Applications" / f"{APP_DISPLAY_NAME}.app"
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data) if xdg_data else Path.home() / ".local" / "share"
    return base / "applications" / f"{APP_ID.lower()}.desktop"


def get_launch_target() -> tuple[str, str, str, str]:
    """Return (target_exe, arguments, working_dir, icon_path) for creating shortcuts."""
    icon_name = "app_icon.ico" if sys.platform == "win32" else (
        "app_icon.icns" if sys.platform == "darwin" else "app_icon.png"
    )
    icon = get_resource_path(os.path.join("assets", icon_name))
    if getattr(sys, "frozen", False):
        exe = str(Path(sys.executable).resolve())
        workdir = str(Path(sys.executable).resolve().parent)
        icon_loc = str(icon) if icon.exists() else exe
        return exe, "", workdir, icon_loc

    py_exe = Path(sys.executable)
    if sys.platform == "win32":
        pythonw = py_exe.with_name("pythonw.exe")
        target = str(pythonw if pythonw.exists() else py_exe)
    else:
        target = str(py_exe)
    root_dir = get_current_project_root()
    main_py = str(root_dir / "main.py")
    workdir = str(root_dir)
    icon_loc = str(icon) if icon.exists() else target
    return target, f'"{main_py}"', workdir, icon_loc


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _hidden_subprocess_kwargs() -> dict[str, object]:
    """Ensure Windows never flashes a blank cmd/PowerShell/conhost window."""
    if sys.platform != "win32":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        "startupinfo": si,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }


def _run_with_windows_shell(fn):
    """Run `fn(shell)` inside a single COM session, releasing all COM refs before CoUninitialize()."""
    import pythoncom  # type: ignore
    import win32com.client  # type: ignore

    pythoncom.CoInitialize()
    try:
        shell = win32com.client.Dispatch("WScript.Shell")
        try:
            return fn(shell)
        finally:
            del shell
    finally:
        try:
            pythoncom.CoUninitialize()
        except Exception:
            pass


def _read_windows_shortcut(lnk_path: Path, shell=None) -> Optional[dict[str, str]]:
    """Read an existing Windows .lnk shortcut's target fields.

    pywin32 is optional for the source distribution.  Use COM in-process when it
    is available, but keep a PowerShell COM fallback so shortcut detection and
    move-repair also work on a clean Python installation (including CI).
    """
    if sys.platform != "win32" or not lnk_path.is_file():
        return None

    def _do(sh):
        sc = sh.CreateShortcut(str(lnk_path))
        try:
            return {
                "target": str(sc.TargetPath or ""),
                "arguments": str(sc.Arguments or ""),
                "working_dir": str(sc.WorkingDirectory or ""),
                "icon": str(sc.IconLocation or ""),
            }
        finally:
            del sc

    try:
        return _do(shell) if shell is not None else _run_with_windows_shell(_do)
    except Exception:
        pass

    # Do not make pywin32 a hard dependency just to inspect a .lnk.  Windows
    # ships WScript.Shell with PowerShell, and JSON avoids delimiter/path parsing
    # bugs for spaces, apostrophes, and non-ASCII paths.
    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if not powershell:
        return None
    script = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut("
        + _ps_quote(str(lnk_path))
        + "); "
        "[pscustomobject]@{target=[string]$s.TargetPath; "
        "arguments=[string]$s.Arguments; "
        "working_dir=[string]$s.WorkingDirectory; "
        "icon=[string]$s.IconLocation} | ConvertTo-Json -Compress"
    )
    try:
        result = subprocess.run(
            [
                powershell,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ],
            text=True,
            timeout=10,
            check=False,
            **{
                **_hidden_subprocess_kwargs(),
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
            },
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None
        value = json.loads(result.stdout)
        if not isinstance(value, dict):
            return None
        return {
            key: str(value.get(key) or "")
            for key in ("target", "arguments", "working_dir", "icon")
        }
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None


def _create_windows_shortcut(
    lnk_path: Path,
    target_path: str,
    arguments: str,
    working_dir: str,
    icon_path: str,
    description: str = APP_SHORT_DESCRIPTION,
    shell=None,
) -> None:
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    # In-process COM (pywin32): zero subprocess, instant, never flashes a console window.
    try:
        def _do(sh):
            sc = sh.CreateShortcut(str(lnk_path))
            try:
                sc.TargetPath = target_path
                sc.Arguments = arguments
                sc.WorkingDirectory = working_dir
                sc.Description = description
                if icon_path:
                    sc.IconLocation = f"{icon_path},0"
                sc.Save()
            finally:
                del sc

        if shell is not None:
            _do(shell)
        else:
            _run_with_windows_shell(_do)
        return
    except Exception:
        pass

    ps_script = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut("
        + _ps_quote(str(lnk_path))
        + "); "
        f"$s.TargetPath = {_ps_quote(target_path)}; "
        f"$s.Arguments = {_ps_quote(arguments)}; "
        f"$s.WorkingDirectory = {_ps_quote(working_dir)}; "
        f"$s.Description = {_ps_quote(description)}; "
    )
    if icon_path:
        ps_script += f"$s.IconLocation = {_ps_quote(icon_path + ',0')}; "
    ps_script += "$s.Save()"
    subprocess.run(
        [
            "powershell",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            ps_script,
        ],
        check=True,
        **_hidden_subprocess_kwargs(),
    )


def _create_linux_desktop_entry(entry_path: Path) -> None:
    root_dir = get_current_project_root()
    icon = get_resource_path(os.path.join("assets", "app_icon.png"))
    run_sh = root_dir / "Run_Linux.sh"
    if not getattr(sys, "frozen", False) and run_sh.is_file():
        exec_line = f'"{run_sh}"'
        workdir = str(root_dir)
    else:
        target, args, workdir, _ = get_launch_target()
        exec_line = f'"{target}" {args}'.strip() if args else f'"{target}"'

    entry_path.parent.mkdir(parents=True, exist_ok=True)
    content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={APP_DISPLAY_NAME}\n"
        f"Comment={APP_SHORT_DESCRIPTION}\n"
        f"Exec={exec_line}\n"
        f"Path={workdir}\n"
        f"Icon={icon}\n"
        "Terminal=false\n"
        "Categories=Utility;Network;\n"
        "StartupWMClass=Tk\n"
    )
    entry_path.write_text(content, encoding="utf-8", newline="\n")
    entry_path.chmod(entry_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _read_linux_desktop_entry(entry_path: Path) -> Optional[dict[str, str]]:
    if not entry_path.is_file():
        return None
    try:
        text = entry_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    info: dict[str, str] = {"exec": "", "path": "", "icon": ""}
    for line in text.splitlines():
        if line.startswith("Exec="):
            info["exec"] = line[5:].strip()
        elif line.startswith("Path="):
            info["path"] = line[5:].strip()
        elif line.startswith("Icon="):
            info["icon"] = line[5:].strip()
    return info


def _build_macos_app_bundle(bundle_path: Path) -> None:
    """Create a real macOS .app bundle pointing to the current project folder with app_icon.icns."""
    root_dir = get_current_project_root()
    frozen_bundle = get_macos_app_bundle()
    if frozen_bundle is not None:
        bundle_path.parent.mkdir(parents=True, exist_ok=True)
        if bundle_path.exists() or bundle_path.is_symlink():
            if bundle_path.is_symlink() or bundle_path.is_file():
                bundle_path.unlink()
            else:
                shutil.rmtree(bundle_path)
        os.symlink(str(frozen_bundle), str(bundle_path))
        return

    # Plain source project: create a real .app bundle (never a bare text file named .app!).
    if bundle_path.exists() or bundle_path.is_symlink():
        if bundle_path.is_symlink() or bundle_path.is_file():
            bundle_path.unlink()
        else:
            shutil.rmtree(bundle_path)

    macos_dir = bundle_path / "Contents" / "MacOS"
    res_dir = bundle_path / "Contents" / "Resources"
    macos_dir.mkdir(parents=True, exist_ok=True)
    res_dir.mkdir(parents=True, exist_ok=True)

    icon_src = get_resource_path(os.path.join("assets", "app_icon.icns"))
    if icon_src.is_file():
        shutil.copy2(icon_src, res_dir / "app_icon.icns")

    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key>
    <string>{APP_DISPLAY_NAME}</string>
    <key>CFBundleDisplayName</key>
    <string>{APP_DISPLAY_NAME}</string>
    <key>CFBundleIdentifier</key>
    <string>com.gdrivedownloader.app</string>
    <key>CFBundleVersion</key>
    <string>{APP_VERSION}</string>
    <key>CFBundleShortVersionString</key>
    <string>{APP_VERSION}</string>
    <key>CFBundleExecutable</key>
    <string>launch</string>
    <key>CFBundleIconFile</key>
    <string>app_icon</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>NSHighResolutionCapable</key>
    <true/>
</dict>
</plist>
"""
    (bundle_path / "Contents" / "Info.plist").write_text(plist, encoding="utf-8", newline="\n")

    run_cmd = root_dir / "Run_macOS.command"
    if run_cmd.is_file():
        launch_body = f'#!/usr/bin/env bash\n# PROJECT_ROOT={root_dir}\nexec "{run_cmd}"\n'
    else:
        target, args, _, _ = get_launch_target()
        launch_body = f'#!/usr/bin/env bash\n# PROJECT_ROOT={root_dir}\ncd "{root_dir}" || exit 1\nexec "{target}" {args}\n'

    launch_script = macos_dir / "launch"
    launch_script.write_text(launch_body, encoding="utf-8", newline="\n")
    launch_script.chmod(launch_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _read_macos_shortcut_root(bundle_path: Path) -> Optional[str]:
    if bundle_path.is_symlink():
        try:
            target = Path(os.readlink(bundle_path)).resolve()
            return str(target.parent) if target.suffix == ".app" else str(target)
        except OSError:
            return ""
    launch_script = bundle_path / "Contents" / "MacOS" / "launch"
    if not launch_script.is_file():
        return None
    try:
        text = launch_script.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.search(r"^#\s*PROJECT_ROOT=(.+)$", text, re.MULTILINE)
    if m:
        return m.group(1).strip()
    m2 = re.search(r'exec\s+"([^"]+)"', text)
    if m2:
        return str(Path(m2.group(1)).parent)
    return ""


def _shortcut_points_to_current(
    slot_path: Path, platform_override: Optional[str] = None, win_shell=None
) -> tuple[bool, bool, str]:
    """Inspect a shortcut path -> (exists, is_current, recorded_dir)."""
    plat = platform_override or sys.platform
    if not (slot_path.exists() or slot_path.is_symlink()):
        return False, False, ""

    cur_root = _norm_dir(get_current_project_root())

    if plat == "win32":
        info = _read_windows_shortcut(slot_path, shell=win_shell)
        if info is None:
            return True, False, ""
        recorded_dir = info.get("working_dir", "")
        target, args, workdir, icon = get_launch_target()
        norm_workdir = _norm_dir(recorded_dir)
        norm_args = os.path.normcase(info.get("arguments", "").strip())
        expected_args = os.path.normcase(args.strip())
        norm_icon = os.path.normcase(info.get("icon", "").split(",", 1)[0].strip().strip('"'))
        expected_icon = os.path.normcase(icon.strip().strip('"'))
        norm_target = os.path.normcase(info.get("target", "").strip().strip('"'))
        expected_target = os.path.normcase(target.strip().strip('"'))
        is_current = (
            norm_workdir == _norm_dir(workdir)
            and norm_args == expected_args
            and norm_target == expected_target
            and (not expected_icon or norm_icon == expected_icon)
        )
        return True, is_current, recorded_dir

    if plat == "darwin":
        recorded_dir = _read_macos_shortcut_root(slot_path)
        if recorded_dir is None:
            return True, False, ""
        return True, _norm_dir(recorded_dir) == cur_root, recorded_dir

    # Linux .desktop
    info = _read_linux_desktop_entry(slot_path)
    if info is None:
        return True, False, ""
    recorded_dir = info.get("path", "")
    expected_icon = str(get_resource_path(os.path.join("assets", "app_icon.png")))
    is_current = (
        _norm_dir(recorded_dir) == cur_root
        and os.path.normpath(info.get("icon", "")) == os.path.normpath(expected_icon)
    )
    return True, is_current, recorded_dir


def get_local_shortcut_path() -> Path:
    root = get_current_project_root()
    if sys.platform == "win32":
        return root / f"{APP_DISPLAY_NAME}.lnk"
    if sys.platform == "darwin":
        return root / f"{APP_DISPLAY_NAME}.app"
    return root / f"{APP_DISPLAY_NAME}.desktop"


def quick_shortcut_exists() -> dict[str, bool]:
    """Ultra-light pure stat check (~0.05 ms, zero COM/subprocess/file parsing)."""
    d = get_desktop_shortcut_path()
    s = get_start_menu_shortcut_path()
    l = get_local_shortcut_path()
    return {
        "desktop": d.exists() or d.is_symlink(),
        "start_menu": s.exists() or s.is_symlink(),
        "local": l.exists() or l.is_symlink(),
    }


def _path_stat_sig(path: Path) -> tuple[bool, int, int]:
    """Return lightweight (exists, size, mtime_ns) without opening the file."""
    try:
        st = os.lstat(path)
        return (True, int(st.st_size), int(st.st_mtime_ns))
    except OSError:
        return (False, 0, 0)


def get_shortcut_fingerprint() -> tuple[str, tuple[bool, int, int], tuple[bool, int, int], tuple[bool, int, int]]:
    """Ultra-fast metadata fingerprint for change detection (zero COM, zero file reads).

    Used by the running app's background monitor so COM/file inspection only runs
    when a shortcut file actually changes or the project folder moves.
    """
    cur_dir = _norm_dir(get_current_project_root())
    d_sig = _path_stat_sig(get_desktop_shortcut_path())
    s_sig = _path_stat_sig(get_start_menu_shortcut_path())
    l_sig = _path_stat_sig(get_local_shortcut_path())
    # For macOS .app bundle directories, also stat Contents/MacOS/launch when present.
    if sys.platform == "darwin":
        for attr, p in (("d", get_desktop_shortcut_path()), ("s", get_start_menu_shortcut_path()), ("l", get_local_shortcut_path())):
            launch = p / "Contents" / "MacOS" / "launch"
            if launch.exists():
                lsig = _path_stat_sig(launch)
                if attr == "d":
                    d_sig = lsig
                elif attr == "s":
                    s_sig = lsig
                else:
                    l_sig = lsig
    return (cur_dir, d_sig, s_sig, l_sig)


def _apply_linux_launcher_icon() -> None:
    if sys.platform == "win32" or sys.platform == "darwin":
        return
    launcher = get_current_project_root() / "Run_Linux.sh"
    icon = get_resource_path(os.path.join("assets", "app_icon.png"))
    if launcher.is_file() and icon.is_file() and shutil.which("gio"):
        try:
            subprocess.run(
                ["gio", "set", "-t", "string", str(launcher), "metadata::custom-icon", f"file://{icon}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
        except Exception:
            pass


def _apply_macos_launcher_icon() -> None:
    if sys.platform != "darwin":
        return
    launcher = get_current_project_root() / "Run_macOS.command"
    icon = get_resource_path(os.path.join("assets", "app_icon.png"))
    if launcher.is_file() and icon.is_file() and shutil.which("osascript"):
        try:
            jxa = (
                'ObjC.import("AppKit");'
                "function run(argv){"
                "var img=$.NSImage.alloc.initWithContentsOfFile(argv[0]);"
                "if(img){$.NSWorkspace.sharedWorkspace.setIconForFileOptions(img,argv[1],0);}"
                "}"
            )
            subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", jxa, str(icon), str(launcher)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
        except Exception:
            pass


def _mark_linux_desktop_trusted(entry_path: Path) -> None:
    if sys.platform != "win32" and sys.platform != "darwin" and shutil.which("gio"):
        try:
            subprocess.run(
                ["gio", "set", str(entry_path), "metadata::trusted", "true"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
        except Exception:
            pass


def create_desktop_shortcut() -> Path:
    path = get_desktop_shortcut_path()
    if sys.platform == "win32":
        target, args, workdir, icon = get_launch_target()
        _create_windows_shortcut(path, target, args, workdir, icon)
    elif sys.platform == "darwin":
        _build_macos_app_bundle(path)
    else:
        _create_linux_desktop_entry(path)
        _mark_linux_desktop_trusted(path)
    return path


def _refresh_linux_desktop_db() -> None:
    if sys.platform != "win32" and sys.platform != "darwin" and shutil.which("update-desktop-database"):
        xdg_data = os.environ.get("XDG_DATA_HOME")
        apps_dir = Path(xdg_data) if xdg_data else Path.home() / ".local" / "share"
        apps_dir = apps_dir / "applications"
        try:
            subprocess.run(
                ["update-desktop-database", str(apps_dir)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
        except Exception:
            pass


def create_start_menu_shortcut() -> Path:
    path = get_start_menu_shortcut_path()
    if sys.platform == "win32":
        target, args, workdir, icon = get_launch_target()
        _create_windows_shortcut(path, target, args, workdir, icon)
    elif sys.platform == "darwin":
        _build_macos_app_bundle(path)
    else:
        _create_linux_desktop_entry(path)
        _refresh_linux_desktop_db()
    return path


def create_local_shortcut() -> Path:
    """Create the icon-bearing shortcut right inside the project folder (+ OS launcher icon)."""
    path = get_local_shortcut_path()
    if sys.platform == "win32":
        target, args, workdir, icon = get_launch_target()
        _create_windows_shortcut(path, target, args, workdir, icon)
    elif sys.platform == "darwin":
        _build_macos_app_bundle(path)
        _apply_macos_launcher_icon()
    else:
        _create_linux_desktop_entry(path)
        _mark_linux_desktop_trusted(path)
        _apply_linux_launcher_icon()
    return path


def _remove_path(path: Path) -> bool:
    if path.is_symlink() or path.is_file():
        path.unlink()
        return True
    if path.is_dir():
        shutil.rmtree(path)
        return True
    return False


def remove_desktop_shortcut() -> bool:
    return _remove_path(get_desktop_shortcut_path())


def remove_start_menu_shortcut() -> bool:
    removed = _remove_path(get_start_menu_shortcut_path())
    if removed:
        _refresh_linux_desktop_db()
    return removed


def remove_local_shortcut() -> bool:
    return _remove_path(get_local_shortcut_path())


def detailed_shortcut_status() -> dict[str, dict[str, object]]:
    """Return existence, freshness, and recorded directory using a single COM session on Windows."""
    d_path = get_desktop_shortcut_path()
    s_path = get_start_menu_shortcut_path()
    l_path = get_local_shortcut_path()

    if sys.platform == "win32":
        try:
            d_exists, d_cur, d_dir, s_exists, s_cur, s_dir, l_exists, l_cur, l_dir = _run_with_windows_shell(
                lambda sh: (
                    *_shortcut_points_to_current(d_path, win_shell=sh),
                    *_shortcut_points_to_current(s_path, win_shell=sh),
                    *_shortcut_points_to_current(l_path, win_shell=sh),
                )
            )
        except Exception:
            d_exists, d_cur, d_dir = _shortcut_points_to_current(d_path)
            s_exists, s_cur, s_dir = _shortcut_points_to_current(s_path)
            l_exists, l_cur, l_dir = _shortcut_points_to_current(l_path)
    else:
        d_exists, d_cur, d_dir = _shortcut_points_to_current(d_path)
        s_exists, s_cur, s_dir = _shortcut_points_to_current(s_path)
        l_exists, l_cur, l_dir = _shortcut_points_to_current(l_path)

    return {
        "desktop": {"path": d_path if d_exists else None, "exists": d_exists, "is_current": d_cur, "target_dir": d_dir},
        "start_menu": {"path": s_path if s_exists else None, "exists": s_exists, "is_current": s_cur, "target_dir": s_dir},
        "local": {"path": l_path if l_exists else None, "exists": l_exists, "is_current": l_cur, "target_dir": l_dir},
    }


def sync_existing_shortcuts_if_moved() -> list[str]:
    """Detect any existing shortcut pointing to an old/moved folder and update it automatically.

    Uses a single COM session on Windows for speed and only updates shortcuts that ALREADY exist.
    """
    updated: list[str] = []
    menu_label = "Start Menu" if sys.platform == "win32" else "App List"
    d_path = get_desktop_shortcut_path()
    s_path = get_start_menu_shortcut_path()
    l_path = get_local_shortcut_path()

    if sys.platform == "win32":
        target, args, workdir, icon = get_launch_target()
        try:
            def _sync(sh):
                fixed: list[str] = []
                for label, path in (("Desktop", d_path), (menu_label, s_path), ("Folder", l_path)):
                    exists, is_cur, _ = _shortcut_points_to_current(path, win_shell=sh)
                    if exists and not is_cur:
                        _create_windows_shortcut(path, target, args, workdir, icon, shell=sh)
                        fixed.append(label)
                return fixed

            return _run_with_windows_shell(_sync)
        except Exception:
            pass

    status = detailed_shortcut_status()
    if status["desktop"]["exists"] and not status["desktop"]["is_current"]:
        create_desktop_shortcut()
        updated.append("Desktop")
    if status["start_menu"]["exists"] and not status["start_menu"]["is_current"]:
        create_start_menu_shortcut()
        updated.append(menu_label)
    if status["local"]["exists"] and not status["local"]["is_current"]:
        create_local_shortcut()
        updated.append("Folder")
    return updated
