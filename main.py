"""Entry point for Google Drive Bulk Downloader."""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk

from gdrive_dl.shortcuts import (
    APP_USER_MODEL_ID,
    create_desktop_shortcut,
    create_start_menu_shortcut,
)


def _enable_windows_integration() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def main() -> None:
    if "--create-shortcuts" in sys.argv:
        create_desktop_shortcut()
        create_start_menu_shortcut()
        if "--quiet" in sys.argv:
            return

    _enable_windows_integration()
    from gui.app import GdriveDownloaderApp

    root = tk.Tk()
    GdriveDownloaderApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
