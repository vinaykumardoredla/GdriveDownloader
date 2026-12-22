"""Modern monochrome Black & White Tkinter/ttk GUI focused on usability, discoverability, responsiveness, and smooth interaction."""

from __future__ import annotations

from datetime import datetime
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Optional
import webbrowser

from gdrive_dl.app_info import (
    get_release_info,
    is_portable_mode,
    normalize_repo_slug,
)
from gdrive_dl.drive_client import DriveClient
from gdrive_dl.engine import DownloadEngine, clear_session, export_report
from gdrive_dl.integrity import detect_hardware_profile
from gdrive_dl.models import (
    AppSettings,
    ConflictPolicy,
    DownloadItem,
    EngineEvent,
    ItemKind,
    ItemStatus,
    WORKSPACE_EXPORT_OPTIONS,
    load_settings,
    save_settings,
)
from gdrive_dl.path_utils import (
    format_bytes,
    format_duration,
    get_default_downloads_dir,
    get_free_disk_bytes,
    safe_resolve_dest_path,
    strip_fs_prefix,
)
from gdrive_dl.shortcuts import (
    APP_DISPLAY_NAME,
    create_desktop_shortcut,
    create_local_shortcut,
    create_start_menu_shortcut,
    detailed_shortcut_status,
    get_app_resource_path,
    get_current_project_root,
    get_shortcut_fingerprint,
    remove_desktop_shortcut,
    remove_local_shortcut,
    remove_start_menu_shortcut,
    sync_existing_shortcuts_if_moved,
)
from gdrive_dl.state_store import StateStore, has_state_db, inspect_task_progress
from gdrive_dl.updater import (
    UpdateError,
    UpdateInfo,
    check_for_repo_updates,
    check_for_updates,
    download_and_verify_update,
    launch_detached_updater,
)
from gdrive_dl.url_parser import parse_urls_from_text
from gui.theme import (
    ThemePalette,
    apply_windows_titlebar_theme,
    configure_ttk_styles,
    next_theme_mode,
    resolve_palette,
    theme_button_label,
)
from gui.widgets import FilterPill, ToastBanner

URL_PLACEHOLDER = "Paste a Google Drive folder or file link here (one per line for multiple links)..."

POLICY_CHOICES: list[tuple[str, str]] = [
    ("Keep finished files & resume partial downloads (Recommended)", ConflictPolicy.SMART_RESUME.value),
    ("Skip any file that already exists", ConflictPolicy.SKIP_EXISTING.value),
    ("Download everything again (replace existing)", ConflictPolicy.OVERWRITE.value),
]
POLICY_LABEL_TO_VAL = {lbl: val for lbl, val in POLICY_CHOICES}
POLICY_VAL_TO_LABEL = {val: lbl for lbl, val in POLICY_CHOICES}

STATUS_LABELS: dict[str, str] = {
    "pending": "◷ Waiting",
    "downloading": "↓ Downloading…",
    "paused": "‖ Paused",
    "done": "✓ Saved",
    "failed": "✕ Failed",
    "quota_exceeded": "⚠ Daily limit",
    "access_denied": "⊘ Private link",
    "not_found": "○ Not found",
    "skipped": "— Skipped",
    "unsupported": "↗ Link saved",
}

ATTENTION_STATUSES = {"failed", "quota_exceeded", "access_denied", "not_found"}
WAITING_STATUSES = {"pending", "paused", "downloading"}


def _friendly_note(item: DownloadItem) -> str:
    err = (item.last_error or "").strip()
    st = item.status
    if st == ItemStatus.DONE:
        if item.integrity_status == "repaired":
            return "Auto-repaired & SHA-256 verified"
        if "Copied from local duplicate" in err:
            return "Saved (copied locally)"
        if "Skipped existing" in err:
            return "Already on your computer"
        if item.integrity_status == "ok":
            return "Verified"
        return ""
    if st == ItemStatus.QUOTA_EXCEEDED:
        return "Google's 24h download limit reached — try again later"
    if st == ItemStatus.ACCESS_DENIED:
        return "Owner must share as 'Anyone with the link'"
    if st == ItemStatus.NOT_FOUND:
        return "This file was removed or the link changed"
    if st == ItemStatus.UNSUPPORTED:
        return "Google Form/Site — saved a clickable link"
    if st == ItemStatus.PAUSED:
        return "Progress saved — click Resume anytime"
    if st == ItemStatus.SKIPPED:
        return "Skipped by you"
    if not err:
        return ""
    if "TransientNetworkError:" in err:
        return "Connection problem — will retry"
    return err


def _load_window_icon(root: tk.Tk) -> Optional[tk.PhotoImage]:
    ico = get_app_resource_path(os.path.join("assets", "app_icon.ico"))
    if sys.platform == "win32" and ico.exists():
        try:
            root.iconbitmap(default=str(ico))
        except tk.TclError:
            pass
    png = get_app_resource_path(os.path.join("assets", "app_icon.png"))
    if png.exists():
        try:
            img = tk.PhotoImage(file=str(png))
            header_img = img.subsample(8, 8)
            root.iconphoto(True, img)
            return header_img
        except tk.TclError:
            pass
    return None


class ShortcutPromptDialog(tk.Toplevel):
    """Lightweight monochrome prompt shown only when no system shortcuts exist yet."""

    def __init__(self, parent: tk.Misc, palette: ThemePalette, on_done):
        super().__init__(parent)
        self.title("Add App Shortcuts?")
        self.configure(bg=palette.bg_app)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self._on_done = on_done

        menu_name = "Start Menu (App List)" if sys.platform == "win32" else "Application Menu / App List"
        self.var_desktop = tk.BooleanVar(value=True)
        self.var_menu = tk.BooleanVar(value=True)
        self.var_local = tk.BooleanVar(value=True)
        self.var_dismiss = tk.BooleanVar(value=False)

        outer = ttk.Frame(self, style="App.TFrame", padding=16)
        outer.pack(fill="both", expand=True)

        border = tk.Frame(outer, bg=palette.border)
        border.pack(fill="both", expand=True, pady=(0, 12))
        card = ttk.Frame(border, style="Card.TFrame", padding=16)
        card.pack(fill="both", expand=True, padx=1, pady=1)

        ttk.Label(
            card,
            text="No shortcut found yet",
            font=("Segoe UI", 12, "bold"),
            foreground=palette.fg_primary,
        ).pack(anchor="w")
        ttk.Label(
            card,
            text="Create shortcuts with the app icon for easy launching.\n"
                 "If you move this folder later, they update automatically.",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(3, 10))

        ttk.Checkbutton(card, text="Desktop shortcut", variable=self.var_desktop).pack(anchor="w", pady=2)
        ttk.Checkbutton(card, text=menu_name, variable=self.var_menu).pack(anchor="w", pady=2)
        ttk.Checkbutton(
            card,
            text="Icon shortcut inside this project folder",
            variable=self.var_local,
        ).pack(anchor="w", pady=2)

        ttk.Checkbutton(
            card,
            text="Don't ask again",
            variable=self.var_dismiss,
        ).pack(anchor="w", pady=(10, 0))

        btns = ttk.Frame(outer, style="App.TFrame")
        btns.pack(fill="x")
        ttk.Button(btns, text="Not Now", style="Secondary.TButton", command=self._skip).pack(side="right", padx=(8, 0))
        ttk.Button(btns, text="Add Shortcuts", style="Accent.TButton", command=self._accept).pack(side="right")

        self.bind("<Escape>", lambda _e: self._skip())
        self.protocol("WM_DELETE_WINDOW", self._skip)
        self.update_idletasks()
        apply_windows_titlebar_theme(self, palette.is_dark)
        px = parent.winfo_rootx() + max(0, (parent.winfo_width() - self.winfo_width()) // 2)
        py = parent.winfo_rooty() + max(0, (parent.winfo_height() - self.winfo_height()) // 2)
        self.geometry(f"+{max(20, px)}+{max(20, py)}")

    def _skip(self) -> None:
        dismiss = bool(self.var_dismiss.get())
        self.destroy()
        self._on_done(False, False, False, dismiss)

    def _accept(self) -> None:
        add_d = bool(self.var_desktop.get())
        add_m = bool(self.var_menu.get())
        add_l = bool(self.var_local.get())
        dismiss = bool(self.var_dismiss.get())
        self.destroy()
        self._on_done(add_d, add_m, add_l, dismiss)


def _diff_colors(palette: ThemePalette) -> dict[str, str]:
    """IDE-style high-contrast green/amber/red colors for + / ~ / - diff lines."""
    if palette.is_dark:
        return {
            "add_fg": "#66DF8A",
            "add_bg": "#122B1B",
            "chg_fg": "#F5C76B",
            "chg_bg": "#2C2411",
            "rem_fg": "#FF8585",
            "rem_bg": "#351618",
        }
    return {
        "add_fg": "#137333",
        "add_bg": "#E6F4EA",
        "chg_fg": "#8A5300",
        "chg_bg": "#FEF7E0",
        "rem_fg": "#B31412",
        "rem_bg": "#FCE8E6",
    }


def _populate_diff_text(widget: scrolledtext.ScrolledText, info: UpdateInfo, palette: ThemePalette) -> None:
    """Render update notes / repo changes with IDE-style green (+), amber (~), and red (-) highlighting."""
    dc = _diff_colors(palette)
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.tag_configure("diff_add", foreground=dc["add_fg"], background=dc["add_bg"])
    widget.tag_configure("diff_chg", foreground=dc["chg_fg"], background=dc["chg_bg"])
    widget.tag_configure("diff_rem", foreground=dc["rem_fg"], background=dc["rem_bg"])
    widget.tag_configure("hdr_add", foreground=dc["add_fg"], font=("Segoe UI", 9, "bold"))
    widget.tag_configure("hdr_chg", foreground=dc["chg_fg"], font=("Segoe UI", 9, "bold"))
    widget.tag_configure("hdr_rem", foreground=dc["rem_fg"], font=("Segoe UI", 9, "bold"))

    text = info.release_notes or ("Everything is up to date." if not info.has_update else "Bug fixes and improvements.")
    for idx, line in enumerate(text.splitlines()):
        prefix = "\n" if idx > 0 else ""
        stripped = line.lstrip()
        if stripped.startswith("+ "):
            widget.insert("end", prefix + line, "diff_add")
        elif stripped.startswith("- "):
            widget.insert("end", prefix + line, "diff_rem")
        elif stripped.startswith("~ "):
            widget.insert("end", prefix + line, "diff_chg")
        elif stripped.startswith("Added ("):
            widget.insert("end", prefix + line, "hdr_add")
        elif stripped.startswith("Removed ("):
            widget.insert("end", prefix + line, "hdr_rem")
        elif stripped.startswith("Changed"):
            widget.insert("end", prefix + line, "hdr_chg")
        else:
            widget.insert("end", prefix + line)
    widget.configure(state="disabled")


class UpdateDialog(tk.Toplevel):
    """Monochrome dialog with IDE-style green/red +/- diff, live Rescan, and confirmation before updating."""

    def __init__(self, parent: tk.Misc, info: UpdateInfo, palette: ThemePalette, on_apply_callback):
        super().__init__(parent)
        self.palette = palette
        self.configure(bg=palette.bg_app)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.info = info
        self._on_apply = on_apply_callback
        self._cancel_event = threading.Event()
        self._working = False
        self._rescanning = False
        self._closed = False
        self._ui_queue: "queue.Queue" = queue.Queue()
        self._ui_poll_after_id: Optional[str] = None

        outer = ttk.Frame(self, style="App.TFrame", padding=16)
        outer.pack(fill="both", expand=True)

        border = tk.Frame(outer, bg=palette.border)
        border.pack(fill="both", expand=True, pady=(0, 12))
        card = ttk.Frame(border, style="Card.TFrame", padding=14)
        card.pack(fill="both", expand=True, padx=1, pady=1)

        self._headline_var = tk.StringVar()
        self._meta_var = tk.StringVar()
        self._notes_label_var = tk.StringVar()
        self.status_var = tk.StringVar()

        ttk.Label(
            card,
            textvariable=self._headline_var,
            font=("Segoe UI", 12, "bold"),
            foreground=palette.fg_primary,
        ).pack(anchor="w")
        ttk.Label(card, textvariable=self._meta_var, style="Muted.TLabel").pack(anchor="w", pady=(2, 6))

        # Compact IDE-style +N  ~N  -N badge strip
        self._diff_badge_row = tk.Frame(card, bg=palette.bg_card)
        self._diff_badge_row.pack(fill="x", pady=(0, 8))
        dc = _diff_colors(palette)
        self._lbl_add = tk.Label(self._diff_badge_row, bg=dc["add_bg"], fg=dc["add_fg"], font=("Segoe UI", 9, "bold"), padx=7, pady=2)
        self._lbl_chg = tk.Label(self._diff_badge_row, bg=dc["chg_bg"], fg=dc["chg_fg"], font=("Segoe UI", 9, "bold"), padx=7, pady=2)
        self._lbl_rem = tk.Label(self._diff_badge_row, bg=dc["rem_bg"], fg=dc["rem_fg"], font=("Segoe UI", 9, "bold"), padx=7, pady=2)

        ttk.Label(card, textvariable=self._notes_label_var, style="CardTitle.TLabel").pack(anchor="w")
        self._notes = scrolledtext.ScrolledText(
            card,
            height=9,
            width=60,
            wrap="word",
            font=("Consolas", 9),
            bg=palette.bg_input,
            fg=palette.fg_primary,
            insertbackground=palette.fg_primary,
            relief="solid",
            bd=1,
            highlightthickness=0,
        )
        self._notes.pack(fill="both", expand=True, pady=(4, 10))

        self.pb = ttk.Progressbar(
            card, style="MonoMain.Horizontal.TProgressbar", mode="determinate", maximum=100.0
        )
        self.pb.pack(fill="x", pady=(0, 5))
        ttk.Label(card, textvariable=self.status_var, style="Muted.TLabel").pack(anchor="w")

        btns = ttk.Frame(outer, style="App.TFrame")
        btns.pack(fill="x")
        self._btn_view = ttk.Button(
            btns,
            text="View Commit",
            style="Secondary.TButton",
            command=lambda: webbrowser.open(self.info.release_url),
        )
        self._btn_view.pack(side="left")
        self._btn_rescan = ttk.Button(
            btns,
            text="Rescan",
            style="Secondary.TButton",
            command=self._rescan_now,
        )
        self._btn_rescan.pack(side="left", padx=(6, 0))

        self.btn_later = ttk.Button(btns, text="Later", style="Secondary.TButton", command=self._on_cancel)
        self.btn_later.pack(side="right", padx=(8, 0))
        self.btn_update = ttk.Button(
            btns,
            text="Sync & Restart",
            style="Accent.TButton",
            command=self._start_update,
        )
        self.btn_update.pack(side="right")

        self._render_info(info)
        self.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self.update_idletasks()
        apply_windows_titlebar_theme(self, palette.is_dark)
        px = parent.winfo_rootx() + max(0, (parent.winfo_width() - self.winfo_width()) // 2)
        py = parent.winfo_rooty() + max(0, (parent.winfo_height() - self.winfo_height()) // 2)
        self.geometry(f"+{max(20, px)}+{max(20, py)}")
        self._poll_ui_queue()

    def _render_info(self, info: UpdateInfo) -> None:
        self.info = info
        is_repo_sync = info.update_mode == "repo_sync"
        self.title(
            ("Repository Updates Found" if info.has_update else "Up to Date")
            if is_repo_sync
            else ("Update Available" if info.has_update else "Up to Date")
        )
        for lbl in (self._lbl_add, self._lbl_chg, self._lbl_rem):
            lbl.pack_forget()

        if is_repo_sync:
            if info.has_update:
                self._headline_var.set(f"Updates found on {info.repo}")
                self._meta_var.set(f"{info.latest_version}  •  Click Sync & Restart to confirm and apply")
                self._notes_label_var.set("Changes found (+ added, ~ overwritten, - removed):")
                self.btn_update.configure(text="Sync & Restart", state="normal")
            else:
                self._headline_var.set(f"Up to date with {info.repo}")
                self._meta_var.set(f"{info.latest_version}  •  No differences found")
                self._notes_label_var.set("Status:")
                self.btn_update.configure(text="Up to Date", state="disabled")
            if info.added_files:
                self._lbl_add.configure(text=f"+ {len(info.added_files)} added")
                self._lbl_add.pack(side="left", padx=(0, 6))
            if info.changed_files:
                self._lbl_chg.configure(text=f"~ {len(info.changed_files)} changed")
                self._lbl_chg.pack(side="left", padx=(0, 6))
            if info.removed_files:
                self._lbl_rem.configure(text=f"- {len(info.removed_files)} removed")
                self._lbl_rem.pack(side="left", padx=(0, 6))
            self._btn_view.configure(text="View Commit")
            self.status_var.set(
                "Verifies GitHub blob SHA-1 for every file. "
                "data/, downloads/, .venv/, and shortcuts stay untouched."
            )
        else:
            self._headline_var.set(f"New version available: v{info.latest_version}" if info.has_update else f"Up to date (v{info.current_version})")
            meta = f"Current: v{info.current_version}"
            if info.asset_size > 0:
                meta += f"  •  {format_bytes(info.asset_size)}"
            if info.expected_sha256:
                meta += "  •  SHA-256 verified"
            self._meta_var.set(meta)
            self._notes_label_var.set("What's new:")
            self._btn_view.configure(text="View on GitHub")
            if info.has_update:
                self.btn_update.configure(text="Update & Restart" if info.asset_url else "Open Release Page", state="normal")
            else:
                self.btn_update.configure(text="Up to Date", state="disabled")
            self.status_var.set("Your settings and downloaded files stay untouched during updates.")

        _populate_diff_text(self._notes, info, self.palette)

    def _rescan_now(self) -> None:
        if self._working or self._rescanning:
            return
        self._rescanning = True
        self._btn_rescan.configure(state="disabled", text="Scanning…")
        self.btn_update.configure(state="disabled")
        self.status_var.set(f"Rescanning {self.info.repo}…")
        repo = self.info.repo
        cur_ver = self.info.current_version
        use_repo = self.info.update_mode == "repo_sync" and not getattr(sys, "frozen", False)

        def _worker() -> None:
            try:
                if use_repo:
                    fresh = check_for_repo_updates(repo, use_cache=False)
                else:
                    fresh = check_for_updates(repo, current_version=cur_ver, use_cache=False)
                if not self._closed:
                    self._ui_queue.put(("rescan_ok", fresh))
            except Exception as exc:
                if not self._closed:
                    self._ui_queue.put(("rescan_err", exc))

        threading.Thread(target=_worker, daemon=True, name="UpdateRescan").start()

    def destroy(self) -> None:
        self._closed = True
        if self._ui_poll_after_id:
            try:
                self.after_cancel(self._ui_poll_after_id)
            except tk.TclError:
                pass
            self._ui_poll_after_id = None
        super().destroy()

    def _poll_ui_queue(self) -> None:
        if self._closed:
            return
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "progress":
                    self._on_progress(*payload)
                elif kind == "done":
                    self._finish_apply(payload)
                elif kind == "fail":
                    self._on_fail(payload)
                elif kind == "rescan_ok":
                    self._rescanning = False
                    self._btn_rescan.configure(state="normal", text="Rescan")
                    self._render_info(payload)
                elif kind == "rescan_err":
                    self._rescanning = False
                    self._btn_rescan.configure(state="normal", text="Rescan")
                    self.btn_update.configure(state="normal" if self.info.has_update else "disabled")
                    self.status_var.set(f"Rescan failed: {payload}")
        except queue.Empty:
            pass
        if not self._closed:
            self._ui_poll_after_id = self.after(60, self._poll_ui_queue)

    def _on_cancel(self) -> None:
        if self._working:
            self._cancel_event.set()
        self.destroy()

    def _confirm_before_update(self) -> bool:
        """Ask for explicit second confirmation before downloading/modifying any files."""
        if self.info.update_mode == "repo_sync":
            lines = [
                f"Apply these changes from {self.info.repo} ({self.info.latest_version})?",
                "",
                f"  + {len(self.info.added_files)} file(s) will be added",
                f"  ~ {len(self.info.changed_files)} file(s) will be overwritten",
                f"  - {len(self.info.removed_files)} obsolete file(s) will be removed",
                "",
                "Your data/, downloads/, .venv/, shortcuts, and personal files will NOT be touched.",
                "",
                "Download, apply changes, and restart now?",
            ]
        else:
            lines = [
                f"Install version v{self.info.latest_version} (current v{self.info.current_version})?",
                "",
                "Your settings and downloaded files will NOT be touched.",
                "",
                "Download, install, and restart now?",
            ]
        return bool(
            messagebox.askyesno(
                "Confirm Update?",
                "\n".join(lines),
                default="no",
                parent=self,
            )
        )

    def _start_update(self) -> None:
        if not self.info.has_update:
            return
        if not self.info.asset_url:
            webbrowser.open(self.info.release_url)
            self.destroy()
            return
        if self._working or self._rescanning:
            return
        if not self._confirm_before_update():
            self.status_var.set("Update cancelled — no files were changed.")
            return
        self._working = True
        self.btn_update.configure(state="disabled")
        self._btn_rescan.configure(state="disabled")
        self.btn_later.configure(text="Cancel")

        def _worker() -> None:
            try:
                staged = download_and_verify_update(
                    self.info,
                    stop_event=self._cancel_event,
                    progress_cb=lambda done, total, msg: self._ui_queue.put(("progress", (done, total, msg))),
                )
                if not self._closed:
                    self._ui_queue.put(("done", staged))
            except Exception as exc:
                if not self._closed:
                    self._ui_queue.put(("fail", exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_progress(self, done: int, total: int, msg: str) -> None:
        if not self.winfo_exists() or self._cancel_event.is_set():
            return
        if total > 0:
            self.pb.configure(value=min(100.0, (done / total) * 100.0))
            self.status_var.set(f"{msg} ({format_bytes(done)} / {format_bytes(total)})")
        else:
            self.status_var.set(msg)

    def _finish_apply(self, staged) -> None:
        if not self.winfo_exists() or self._cancel_event.is_set():
            return
        self._working = False
        self.status_var.set("Ready! Restarting to apply update…")
        self.destroy()
        self._on_apply(staged, self.info.latest_version, self.info.commit_sha)

    def _on_fail(self, exc: Exception) -> None:
        self._working = False
        if self._cancel_event.is_set() or not self.winfo_exists():
            return
        self.btn_update.configure(state="normal")
        self._btn_rescan.configure(state="normal")
        self.btn_later.configure(text="Close")
        self.status_var.set("Update failed — your current version was not changed.")
        messagebox.showerror("Update Failed", str(exc), parent=self)


class SettingsDialog(tk.Toplevel):
    """Focused 4-tab Settings dialog: General | Shortcuts | Updates | Advanced."""

    def __init__(
        self,
        parent: tk.Misc,
        settings: AppSettings,
        palette: ThemePalette,
        on_theme_preview=None,
        initial_tab: int = 0,
        available_update: Optional[UpdateInfo] = None,
        update_unread: bool = False,
        on_update_seen=None,
    ):
        super().__init__(parent)
        self.title("Settings")
        self.palette = palette
        self._on_theme_preview = on_theme_preview
        self._initial_tab = initial_tab
        self._update_unread = update_unread
        self._on_update_seen = on_update_seen
        self.configure(bg=palette.bg_app)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.result: Optional[AppSettings] = None

        self._vars: dict[str, tk.Variable] = {
            "policy_label": tk.StringVar(
                value=POLICY_VAL_TO_LABEL.get(settings.conflict_policy, POLICY_CHOICES[0][0])
            ),
            "theme_mode": tk.StringVar(value=settings.theme_mode),
            "delay_between_files": tk.StringVar(value=str(settings.delay_between_files)),
            "max_retries": tk.StringVar(value=str(settings.max_retries)),
            "chunk_size_kb": tk.StringVar(value=str(settings.chunk_size_kb)),
            "request_timeout_s": tk.StringVar(value=str(settings.request_timeout_s)),
            "speed_limit_kbps": tk.StringVar(value=str(settings.speed_limit_kbps)),
            "min_free_disk_mb": tk.StringVar(value=str(settings.min_free_disk_mb)),
            "stop_on_consecutive_network_errors": tk.StringVar(
                value=str(settings.stop_on_consecutive_network_errors)
            ),
            "verify_md5": tk.BooleanVar(value=settings.verify_md5),
            "verify_integrity": tk.BooleanVar(value=settings.verify_integrity),
            "auto_repair_corrupt": tk.BooleanVar(value=settings.auto_repair_corrupt),
            "storage_health_check": tk.BooleanVar(value=settings.storage_health_check),
            "preserve_modified_time": tk.BooleanVar(value=settings.preserve_modified_time),
            "save_url_shortcuts_for_unsupported": tk.BooleanVar(
                value=settings.save_url_shortcuts_for_unsupported
            ),
            "create_root_subfolder": tk.BooleanVar(value=settings.create_root_subfolder),
            "doc_export_format": tk.StringVar(value=settings.doc_export_format),
            "sheet_export_format": tk.StringVar(value=settings.sheet_export_format),
            "slide_export_format": tk.StringVar(value=settings.slide_export_format),
            "drawing_export_format": tk.StringVar(value=settings.drawing_export_format),
            "api_key": tk.StringVar(value=settings.api_key),
            "github_repo": tk.StringVar(value=settings.github_repo or get_release_info()[1]),
            "auto_check_updates": tk.BooleanVar(value=settings.auto_check_updates),
            "update_check_interval_min": tk.StringVar(value=str(settings.update_check_interval_min)),
            "auto_update_shortcuts": tk.BooleanVar(value=settings.auto_update_shortcuts),
            "auto_resume_on_launch": tk.BooleanVar(value=settings.auto_resume_on_launch),
            "auto_resume_on_reconnect": tk.BooleanVar(value=settings.auto_resume_on_reconnect),
            "ask_for_shortcuts": tk.BooleanVar(value=not settings.shortcut_prompt_dismissed),
        }
        self._last_app_dir = settings.last_app_dir
        self._recent_tasks = dict(settings.recent_tasks)
        self._on_check_updates = None
        self._show_key = tk.BooleanVar(value=False)
        self._sc_busy = False
        self._upd_auto_scanned = False
        self._closed = False
        self._ui_queue: "queue.Queue" = queue.Queue()
        self._ui_poll_after_id: Optional[str] = None
        self._pending_update_info: Optional[UpdateInfo] = available_update
        self._desktop_status = tk.StringVar(value="Desktop: Checking…")
        self._start_status = tk.StringVar(value=f"{'Start Menu' if sys.platform == 'win32' else 'App List'}: Checking…")
        self._local_status = tk.StringVar(value="Project Folder: Checking…")
        self._repo_hint_var = tk.StringVar(value="")
        if available_update and available_update.has_update:
            if available_update.update_mode == "repo_sync":
                initial_upd_msg = f"✓ Changes found: {available_update.diff_summary} ({available_update.latest_version})"
            else:
                initial_upd_msg = (
                    f"✓ New version available: v{available_update.latest_version} "
                    f"(you have v{available_update.current_version})"
                )
        else:
            initial_upd_msg = "Click Check Now to compare your files against the live GitHub repo."
        self._upd_status_var = tk.StringVar(value=initial_upd_msg)
        self._build_ui()
        self._validate_repo_hint()
        self._poll_ui_queue()
        self._refresh_shortcut_status_async()

        self.bind("<Escape>", lambda _e: self.destroy())
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.update_idletasks()
        apply_windows_titlebar_theme(self, palette.is_dark)
        px = parent.winfo_rootx() + max(0, (parent.winfo_width() - self.winfo_width()) // 2)
        py = parent.winfo_rooty() + max(0, (parent.winfo_height() - self.winfo_height()) // 2)
        self.geometry(f"+{max(20, px)}+{max(20, py)}")

    def _build_ui(self) -> None:
        outer = ttk.Frame(self, style="App.TFrame", padding=16)
        outer.pack(fill="both", expand=True)

        tabs = ttk.Notebook(outer)
        tabs.pack(fill="both", expand=True, pady=(0, 12))
        self._tabs = tabs

        # --- Tab 1: General (appearance + file behavior) ---
        gen = ttk.Frame(tabs, style="Card.TFrame", padding=16)
        tabs.add(gen, text="  General  ")

        theme_box = ttk.LabelFrame(gen, text="Appearance", padding=10)
        theme_box.pack(fill="x", pady=(0, 12))
        ttk.Label(theme_box, text="Theme:").pack(side="left", padx=(0, 10))
        theme_cb = ttk.Combobox(
            theme_box,
            textvariable=self._vars["theme_mode"],
            values=["auto", "light", "dark"],
            state="readonly",
            width=12,
        )
        theme_cb.pack(side="left")
        theme_cb.bind("<<ComboboxSelected>>", self._preview_theme)
        ttk.Label(theme_box, text="auto follows your system light/dark setting", style="Muted.TLabel").pack(
            side="left", padx=(10, 0)
        )

        dl_box = ttk.LabelFrame(gen, text="Files & Folders", padding=10)
        dl_box.pack(fill="x", pady=(0, 12))
        ttk.Label(dl_box, text="If a file already exists in your folder:", style="CardTitle.TLabel").pack(anchor="w")
        ttk.Combobox(
            dl_box,
            textvariable=self._vars["policy_label"],
            values=[lbl for lbl, _ in POLICY_CHOICES],
            state="readonly",
            width=54,
        ).pack(fill="x", pady=(4, 10))
        ttk.Checkbutton(
            dl_box,
            text="Put each shared Google Drive folder inside its own folder",
            variable=self._vars["create_root_subfolder"],
        ).pack(anchor="w", pady=2)
        ttk.Checkbutton(
            dl_box,
            text="Save clickable links for Google Forms / Sites",
            variable=self._vars["save_url_shortcuts_for_unsupported"],
        ).pack(anchor="w", pady=2)
        ttk.Checkbutton(
            dl_box,
            text="Keep original file modified dates",
            variable=self._vars["preserve_modified_time"],
        ).pack(anchor="w", pady=2)
        ttk.Checkbutton(
            dl_box,
            text="Auto-resume when internet reconnects after a drop",
            variable=self._vars["auto_resume_on_reconnect"],
        ).pack(anchor="w", pady=2)
        ttk.Checkbutton(
            dl_box,
            text="Auto-resume interrupted downloads when the app opens",
            variable=self._vars["auto_resume_on_launch"],
        ).pack(anchor="w", pady=2)

        exp_box = ttk.LabelFrame(gen, text="Google Docs Export Formats", padding=10)
        exp_box.pack(fill="x")
        for idx, (label, key, kind) in enumerate(
            [
                ("Docs:", "doc_export_format", ItemKind.GOOGLE_DOC),
                ("Sheets:", "sheet_export_format", ItemKind.GOOGLE_SHEET),
                ("Slides:", "slide_export_format", ItemKind.GOOGLE_SLIDE),
                ("Drawings:", "drawing_export_format", ItemKind.GOOGLE_DRAWING),
            ]
        ):
            ttk.Label(exp_box, text=label).grid(row=0, column=idx * 2, sticky="w", padx=(0 if idx == 0 else 12, 4))
            ttk.Combobox(
                exp_box,
                textvariable=self._vars[key],
                values=WORKSPACE_EXPORT_OPTIONS[kind],
                state="readonly",
                width=7,
            ).grid(row=0, column=idx * 2 + 1, sticky="w")

        # --- Tab 2: Shortcuts (dedicated!) ---
        sc_tab = ttk.Frame(tabs, style="Card.TFrame", padding=16)
        tabs.add(sc_tab, text="  Shortcuts  ")

        sc_frame = ttk.LabelFrame(sc_tab, text="System & Folder Shortcuts (Windows / Linux / macOS)", padding=12)
        sc_frame.pack(fill="x", pady=(0, 12))
        sc_frame.columnconfigure(0, weight=1)

        ttk.Label(sc_frame, textvariable=self._desktop_status).grid(row=0, column=0, sticky="w", pady=4)
        self._btn_desktop_sc = ttk.Button(
            sc_frame, text="Add", style="Secondary.TButton", command=lambda: self._run_sc_action("desktop_add")
        )
        self._btn_desktop_sc.grid(row=0, column=1, sticky="e", padx=(8, 0), pady=4)
        self._btn_desktop_sc_rm = ttk.Button(
            sc_frame, text="Remove", style="Small.TButton", command=lambda: self._run_sc_action("desktop_rm")
        )

        ttk.Label(sc_frame, textvariable=self._start_status).grid(row=1, column=0, sticky="w", pady=4)
        self._btn_start_sc = ttk.Button(
            sc_frame, text="Add", style="Secondary.TButton", command=lambda: self._run_sc_action("menu_add")
        )
        self._btn_start_sc.grid(row=1, column=1, sticky="e", padx=(8, 0), pady=4)
        self._btn_start_sc_rm = ttk.Button(
            sc_frame, text="Remove", style="Small.TButton", command=lambda: self._run_sc_action("menu_rm")
        )

        ttk.Label(sc_frame, textvariable=self._local_status).grid(row=2, column=0, sticky="w", pady=4)
        self._btn_local_sc = ttk.Button(
            sc_frame, text="Add", style="Secondary.TButton", command=lambda: self._run_sc_action("local_add")
        )
        self._btn_local_sc.grid(row=2, column=1, sticky="e", padx=(8, 0), pady=4)
        self._btn_local_sc_rm = ttk.Button(
            sc_frame, text="Remove", style="Small.TButton", command=lambda: self._run_sc_action("local_rm")
        )

        sc_bar = ttk.Frame(sc_frame, style="Card.TFrame")
        sc_bar.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        self._btn_sc_repair = ttk.Button(
            sc_bar,
            text="Update All Outdated",
            style="Accent.TButton",
            command=lambda: self._run_sc_action("repair_all"),
        )
        ttk.Button(
            sc_bar,
            text="Refresh Status",
            style="Small.TButton",
            command=self._refresh_shortcut_status_async,
        ).pack(side="right")

        sc_opts = ttk.LabelFrame(sc_tab, text="Automatic Shortcut Maintenance", padding=12)
        sc_opts.pack(fill="x")
        ttk.Checkbutton(
            sc_opts,
            text="Auto-update existing shortcuts if this project folder is moved",
            variable=self._vars["auto_update_shortcuts"],
        ).pack(anchor="w", pady=2)
        ttk.Checkbutton(
            sc_opts,
            text="Prompt on launch if no system shortcuts exist",
            variable=self._vars["ask_for_shortcuts"],
        ).pack(anchor="w", pady=2)
        ttk.Label(
            sc_opts,
            text=f"Current folder: {get_current_project_root()}\n"
                 "After moving this folder, open it once from the new location to refresh shortcuts.",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(6, 0))

        # --- Tab 3: Updates (dedicated!) ---
        upd_tab = ttk.Frame(tabs, style="Card.TFrame", padding=16)
        upd_tab_label = "  Updates ●  " if self._update_unread else "  Updates  "
        tabs.add(upd_tab, text=upd_tab_label)

        app_ver, _ = get_release_info()
        mode_text = "Portable folder" if is_portable_mode() else "Source project"
        ver_box = ttk.LabelFrame(upd_tab, text="Version", padding=12)
        ver_box.pack(fill="x", pady=(0, 12))
        ttk.Label(
            ver_box,
            text=f"Installed: v{app_ver}  •  {mode_text}",
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w")
        self._upd_status_lbl = ttk.Label(ver_box, textvariable=self._upd_status_var, style="Muted.TLabel")
        self._upd_status_lbl.pack(anchor="w", pady=(4, 4))
        self._upd_badge_row = tk.Frame(ver_box, bg=self.palette.bg_card)
        self._upd_badge_row.pack(fill="x", pady=(0, 8))
        dc = _diff_colors(self.palette)
        self._upd_lbl_add = tk.Label(self._upd_badge_row, bg=dc["add_bg"], fg=dc["add_fg"], font=("Segoe UI", 9, "bold"), padx=7, pady=2)
        self._upd_lbl_chg = tk.Label(self._upd_badge_row, bg=dc["chg_bg"], fg=dc["chg_fg"], font=("Segoe UI", 9, "bold"), padx=7, pady=2)
        self._upd_lbl_rem = tk.Label(self._upd_badge_row, bg=dc["rem_bg"], fg=dc["rem_fg"], font=("Segoe UI", 9, "bold"), padx=7, pady=2)
        self._paint_upd_badges(self._pending_update_info)

        upd_btns = ttk.Frame(ver_box, style="Card.TFrame")
        upd_btns.pack(fill="x")
        self._btn_check_upd = ttk.Button(
            upd_btns, text="Check Now", style="Accent.TButton", command=self._check_updates_now
        )
        self._btn_check_upd.pack(side="left")
        self._btn_install_upd = ttk.Button(
            upd_btns, text="View Changes & Sync", style="Secondary.TButton", command=self._open_found_update
        )
        if self._pending_update_info and self._pending_update_info.has_update:
            self._btn_install_upd.pack(side="left", padx=(8, 0))

        repo_box = ttk.LabelFrame(upd_tab, text="Update Source (GitHub)", padding=12)
        repo_box.pack(fill="x")
        repo_box.columnconfigure(1, weight=1)
        ttk.Label(repo_box, text="GitHub Repo:").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=3)
        repo_entry = ttk.Entry(repo_box, textvariable=self._vars["github_repo"], width=36)
        repo_entry.grid(row=0, column=1, sticky="ew", pady=3)
        self._vars["github_repo"].trace_add("write", lambda *_: self._validate_repo_hint())
        ttk.Label(repo_box, textvariable=self._repo_hint_var, style="Muted.TLabel").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(2, 6)
        )
        ttk.Checkbutton(
            repo_box,
            text="Auto-check repo for changes on launch and periodically",
            variable=self._vars["auto_check_updates"],
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=2)
        interval_row = ttk.Frame(repo_box, style="Card.TFrame")
        interval_row.grid(row=3, column=0, columnspan=2, sticky="w", pady=(3, 4))
        ttk.Label(interval_row, text="Check interval (minutes):").pack(side="left", padx=(0, 8))
        ttk.Combobox(
            interval_row,
            textvariable=self._vars["update_check_interval_min"],
            values=["5", "10", "15", "30", "60", "180", "360"],
            width=7,
            state="readonly",
        ).pack(side="left")
        ttk.Label(
            repo_box,
            text="Compares files & folders directly with GitHub and shows + / ~ / - changes before confirming.\n"
                 "Keeps data/, downloads/, .venv/, .git/, shortcuts, and personal files untouched.",
            style="Muted.TLabel",
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))

        # --- Tab 4: Advanced ---
        adv = ttk.Frame(tabs, style="Card.TFrame", padding=16)
        tabs.add(adv, text="  Advanced  ")
        adv.columnconfigure(1, weight=1)
        adv.columnconfigure(3, weight=1)

        fields = [
            ("Wait between files (sec):", "delay_between_files", 0, 0),
            ("Retries per file:", "max_retries", 0, 2),
            ("Speed limit (KB/s, 0=max):", "speed_limit_kbps", 1, 0),
            ("Min free disk space (MB):", "min_free_disk_mb", 1, 2),
            ("Timeout (sec):", "request_timeout_s", 2, 0),
            ("Chunk size (KB):", "chunk_size_kb", 2, 2),
            ("Pause after N failed files:", "stop_on_consecutive_network_errors", 3, 0),
        ]
        for label, key, row, col in fields:
            ttk.Label(adv, text=label).grid(
                row=row, column=col, sticky="w", padx=(0 if col == 0 else 16, 8), pady=5
            )
            ttk.Entry(adv, textvariable=self._vars[key], width=10).grid(
                row=row, column=col + 1, sticky="w", pady=5
            )

        ttk.Checkbutton(
            adv,
            text="Verify MD5 checksum when provided by Google Drive",
            variable=self._vars["verify_md5"],
        ).grid(row=4, column=0, columnspan=4, sticky="w", pady=(8, 2))
        ttk.Checkbutton(
            adv,
            text="Compute & verify byte-for-byte SHA-256 integrity on downloads",
            variable=self._vars["verify_integrity"],
        ).grid(row=5, column=0, columnspan=4, sticky="w", pady=2)
        ttk.Checkbutton(
            adv,
            text="Auto-repair corrupted partial blocks and damaged files",
            variable=self._vars["auto_repair_corrupt"],
        ).grid(row=6, column=0, columnspan=4, sticky="w", pady=2)
        ttk.Checkbutton(
            adv,
            text="Run storage write/read integrity probe before downloading",
            variable=self._vars["storage_health_check"],
        ).grid(row=7, column=0, columnspan=4, sticky="w", pady=(2, 8))

        hw = detect_hardware_profile()
        hw_box = ttk.LabelFrame(adv, text="Hardware & Integrity Engine", padding=8)
        hw_box.grid(row=8, column=0, columnspan=4, sticky="ew", pady=(0, 8))
        accel_extra = f"  •  Optional: {', '.join(hw.optional_accelerators)}" if hw.optional_accelerators else ""
        ttk.Label(
            hw_box,
            text=(
                f"{hw.platform_label}  •  {hw.cpu_cores} core(s)  •  "
                f"{hw.verify_workers} verify worker(s){accel_extra}\n"
                f"Hashing: {hw.hash_backend}"
            ),
        ).pack(anchor="w")
        ttk.Label(
            hw_box,
            text=hw.note,
            style="Muted.TLabel",
            wraplength=500,
        ).pack(anchor="w", pady=(3, 0))

        api_box = ttk.LabelFrame(adv, text="Optional Google Drive API Key (for 500+ file folders)", padding=10)
        api_box.grid(row=9, column=0, columnspan=4, sticky="ew")
        api_box.columnconfigure(1, weight=1)
        ttk.Label(api_box, text="API Key:").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self._key_entry = ttk.Entry(api_box, textvariable=self._vars["api_key"], show="*", width=40)
        self._key_entry.grid(row=0, column=1, sticky="ew")
        ttk.Checkbutton(
            api_box, text="Show", variable=self._show_key, command=self._toggle_key
        ).grid(row=0, column=2, padx=(8, 0))
        ttk.Label(
            api_box,
            text=(
                "Not needed for normal shared folders (works up to ~500 files per folder).\n"
                "Only add a free Google Cloud Drive API v3 key if a single folder has more than 500 files."
            ),
            style="Muted.TLabel",
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))

        btns = ttk.Frame(outer, style="App.TFrame")
        btns.pack(fill="x")
        ttk.Button(btns, text="Cancel", style="Secondary.TButton", command=self.destroy).pack(side="right", padx=(8, 0))
        ttk.Button(btns, text="Save", style="Accent.TButton", command=self._on_save).pack(side="right")

        tabs.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        if 0 <= self._initial_tab < 4:
            tabs.select(self._initial_tab)
        if self._initial_tab == 2:
            self._mark_update_seen()

    def _on_tab_changed(self, _e=None) -> None:
        try:
            if self._tabs.index("current") == 2:
                self._mark_update_seen()
                if not self._upd_auto_scanned:
                    self._upd_auto_scanned = True
                    self._check_updates_now()
        except tk.TclError:
            pass

    def _paint_upd_badges(self, info: Optional[UpdateInfo]) -> None:
        for lbl in (self._upd_lbl_add, self._upd_lbl_chg, self._upd_lbl_rem):
            lbl.pack_forget()
        if not info or not info.has_update or info.update_mode != "repo_sync":
            return
        if info.added_files:
            self._upd_lbl_add.configure(text=f"+ {len(info.added_files)} added")
            self._upd_lbl_add.pack(side="left", padx=(0, 6))
        if info.changed_files:
            self._upd_lbl_chg.configure(text=f"~ {len(info.changed_files)} changed")
            self._upd_lbl_chg.pack(side="left", padx=(0, 6))
        if info.removed_files:
            self._upd_lbl_rem.configure(text=f"- {len(info.removed_files)} removed")
            self._upd_lbl_rem.pack(side="left", padx=(0, 6))

    def _mark_update_seen(self) -> None:
        if not self._update_unread:
            return
        self._update_unread = False
        try:
            self._tabs.tab(2, text="  Updates  ")
        except tk.TclError:
            pass
        if self._on_update_seen:
            self._on_update_seen()

    def _preview_theme(self, _e=None) -> None:
        mode = str(self._vars["theme_mode"].get())
        self.palette = resolve_palette(mode)
        self.configure(bg=self.palette.bg_app)
        apply_windows_titlebar_theme(self, self.palette.is_dark)
        if self._on_theme_preview:
            self._on_theme_preview(mode)

    def _toggle_key(self) -> None:
        self._key_entry.configure(show="" if self._show_key.get() else "*")

    def destroy(self) -> None:
        self._closed = True
        if self._ui_poll_after_id:
            try:
                self.after_cancel(self._ui_poll_after_id)
            except tk.TclError:
                pass
            self._ui_poll_after_id = None
        super().destroy()

    def _poll_ui_queue(self) -> None:
        if self._closed:
            return
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "sc_status":
                    self._apply_shortcut_status(*payload)
                elif kind == "sc_action":
                    self._on_sc_action_done(*payload)
                elif kind == "update_check":
                    self._on_update_check_done(*payload)
        except queue.Empty:
            pass
        if not self._closed:
            self._ui_poll_after_id = self.after(60, self._poll_ui_queue)

    def _validate_repo_hint(self) -> None:
        raw = str(self._vars["github_repo"].get()).strip()
        if not raw:
            self._repo_hint_var.set("Format: owner/repo (or full GitHub URL)")
        elif normalize_repo_slug(raw):
            self._repo_hint_var.set(f"✓ Will check: {normalize_repo_slug(raw)}")
        else:
            self._repo_hint_var.set("⚠ Enter a valid GitHub repo like username/GdriveDownloader")

    def _refresh_shortcut_status_async(self) -> None:
        if self._sc_busy:
            return
        self._sc_busy = True

        def _worker() -> None:
            try:
                st = detailed_shortcut_status()
            except Exception as exc:
                st = None
                err = exc
            else:
                err = None
            if not self._closed:
                self._ui_queue.put(("sc_status", (st, err)))

        threading.Thread(target=_worker, daemon=True).start()

    def _apply_shortcut_status(self, st: Optional[dict], err: Optional[Exception]) -> None:
        self._sc_busy = False
        if not self.winfo_exists():
            return
        if err is not None or st is None:
            self._desktop_status.set("Desktop: Could not inspect")
            return

        menu_name = "Start Menu" if sys.platform == "win32" else "App List"
        specs = (
            ("desktop", "Desktop", self._desktop_status, self._btn_desktop_sc, self._btn_desktop_sc_rm, 0),
            ("start_menu", menu_name, self._start_status, self._btn_start_sc, self._btn_start_sc_rm, 1),
            ("local", "Project Folder", self._local_status, self._btn_local_sc, self._btn_local_sc_rm, 2),
        )
        outdated_count = 0
        for key, label, var, btn, rm_btn, row in specs:
            info = st[key]
            if not info["exists"]:
                var.set(f"{label}: Not added")
                btn.configure(text="Add", state="normal")
                rm_btn.grid_forget()
            elif info["is_current"]:
                var.set(f"{label}: ✓ Up to date")
                btn.configure(text="Refresh", state="normal")
                rm_btn.grid(row=row, column=2, sticky="e", padx=(6, 0), pady=4)
            else:
                outdated_count += 1
                var.set(f"{label}: ⚠ Outdated (moved)")
                btn.configure(text="Update Now", state="normal")
                rm_btn.grid(row=row, column=2, sticky="e", padx=(6, 0), pady=4)

        if outdated_count > 0:
            self._btn_sc_repair.pack(side="left")
        else:
            self._btn_sc_repair.pack_forget()

    def _run_sc_action(self, action: str) -> None:
        if self._sc_busy:
            return
        self._sc_busy = True
        for b in (
            self._btn_desktop_sc,
            self._btn_start_sc,
            self._btn_local_sc,
        ):
            b.configure(state="disabled")

        def _worker() -> None:
            err: Optional[Exception] = None
            try:
                if action == "desktop_add":
                    create_desktop_shortcut()
                elif action == "desktop_rm":
                    remove_desktop_shortcut()
                elif action == "menu_add":
                    create_start_menu_shortcut()
                elif action == "menu_rm":
                    remove_start_menu_shortcut()
                elif action == "local_add":
                    create_local_shortcut()
                elif action == "local_rm":
                    remove_local_shortcut()
                elif action == "repair_all":
                    sync_existing_shortcuts_if_moved()
                st = detailed_shortcut_status()
            except Exception as exc:
                err = exc
                st = None
            if not self._closed:
                self._ui_queue.put(("sc_action", (st, err)))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_sc_action_done(self, st: Optional[dict], err: Optional[Exception]) -> None:
        self._sc_busy = False
        if not self.winfo_exists():
            return
        if err is not None:
            messagebox.showerror("Shortcut Error", str(err), parent=self)
            self._refresh_shortcut_status_async()
            return
        self._apply_shortcut_status(st, None)

    def _check_updates_now(self) -> None:
        repo = normalize_repo_slug(str(self._vars["github_repo"].get()))
        if not repo:
            self._upd_status_var.set("Enter a GitHub repository (e.g. username/GdriveDownloader) below first.")
            return
        self._btn_check_upd.configure(state="disabled", text="Checking…")
        self._upd_status_var.set(f"Checking {repo}…")
        self._btn_install_upd.pack_forget()

        def _bg() -> None:
            try:
                if getattr(sys, "frozen", False):
                    info = check_for_updates(repo, use_cache=False)
                else:
                    info = check_for_repo_updates(repo, use_cache=False)
                if not self._closed:
                    self._ui_queue.put(("update_check", (info, None)))
            except UpdateError as exc:
                if not self._closed:
                    self._ui_queue.put(("update_check", (None, exc)))

        threading.Thread(target=_bg, daemon=True).start()

    def _on_update_check_done(self, info: Optional[UpdateInfo], err: Optional[Exception]) -> None:
        if not self.winfo_exists():
            return
        self._btn_check_upd.configure(state="normal", text="Check Now")
        if err is not None:
            self._upd_status_var.set(str(err))
            self._paint_upd_badges(None)
            return
        self._paint_upd_badges(info)
        if info and info.has_update:
            self._pending_update_info = info
            if info.update_mode == "repo_sync":
                self._upd_status_var.set(f"✓ Updates found: {info.diff_summary} ({info.latest_version})")
                self._btn_install_upd.configure(text="View Changes & Sync")
            else:
                self._upd_status_var.set(f"✓ New version available: v{info.latest_version} (you have v{info.current_version})")
                self._btn_install_upd.configure(text="View & Install Update")
            self._btn_install_upd.pack(side="left", padx=(8, 0))
        elif info:
            self._pending_update_info = None
            if info.update_mode == "repo_sync":
                self._upd_status_var.set(f"✓ Up to date with {info.repo} ({info.latest_version}).")
            else:
                self._upd_status_var.set(f"✓ You are up to date (v{info.current_version}).")

    def _open_found_update(self) -> None:
        self._mark_update_seen()
        if self._pending_update_info is not None:
            UpdateDialog(self, self._pending_update_info, self.palette, self._on_apply_from_dialog)

    def _on_apply_from_dialog(self, staged, new_version: str, commit_sha: str = "") -> None:
        if self._on_check_updates:
            self._on_check_updates(staged, new_version, commit_sha)
            self.destroy()

    def _on_save(self) -> None:
        try:
            policy_val = POLICY_LABEL_TO_VAL.get(
                str(self._vars["policy_label"].get()), ConflictPolicy.SMART_RESUME.value
            )
            updated = AppSettings(
                conflict_policy=policy_val,
                theme_mode=str(self._vars["theme_mode"].get()),
                delay_between_files=float(self._vars["delay_between_files"].get()),
                max_retries=int(self._vars["max_retries"].get()),
                chunk_size_kb=int(self._vars["chunk_size_kb"].get()),
                request_timeout_s=int(self._vars["request_timeout_s"].get()),
                speed_limit_kbps=int(self._vars["speed_limit_kbps"].get()),
                min_free_disk_mb=int(self._vars["min_free_disk_mb"].get()),
                stop_on_consecutive_network_errors=int(
                    self._vars["stop_on_consecutive_network_errors"].get()
                ),
                verify_md5=bool(self._vars["verify_md5"].get()),
                verify_integrity=bool(self._vars["verify_integrity"].get()),
                auto_repair_corrupt=bool(self._vars["auto_repair_corrupt"].get()),
                storage_health_check=bool(self._vars["storage_health_check"].get()),
                preserve_modified_time=bool(self._vars["preserve_modified_time"].get()),
                save_url_shortcuts_for_unsupported=bool(
                    self._vars["save_url_shortcuts_for_unsupported"].get()
                ),
                create_root_subfolder=bool(self._vars["create_root_subfolder"].get()),
                doc_export_format=str(self._vars["doc_export_format"].get()),
                sheet_export_format=str(self._vars["sheet_export_format"].get()),
                slide_export_format=str(self._vars["slide_export_format"].get()),
                drawing_export_format=str(self._vars["drawing_export_format"].get()),
                api_key=str(self._vars["api_key"].get()).strip(),
                github_repo=normalize_repo_slug(str(self._vars["github_repo"].get())),
                auto_check_updates=bool(self._vars["auto_check_updates"].get()),
                update_check_interval_min=int(self._vars["update_check_interval_min"].get()),
                auto_update_shortcuts=bool(self._vars["auto_update_shortcuts"].get()),
                auto_resume_on_launch=bool(self._vars["auto_resume_on_launch"].get()),
                auto_resume_on_reconnect=bool(self._vars["auto_resume_on_reconnect"].get()),
                recent_tasks=dict(self._recent_tasks),
                shortcut_prompt_dismissed=not bool(self._vars["ask_for_shortcuts"].get()),
                last_app_dir=self._last_app_dir,
            ).normalized()
        except ValueError as exc:
            messagebox.showerror(
                "Check Values",
                f"Please enter valid numbers in Advanced settings.\n\n({exc})",
                parent=self,
            )
            return
        self.result = updated
        self.destroy()


class GdriveDownloaderApp:
    """Monochrome Black & White desktop UI designed for clarity, discoverability, responsiveness, and smooth feedback."""

    def __init__(self, root: tk.Tk, client_factory=None):
        self.root = root
        self.settings = load_settings()
        self.palette = resolve_palette(self.settings.theme_mode)
        self.event_queue: "queue.Queue[EngineEvent]" = queue.Queue()
        self.engine = DownloadEngine(self.event_queue)
        self._client_factory = client_factory or (
            lambda s: DriveClient(api_key=s.api_key, timeout_s=min(10, s.request_timeout_s))
        )

        self._items_by_uid: dict[str, DownloadItem] = {}
        self._items_list: list[DownloadItem] = []
        self._summary: dict[str, int] = {}
        self._sort_col = "name"
        self._sort_reverse = False
        self._status_filter = "all"  # "all" | "waiting" | "done" | "attention"
        self._phase = "idle"
        self._has_placeholder = False
        self._details_visible = True
        self._compact_width = False
        self._pending_progress: Optional[dict[str, object]] = None
        self._dest_trace_after_id: Optional[str] = None
        self._url_trace_after_id: Optional[str] = None
        self._resize_after_id: Optional[str] = None
        self._header_icon: Optional[tk.PhotoImage] = None
        self._border_frames: list[tk.Frame] = []
        self._divider_frames: list[tk.Frame] = []
        self._tk_menus: list[tk.Menu] = []
        self._filter_pills: dict[str, FilterPill] = {}
        self._icon_label: Optional[tk.Label] = None
        self._subtitle_label: Optional[ttk.Label] = None
        self._app_version, self._bundled_repo = get_release_info()
        self._update_info_available: Optional[UpdateInfo] = None
        self._update_unread = False
        self._launch_update_popup_pending = False
        self._launch_update_popup_shown = False
        self._last_sc_fingerprint = None
        self._last_sc_check_mono = 0.0
        self._sc_monitor_busy = False
        self._sc_prompt_shown = False
        self._closing = False
        # Background public-access checker state (prevents private-link surprises).
        self._access_cache: dict[tuple[str, str], tuple[float, str, str]] = {}
        self._access_results: dict[str, tuple[str, str, str]] = {}
        self._access_check_after_id: Optional[str] = None
        self._access_check_gen = 0
        self._access_warn_var = tk.StringVar(value="")
        self._access_warn_visible = False
        self._access_warn_frame: Optional[tk.Frame] = None
        self._access_warn_inner: Optional[tk.Frame] = None
        self._access_warn_label: Optional[tk.Label] = None
        self._s2_hdr: Optional[ttk.Frame] = None
        # Smart resume & interruption detection state.
        self._smart_banner_frame: Optional[tk.Frame] = None
        self._smart_banner_inner: Optional[tk.Frame] = None
        self._smart_banner_label: Optional[tk.Label] = None
        self._smart_banner_var = tk.StringVar(value="")
        self._smart_banner_visible = False
        self._smart_banner_action = None
        self._smart_banner_btn: Optional[ttk.Button] = None
        self._smart_dismissed_key: Optional[str] = None
        self._current_smart_banner_key = ""
        self._smart_primary_mode = "scan_and_download"
        self._last_task_info: dict[str, object] = {}
        self._waiting_for_network = False
        self._net_retry_after_id: Optional[str] = None
        self._net_retry_gen = 0
        self._auto_resume_after_id: Optional[str] = None
        self._upd_interval_after_id: Optional[str] = None
        self._upd_check_busy = False
        self._net_probe_fn = self._default_net_probe

        self._configure_window()
        configure_ttk_styles(self.root, self.palette)
        self._header_icon = _load_window_icon(self.root)
        self._build_ui()
        self.toast = ToastBanner(self.root, self.palette)
        self._apply_theme(self.palette, update_titlebar=True)
        self._bind_events()

        if self.settings.last_dest_dir and os.path.isdir(self.settings.last_dest_dir):
            self.dest_var.set(self.settings.last_dest_dir)
        else:
            self.dest_var.set(os.path.join(get_default_downloads_dir(), "GoogleDrive"))

        self._set_placeholder()
        self._update_url_badge()
        self._check_existing_session(load_items=True, on_launch=True)
        self._update_buttons()
        self._poll_events()
        self._poll_system_theme()
        self._maybe_auto_check_updates()
        self._schedule_periodic_update_check()
        self.root.after(60, lambda: apply_windows_titlebar_theme(self.root, self.palette.is_dark))
        # Ultra-light post-launch + periodic/focus shortcut monitor (~0.08 ms stat tick, zero COM spam).
        self.root.after(450, lambda: self._check_shortcuts_tick(initial=True))
        self.root.after(15000, self._schedule_shortcut_monitor)

    def _configure_window(self) -> None:
        self.root.title(APP_DISPLAY_NAME)
        self.root.configure(bg=self.palette.bg_app)
        self.root.minsize(600, 480)
        geom = self.settings.window_geometry or "980x710"
        try:
            self.root.geometry(geom)
        except tk.TclError:
            self.root.geometry("980x710")

    def _make_card(self, parent: tk.Misc, padding: int = 14) -> tuple[tk.Frame, ttk.Frame]:
        outer = tk.Frame(parent, bg=self.palette.border, bd=0, highlightthickness=0)
        self._border_frames.append(outer)
        inner = ttk.Frame(outer, style="Card.TFrame", padding=padding)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        return outer, inner

    def _build_ui(self) -> None:
        # Persistent top chrome
        hdr = ttk.Frame(self.root, style="Header.TFrame", padding=(16, 11))
        hdr.pack(fill="x")
        div = tk.Frame(self.root, bg=self.palette.border, height=1)
        div.pack(fill="x")
        self._divider_frames.append(div)

        if self._header_icon is not None:
            self._icon_label = tk.Label(hdr, image=self._header_icon, bg=self.palette.bg_card, bd=0)
            self._icon_label.pack(side="left", padx=(0, 11))

        title_col = ttk.Frame(hdr, style="Header.TFrame")
        title_col.pack(side="left", fill="x", expand=True)
        ttk.Label(title_col, text="Google Drive Downloader", style="Title.TLabel").pack(anchor="w")
        self._subtitle_label = ttk.Label(
            title_col,
            text="Download shared folders & files one by one — safe to pause and resume.",
            style="Subtitle.TLabel",
        )
        self._subtitle_label.pack(anchor="w", pady=(1, 0))

        self._settings_btn_wrap = ttk.Frame(hdr, style="Header.TFrame")
        self._settings_btn_wrap.pack(side="right")
        self.btn_settings = ttk.Button(
            self._settings_btn_wrap, text="Settings", style="Secondary.TButton", command=self._on_open_settings
        )
        self.btn_settings.pack()
        # Crisp unread dot badge on Settings button when a new update is waiting.
        self._settings_unread_dot = tk.Canvas(
            self._settings_btn_wrap,
            width=10,
            height=10,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._settings_unread_dot.bind("<Button-1>", lambda _e: self._on_open_settings(initial_tab=2))

        self.btn_theme = ttk.Button(
            hdr,
            text=theme_button_label(self.settings.theme_mode),
            style="Secondary.TButton",
            command=self._on_cycle_theme,
        )
        self.btn_theme.pack(side="right", padx=(0, 8))

        self._version_label = ttk.Label(hdr, text=f"v{self._app_version}", style="Muted.TLabel")
        self._version_label.pack(side="right", padx=(0, 10))

        # Main workspace container
        self.body = ttk.Frame(self.root, style="App.TFrame", padding=(14, 12, 14, 12))
        self.body.pack(fill="both", expand=True)

        # Card 1: Clear 2-step setup
        setup_outer, setup_card = self._make_card(self.body, padding=13)
        setup_outer.pack(fill="x", pady=(0, 10))
        self._setup_card = setup_card

        s1_hdr = ttk.Frame(setup_card, style="Card.TFrame")
        s1_hdr.pack(fill="x", pady=(0, 4))
        ttk.Label(s1_hdr, text="1. Paste Google Drive links", style="StepTitle.TLabel").pack(side="left")
        self.url_badge_var = tk.StringVar(value="")
        self._url_badge_lbl = ttk.Label(s1_hdr, textvariable=self.url_badge_var, style="Muted.TLabel")
        self._url_badge_lbl.pack(side="left", padx=(10, 0))

        ttk.Button(s1_hdr, text="Clear", style="Small.TButton", command=self._on_clear_urls).pack(
            side="right", padx=(5, 0)
        )
        ttk.Button(s1_hdr, text="Import .txt", style="Small.TButton", command=self._on_import_txt).pack(
            side="right", padx=(5, 0)
        )
        ttk.Button(s1_hdr, text="Paste", style="Small.TButton", command=self._on_paste_urls).pack(side="right")

        self.url_text = scrolledtext.ScrolledText(
            setup_card,
            height=3,
            wrap="word",
            font=("Segoe UI", 9),
            relief="solid",
            bd=1,
            highlightthickness=0,
            padx=7,
            pady=5,
        )
        self.url_text.pack(fill="x", pady=(0, 10))

        # Collapsible monochrome reminder banner for locked/private or missing links.
        self._access_warn_frame = tk.Frame(
            setup_card, bg=self.palette.border_strong, bd=0, highlightthickness=0
        )
        self._access_warn_inner = tk.Frame(
            self._access_warn_frame, bg=self.palette.bg_subtle, padx=10, pady=7
        )
        self._access_warn_inner.pack(fill="x", padx=1, pady=1)
        self._access_warn_label = tk.Label(
            self._access_warn_inner,
            textvariable=self._access_warn_var,
            bg=self.palette.bg_subtle,
            fg=self.palette.fg_primary,
            font=("Segoe UI", 9),
            justify="left",
            anchor="w",
            wraplength=560,
        )
        self._access_warn_label.pack(side="left", fill="x", expand=True, padx=(0, 10))
        ttk.Button(
            self._access_warn_inner,
            text="Recheck",
            style="Small.TButton",
            command=lambda: self._start_access_check(force=True),
        ).pack(side="right", anchor="n")

        s2_hdr = ttk.Frame(setup_card, style="Card.TFrame")
        s2_hdr.pack(fill="x", pady=(0, 4))
        self._s2_hdr = s2_hdr
        ttk.Label(s2_hdr, text="2. Choose where to save", style="StepTitle.TLabel").pack(side="left")
        self.disk_free_var = tk.StringVar(value="")
        ttk.Label(s2_hdr, textvariable=self.disk_free_var, style="Muted.TLabel").pack(side="right")

        dest_row = ttk.Frame(setup_card, style="Card.TFrame")
        dest_row.pack(fill="x")
        self.dest_var = tk.StringVar()
        self.dest_entry = ttk.Entry(dest_row, textvariable=self.dest_var)
        self.dest_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(dest_row, text="Browse…", style="Secondary.TButton", command=self._on_browse_dest).pack(
            side="left", padx=(0, 6)
        )
        self.btn_open_folder = ttk.Button(
            dest_row, text="Open Folder", style="Secondary.TButton", command=self._on_open_dest
        )
        self.btn_open_folder.pack(side="left")

        self.session_hint_var = tk.StringVar(value="")
        self.session_hint_label = ttk.Label(
            setup_card, textvariable=self.session_hint_var, style="SessionNone.TLabel"
        )
        self.session_hint_label.pack(anchor="w", pady=(5, 0))

        # Collapsible monochrome Smart Resume banner (detects interruptions, saved & per-URL progress).
        self._smart_banner_frame = tk.Frame(
            setup_card, bg=self.palette.border_strong, bd=0, highlightthickness=0
        )
        self._smart_banner_inner = tk.Frame(
            self._smart_banner_frame, bg=self.palette.bg_subtle, padx=10, pady=7
        )
        self._smart_banner_inner.pack(fill="x", padx=1, pady=1)
        self._smart_banner_label = tk.Label(
            self._smart_banner_inner,
            textvariable=self._smart_banner_var,
            bg=self.palette.bg_subtle,
            fg=self.palette.fg_primary,
            font=("Segoe UI", 9),
            justify="left",
            anchor="w",
            wraplength=540,
        )
        self._smart_banner_label.pack(side="left", fill="x", expand=True, padx=(0, 10))
        smart_btns = ttk.Frame(self._smart_banner_inner, style="Card.TFrame")
        smart_btns.pack(side="right", anchor="n")
        self._smart_banner_btn = ttk.Button(
            smart_btns,
            text="Resume Now",
            style="Accent.TButton",
            command=self._on_smart_banner_action,
        )
        self._smart_banner_btn.pack(side="left")
        ttk.Button(
            smart_btns,
            text="Dismiss",
            style="Small.TButton",
            command=self._on_dismiss_smart_banner,
        ).pack(side="left", padx=(5, 0))

        # Primary Action Bar — crisp discoverable buttons
        action_row = ttk.Frame(self.body, style="App.TFrame")
        action_row.pack(fill="x", pady=(0, 10))

        self.btn_primary = ttk.Button(
            action_row, text="Download Files", style="Accent.TButton", command=self._on_primary_click
        )
        self.btn_primary.pack(side="left", padx=(0, 8))

        self.btn_preview = ttk.Button(
            action_row,
            text="Preview First",
            style="Control.TButton",
            command=lambda: self._start_run("scan_only"),
        )
        self.btn_preview.pack(side="left")

        self.btn_cancel = ttk.Button(
            action_row, text="Cancel", style="Control.TButton", command=self._on_cancel_session
        )

        self.more_btn = ttk.Menubutton(action_row, text="More ▾", style="Menu.TMenubutton")
        self.more_menu = tk.Menu(self.more_btn, tearoff=0)
        self._tk_menus.append(self.more_menu)
        self._lbl_retry = "Retry Failed / Daily-Limit Files"
        self._lbl_verify = "Verify & Repair Downloaded Files"
        self._lbl_clear_session = "Clear Queue (Keep Saved Files)"
        self._lbl_report = "Export Summary Report…"
        self.more_menu.add_command(label="Open Previous Download Folder…", command=self._on_load_session)
        self.more_menu.add_command(label=self._lbl_verify, command=lambda: self._start_run("verify_and_repair"))
        self.more_menu.add_command(label=self._lbl_retry, command=lambda: self._start_run("retry_failed"))
        self.more_menu.add_command(label=self._lbl_clear_session, command=self._on_clear_session)
        self.more_menu.add_command(label=self._lbl_report, command=self._on_export_report)
        self.more_menu.add_separator()
        self.more_menu.add_command(label="Check for Updates…", command=self._on_check_updates_click)
        self.more_menu.add_separator()
        menu_sc_label = "Add to Start Menu" if sys.platform == "win32" else "Add to App List"
        self.more_menu.add_command(label="Add Desktop Shortcut", command=self._quick_add_desktop_sc)
        self.more_menu.add_command(label=menu_sc_label, command=self._quick_add_start_sc)
        self.more_btn["menu"] = self.more_menu
        self.more_btn.pack(side="right")

        self.btn_toggle_details = ttk.Button(
            action_row, text="Hide Files", style="Secondary.TButton", command=self._on_toggle_details
        )
        self.btn_toggle_details.pack(side="right", padx=(0, 8))

        # Progress Card (always easy to read at a glance)
        pg_outer, pg_card = self._make_card(self.body, padding=12)
        pg_outer.pack(fill="x", pady=(0, 10))
        self._pg_card = pg_card

        top_pg = ttk.Frame(pg_card, style="Card.TFrame")
        top_pg.pack(fill="x")
        self.phase_var = tk.StringVar(value="Ready — paste a link to begin")
        ttk.Label(top_pg, textvariable=self.phase_var, style="StatusBig.TLabel").pack(side="left")
        self.summary_var = tk.StringVar(value="")
        ttk.Label(top_pg, textvariable=self.summary_var, style="CardTitle.TLabel").pack(side="right")

        self.overall_pb = ttk.Progressbar(
            pg_card, style="MonoMain.Horizontal.TProgressbar", mode="determinate", maximum=100.0
        )
        self.overall_pb.pack(fill="x", pady=(7, 5))

        cur_row = ttk.Frame(pg_card, style="Card.TFrame")
        cur_row.pack(fill="x")
        self.current_file_var = tk.StringVar(value="")
        ttk.Label(cur_row, textvariable=self.current_file_var, style="Muted.TLabel").pack(
            side="left", fill="x", expand=True
        )
        self.speed_eta_var = tk.StringVar(value="")
        ttk.Label(cur_row, textvariable=self.speed_eta_var, style="Muted.TLabel").pack(side="right")

        self.file_pb = ttk.Progressbar(
            pg_card, style="MonoSub.Horizontal.TProgressbar", mode="determinate", maximum=100.0
        )
        self.file_pb.pack(fill="x", pady=(4, 0))

        # Collapsible Workspace Notebook: Files + Activity
        self.notebook = ttk.Notebook(self.body)
        self.notebook.pack(fill="both", expand=True)

        queue_tab = ttk.Frame(self.notebook, style="Card.TFrame", padding=10)
        self.notebook.add(queue_tab, text="  Files  ")

        # Filter pills + search + contextual retry button
        pill_bar = ttk.Frame(queue_tab, style="Card.TFrame")
        pill_bar.pack(fill="x", pady=(0, 7))
        pills_left = ttk.Frame(pill_bar, style="Card.TFrame")
        pills_left.pack(side="left", fill="x")
        for key, label in (
            ("all", "All"),
            ("waiting", "Waiting"),
            ("done", "Saved"),
            ("attention", "Attention"),
        ):
            pill = FilterPill(
                pills_left,
                text=label,
                key=key,
                on_click=self._on_select_filter_pill,
                palette=self.palette,
                active=(key == "all"),
            )
            pill.pack(side="left", padx=(0, 5))
            self._filter_pills[key] = pill

        self.btn_retry_inline = ttk.Button(
            pill_bar,
            text="Retry Failed",
            style="Small.TButton",
            command=lambda: self._start_run("retry_failed"),
        )
        # Packed dynamically only when attention items exist.

        search_wrap = ttk.Frame(pill_bar, style="Card.TFrame")
        search_wrap.pack(side="right")
        ttk.Label(search_wrap, text="Find:", style="Muted.TLabel").pack(side="left", padx=(0, 5))
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._refresh_tree())
        self.search_entry = ttk.Entry(search_wrap, textvariable=self.search_var, width=20)
        self.search_entry.pack(side="left")

        # Table area
        tree_container = ttk.Frame(queue_tab, style="Card.TFrame")
        tree_container.pack(fill="both", expand=True)
        self._tree_container = tree_container

        columns = ("name", "size", "status", "note")
        self.tree = ttk.Treeview(tree_container, columns=columns, show="headings", selectmode="browse")
        col_specs = [
            ("name", "File", 340, "w"),
            ("size", "Size", 90, "e"),
            ("status", "Status", 130, "w"),
            ("note", "Note", 280, "w"),
        ]
        for col_id, heading, width, anchor in col_specs:
            self.tree.heading(col_id, text=heading, command=lambda c=col_id: self._sort_by(c))
            self.tree.column(col_id, width=width, minwidth=65, anchor=anchor)

        yscroll = ttk.Scrollbar(tree_container, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=yscroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        tree_container.rowconfigure(0, weight=1)
        tree_container.columnconfigure(0, weight=1)

        # Compact centered empty-state label (never overlaps heading row or borders)
        self.empty_label = ttk.Label(
            self.tree,
            text="No files yet — paste a shared link above and click Download.",
            style="Empty.TLabel",
            justify="center",
        )
        self.empty_label.place(relx=0.5, rely=0.66, anchor="center")

        # Discoverable inline Selected-Item Inspector Bar (no guessing right-click exists!)
        ins_div = tk.Frame(queue_tab, bg=self.palette.border, height=1)
        ins_div.pack(fill="x", pady=(6, 0))
        self._divider_frames.append(ins_div)
        self._inspector = ttk.Frame(queue_tab, style="Card.TFrame", padding=(2, 6, 2, 0))
        self._inspector.pack(fill="x")

        self.inspector_var = tk.StringVar(value="Select any file to view details or actions.")
        ttk.Label(self._inspector, textvariable=self.inspector_var, style="Muted.TLabel").pack(
            side="left", fill="x", expand=True, padx=(0, 8)
        )
        self._ins_btns: list[ttk.Button] = []
        for label, cmd in (
            ("Open", self._ctx_open_file),
            ("Folder", self._ctx_show_in_folder),
            ("Copy Link", self._ctx_copy_url),
            ("Retry", self._ctx_retry_item),
            ("Skip", self._ctx_toggle_skip),
        ):
            b = ttk.Button(self._inspector, text=label, style="Small.TButton", command=cmd, state="disabled")
            b.pack(side="left", padx=(4, 0))
            self._ins_btns.append(b)
        self._ins_skip_btn = self._ins_btns[-1]

        # Right-click context menu (kept for power users)
        self.ctx_menu = tk.Menu(self.root, tearoff=0)
        self._tk_menus.append(self.ctx_menu)
        self.ctx_menu.add_command(label="Open File", command=self._ctx_open_file)
        self.ctx_menu.add_command(label="Show in Folder", command=self._ctx_show_in_folder)
        self.ctx_menu.add_command(label="Copy Drive Link", command=self._ctx_copy_url)
        self.ctx_menu.add_separator()
        self.ctx_menu.add_command(label="Try Again", command=self._ctx_retry_item)
        self.ctx_menu.add_command(label="Skip / Include", command=self._ctx_toggle_skip)

        # Activity tab
        log_tab = ttk.Frame(self.notebook, style="Card.TFrame", padding=10)
        self.notebook.add(log_tab, text="  Activity  ")

        log_bar = ttk.Frame(log_tab, style="Card.TFrame")
        log_bar.pack(fill="x", pady=(0, 6))
        ttk.Label(log_bar, text="Recent events & troubleshooting details", style="Muted.TLabel").pack(side="left")
        ttk.Button(log_bar, text="Save Log…", style="Small.TButton", command=self._on_save_log).pack(
            side="right", padx=(5, 0)
        )
        ttk.Button(log_bar, text="Copy", style="Small.TButton", command=self._on_copy_log).pack(
            side="right", padx=(5, 0)
        )
        ttk.Button(log_bar, text="Clear", style="Small.TButton", command=self._on_clear_log).pack(side="right")

        self.log_text = scrolledtext.ScrolledText(
            log_tab,
            state="disabled",
            wrap="word",
            font=("Consolas", 9),
            relief="solid",
            bd=1,
            highlightthickness=0,
            padx=8,
            pady=6,
        )
        self.log_text.pack(fill="both", expand=True)

    def _apply_theme(self, p: ThemePalette, *, update_titlebar: bool = True) -> None:
        self.palette = p
        configure_ttk_styles(self.root, p)
        self.root.configure(bg=p.bg_app)
        if update_titlebar:
            apply_windows_titlebar_theme(self.root, p.is_dark)

        for bf in self._border_frames:
            bf.configure(bg=p.border)
        for df in self._divider_frames:
            df.configure(bg=p.border)
        if self._icon_label is not None:
            self._icon_label.configure(bg=p.bg_card)
        if self._access_warn_frame is not None:
            self._access_warn_frame.configure(bg=p.border_strong)
        if self._access_warn_inner is not None:
            self._access_warn_inner.configure(bg=p.bg_subtle)
        if self._access_warn_label is not None:
            self._access_warn_label.configure(bg=p.bg_subtle, fg=p.fg_primary)
        if self._smart_banner_frame is not None:
            self._smart_banner_frame.configure(bg=p.border_strong)
        if self._smart_banner_inner is not None:
            self._smart_banner_inner.configure(bg=p.bg_subtle)
        if self._smart_banner_label is not None:
            self._smart_banner_label.configure(bg=p.bg_subtle, fg=p.fg_primary)

        self.btn_theme.configure(text=theme_button_label(self.settings.theme_mode))
        self._paint_settings_unread_dot()
        for pill in self._filter_pills.values():
            pill.apply_palette(p)
        if hasattr(self, "toast"):
            self.toast.apply_palette(p)

        self.url_text.configure(
            bg=p.bg_input,
            fg=p.fg_placeholder if self._has_placeholder else p.fg_primary,
            insertbackground=p.fg_primary,
            selectbackground=p.accent_bg,
            selectforeground=p.accent_fg,
        )
        self.log_text.configure(
            bg=p.bg_log,
            fg=p.fg_log,
            insertbackground=p.fg_log,
            selectbackground=p.accent_bg,
            selectforeground=p.accent_fg,
        )
        self.log_text.tag_configure("INFO", foreground=p.fg_muted)
        self.log_text.tag_configure("OK", foreground=p.fg_primary)
        self.log_text.tag_configure("WARN", foreground=p.fg_primary)
        self.log_text.tag_configure("ERROR", foreground=p.fg_primary)

        for m in self._tk_menus:
            m.configure(
                bg=p.menu_bg,
                fg=p.menu_fg,
                activebackground=p.menu_active_bg,
                activeforeground=p.menu_active_fg,
                relief="solid",
                bd=1,
            )

        self.tree.tag_configure("done", foreground=p.fg_primary, background=p.bg_card)
        self.tree.tag_configure("done_alt", foreground=p.fg_primary, background=p.row_alt)
        self.tree.tag_configure("downloading", foreground=p.row_active_fg, background=p.row_active_bg)
        self.tree.tag_configure("paused", foreground=p.fg_primary, background=p.bg_card)
        self.tree.tag_configure("quota_exceeded", foreground=p.fg_primary, background=p.row_alt)
        self.tree.tag_configure("failed", foreground=p.fg_primary, background=p.row_alt)
        self.tree.tag_configure("access_denied", foreground=p.fg_primary, background=p.row_alt)
        self.tree.tag_configure("not_found", foreground=p.fg_muted, background=p.bg_card)
        self.tree.tag_configure("skipped", foreground=p.fg_muted, background=p.bg_card)
        self.tree.tag_configure("unsupported", foreground=p.fg_muted, background=p.bg_card)
        self.tree.tag_configure("pending", foreground=p.fg_primary, background=p.bg_card)

    def _on_cycle_theme(self) -> None:
        self.settings.theme_mode = next_theme_mode(self.settings.theme_mode)
        self._apply_theme(resolve_palette(self.settings.theme_mode))
        self._refresh_tree()
        self._persist_settings()
        self.toast.show(f"Theme: {self.settings.theme_mode.title()}")

    def _on_preview_theme_mode(self, mode: str) -> None:
        self.settings.theme_mode = mode
        self._apply_theme(resolve_palette(mode))
        self._refresh_tree()

    def _poll_system_theme(self) -> None:
        if self.settings.theme_mode == "auto":
            latest = resolve_palette("auto")
            if latest.name != self.palette.name:
                self._apply_theme(latest)
                self._refresh_tree()
        self.root.after(2500, self._poll_system_theme)

    def _on_toggle_details(self) -> None:
        self._details_visible = not self._details_visible
        if self._details_visible:
            self.notebook.pack(fill="both", expand=True)
            self.btn_toggle_details.configure(text="Hide Files")
            if self.root.winfo_height() < 560:
                self.root.geometry(f"{self.root.winfo_width()}x680")
        else:
            self.notebook.pack_forget()
            self.btn_toggle_details.configure(text="Show Files")
            self.root.update_idletasks()
            compact_h = max(360, self.body.winfo_reqheight() + 92)
            self.root.geometry(f"{self.root.winfo_width()}x{compact_h}")

    def _bind_events(self) -> None:
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.dest_var.trace_add("write", self._schedule_dest_check)
        self.url_text.bind("<FocusIn>", self._on_url_focus_in)
        self.url_text.bind("<FocusOut>", self._on_url_focus_out)
        self.url_text.bind("<KeyRelease>", self._schedule_url_validate)
        self.url_text.bind("<<Paste>>", lambda _e: self.root.after(30, self._on_url_changed))
        self.tree.bind("<Button-3>", self._on_tree_right_click)
        self.tree.bind("<Double-1>", lambda _e: self._ctx_open_file())
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._update_inspector())
        self.root.bind("<Configure>", self._on_window_resize)
        self.root.bind("<FocusIn>", self._on_window_focus_in)
        self.root.bind("<Control-Return>", lambda _e: self._on_primary_click())
        self.root.bind("<Control-f>", self._focus_search)
        self.root.bind("<Control-comma>", lambda _e: self._on_open_settings())
        self.root.bind("<F5>", lambda _e: self._on_check_updates_click())

    def _focus_search(self, _e=None) -> None:
        if not self._details_visible:
            self._on_toggle_details()
        self.notebook.select(0)
        self.search_entry.focus_set()

    def _on_window_resize(self, event: tk.Event) -> None:
        if event.widget is not self.root:
            return
        if self._resize_after_id:
            try:
                self.root.after_cancel(self._resize_after_id)
            except tk.TclError:
                pass
        self._resize_after_id = self.root.after(60, self._adjust_responsive_layout)

    def _adjust_responsive_layout(self) -> None:
        self._resize_after_id = None
        w = self.root.winfo_width()
        h = self.root.winfo_height()

        # Compact breakpoint (<760px): prevent header crowding and hide verbose Note column.
        is_compact = w < 760
        if is_compact != self._compact_width:
            self._compact_width = is_compact
            if self._subtitle_label is not None:
                if is_compact:
                    self._subtitle_label.pack_forget()
                else:
                    self._subtitle_label.pack(anchor="w", pady=(1, 0))
            self.btn_open_folder.configure(text="Open" if is_compact else "Open Folder")
            self.btn_preview.configure(text="Preview" if is_compact else "Preview First")
            if is_compact:
                self.tree["displaycolumns"] = ("name", "size", "status")
            else:
                self.tree["displaycolumns"] = ("name", "size", "status", "note")

        # Adapt URL box height to shorter viewports.
        desired_url_h = 2 if h < 620 else 3
        if int(self.url_text.cget("height")) != desired_url_h:
            self.url_text.configure(height=desired_url_h)
        if self._access_warn_label is not None and w > 240:
            self._access_warn_label.configure(wraplength=max(240, w - 190))
        if self._smart_banner_label is not None and w > 280:
            self._smart_banner_label.configure(wraplength=max(220, w - 280))

        # Proportionally scale visible Treeview columns.
        if self._details_visible:
            tw = self.tree.winfo_width()
            if tw > 260:
                usable = tw - 24
                w_size = 86
                w_status = max(115, min(150, int(usable * (0.24 if is_compact else 0.16))))
                if is_compact:
                    w_name = max(140, usable - w_size - w_status)
                    self.tree.column("name", width=w_name)
                    self.tree.column("size", width=w_size)
                    self.tree.column("status", width=w_status)
                else:
                    w_name = max(190, int((usable - w_size - w_status) * 0.54))
                    w_note = max(130, usable - w_size - w_status - w_name)
                    self.tree.column("name", width=w_name)
                    self.tree.column("size", width=w_size)
                    self.tree.column("status", width=w_status)
                    self.tree.column("note", width=w_note)

    # --- Live URL validation & placeholder helpers ---

    def _schedule_url_validate(self, _e=None) -> None:
        if self._url_trace_after_id:
            try:
                self.root.after_cancel(self._url_trace_after_id)
            except tk.TclError:
                pass
        self._url_trace_after_id = self.root.after(120, self._on_url_changed)

    def _on_url_changed(self) -> None:
        self._url_trace_after_id = None
        self._smart_dismissed_key = None
        self._cancel_net_retry()
        self._update_url_badge()
        self._refresh_smart_detection()
        self._update_buttons()
        self._schedule_access_check()

    def _cancel_access_check(self) -> None:
        if self._access_check_after_id:
            try:
                self.root.after_cancel(self._access_check_after_id)
            except tk.TclError:
                pass
            self._access_check_after_id = None

    def _hide_access_warning(self) -> None:
        if self._access_warn_visible and self._access_warn_frame is not None:
            self._access_warn_frame.pack_forget()
            self._access_warn_visible = False
        self._access_warn_var.set("")

    def _schedule_access_check(self, delay_ms: int = 600) -> None:
        self._cancel_access_check()
        self._access_check_gen += 1
        raw = self._get_url_text()
        if not raw:
            self._access_results.clear()
            self._hide_access_warning()
            self._update_url_badge()
            return
        parsed, _ = parse_urls_from_text(raw)
        if not parsed:
            self._access_results.clear()
            self._hide_access_warning()
            return
        # Drop results for URLs that were removed, keeping cached verdicts for remaining ones.
        live = {p.canonical_url for p in parsed}
        for k in list(self._access_results):
            if k not in live:
                del self._access_results[k]
        self._render_access_warning(parsed)
        self._access_check_after_id = self.root.after(delay_ms, self._start_access_check)

    def _start_access_check(self, force: bool = False) -> None:
        self._cancel_access_check()
        if self._closing:
            return
        raw = self._get_url_text()
        if not raw:
            self._access_results.clear()
            self._hide_access_warning()
            self._update_url_badge()
            return
        parsed, _ = parse_urls_from_text(raw)
        if not parsed:
            self._access_results.clear()
            self._hide_access_warning()
            return

        now = time.monotonic()
        cache_ttl = 300.0
        to_check = []
        seen_keys: set[tuple[str, str]] = set()
        if force:
            for p in parsed:
                self._access_cache.pop((p.item_id, p.resource_key or ""), None)
                self._access_results.pop(p.canonical_url, None)

        for p in parsed:
            ckey = (p.item_id, p.resource_key or "")
            cached = self._access_cache.get(ckey)
            if not force and cached is not None and (now - cached[0]) < cache_ttl:
                self._access_results[p.canonical_url] = (p.item_id, cached[1], cached[2])
            elif ckey not in seen_keys:
                seen_keys.add(ckey)
                to_check.append(p)

        self._render_access_warning(parsed)
        if not to_check:
            if force:
                self.toast.show("✓ All links are public")
            return

        if force:
            if self._access_warn_visible:
                self._access_warn_var.set("Checking link access…")
            else:
                self.toast.show("Checking link access…", duration_ms=3000)

        self._access_check_gen += 1
        gen = self._access_check_gen
        settings_snap = self.settings
        urls_snap = list(parsed)

        def _worker() -> None:
            client = None
            results: list[tuple[str, str, str, str, str]] = []
            try:
                client = self._client_factory(settings_snap)
                for p in to_check:
                    if self._closing or gen != self._access_check_gen:
                        return
                    try:
                        state, detail = client.check_link_access(
                            p.item_id,
                            hint_kind=p.kind,
                            resource_key=p.resource_key,
                        )
                    except Exception:
                        state, detail = "unknown", "Could not verify access right now"
                    results.append((p.canonical_url, p.item_id, p.resource_key or "", state, detail))
            except Exception:
                return
            finally:
                sess = getattr(client, "session", None)
                if sess is not None:
                    try:
                        sess.close()
                    except Exception:
                        pass
            if not self._closing and gen == self._access_check_gen:
                self.event_queue.put(
                    EngineEvent(
                        type="access_check_done",
                        payload={
                            "gen": gen,
                            "urls_snap": urls_snap,
                            "results": results,
                            "force": force,
                        },
                    )
                )

        threading.Thread(target=_worker, daemon=True, name="LinkAccessCheck").start()

    def _on_access_check_done(
        self,
        *,
        gen: int,
        urls_snap: list,
        results: list[tuple[str, str, str, str, str]],
        force: bool,
    ) -> None:
        if self._closing or gen != self._access_check_gen:
            return
        now = time.monotonic()
        # Propagate results to any duplicate canonical URLs sharing (item_id, resource_key).
        by_ckey: dict[tuple[str, str], tuple[str, str]] = {}
        for canonical, item_id, rk, state, detail in results:
            ckey = (item_id, rk)
            by_ckey[ckey] = (state, detail)
            if state in ("public", "locked", "not_found"):
                self._access_cache[ckey] = (now, state, detail)
            self._access_results[canonical] = (item_id, state, detail)
        for p in urls_snap:
            hit = by_ckey.get((p.item_id, p.resource_key or ""))
            if hit is not None:
                self._access_results[p.canonical_url] = (p.item_id, hit[0], hit[1])

        current_parsed, _ = parse_urls_from_text(self._get_url_text())
        self._render_access_warning(current_parsed)
        if force and current_parsed:
            bad = [
                p for p in current_parsed
                if self._access_results.get(p.canonical_url, ("", "", ""))[1] in ("locked", "not_found")
            ]
            unknown = [
                p for p in current_parsed
                if self._access_results.get(p.canonical_url, ("", "", ""))[1] == "unknown"
            ]
            if not bad and not unknown:
                self.toast.show("✓ All links are public")
            elif not bad and unknown:
                self.toast.show("Could not verify link access right now")

    def _render_access_warning(self, parsed: list) -> None:
        bad_items: list[tuple[str, str]] = []
        seen_urls: set[str] = set()
        for p in parsed:
            if p.canonical_url in seen_urls:
                continue
            seen_urls.add(p.canonical_url)
            res = self._access_results.get(p.canonical_url)
            if res and res[1] in ("locked", "not_found"):
                bad_items.append((p.canonical_url, res[1]))

        if not bad_items:
            self._hide_access_warning()
            self._update_url_badge()
            return

        if len(parsed) == 1:
            _, state = bad_items[0]
            if state == "locked":
                msg = (
                    "⚠ This link isn't public. Open it in Google Drive → Share → "
                    '"Anyone with the link" (Viewer), then click Recheck.'
                )
            else:
                msg = "⚠ This link was not found or has been removed. Double-check the URL."
        else:
            has_locked = any(st == "locked" for _, st in bad_items)
            if has_locked:
                header = (
                    f"⚠ {len(bad_items)} of {len(parsed)} links are not open "
                    '(set Share → "Anyone with the link"):'
                )
            else:
                header = f"⚠ {len(bad_items)} of {len(parsed)} links were not found or were removed:"
            lines = [header]
            for url, st in bad_items[:8]:
                reason = "Private / locked" if st == "locked" else "Not found / removed"
                lines.append(f"  • {url}  —  {reason}")
            if len(bad_items) > 8:
                lines.append(f"  … and {len(bad_items) - 8} more")
            msg = "\n".join(lines)

        self._access_warn_var.set(msg)
        if not self._access_warn_visible and self._access_warn_frame is not None:
            pack_kw: dict[str, object] = {"fill": "x", "pady": (0, 8)}
            if self._s2_hdr is not None:
                pack_kw["before"] = self._s2_hdr
            self._access_warn_frame.pack(**pack_kw)
            self._access_warn_visible = True
        self._update_url_badge()

    @staticmethod
    def _format_access_issues_message(issues: list[dict[str, str]]) -> str:
        deduped: list[tuple[str, str]] = []
        seen: set[str] = set()
        for entry in issues:
            url = str(entry.get("url") or "").strip()
            reason = str(entry.get("reason") or "locked").strip()
            if not url or url in seen:
                continue
            seen.add(url)
            deduped.append((url, reason))
        if not deduped:
            return ""
        if len(deduped) == 1:
            url, reason = deduped[0]
            if reason == "not_found":
                return (
                    f"This link was not found or has been removed:\n\n"
                    f"• {url}\n\n"
                    "Please check the URL and try again."
                )
            return (
                f"This link isn't public, so it could not be accessed:\n\n"
                f"• {url}\n\n"
                'Open it in Google Drive → Share → change access to "Anyone with the link" '
                "(Viewer), then click Download again."
            )
        has_locked = any(r == "locked" for _, r in deduped)
        lines = [
            f"{len(deduped)} link(s) could not be opened (any other public links were processed normally):"
        ]
        lines.append("")
        for url, reason in deduped[:15]:
            label = "Not found / removed" if reason == "not_found" else "Private / locked"
            lines.append(f"• {url}  —  {label}")
        if len(deduped) > 15:
            lines.append(f"… and {len(deduped) - 15} more")
        if has_locked:
            lines.append("")
            lines.append(
                'For private links, open Google Drive → Share → set to "Anyone with the link" '
                "(Viewer), then click Download again."
            )
        return "\n".join(lines)

    def _update_url_badge(self) -> None:
        raw = self._get_url_text()
        if not raw:
            self.url_badge_var.set("")
            self._url_badge_lbl.configure(style="Muted.TLabel")
            return
        parsed, invalid = parse_urls_from_text(raw)
        if parsed and not invalid:
            states = [self._access_results.get(p.canonical_url, ("", "", ""))[1] for p in parsed]
            bad_n = sum(1 for st in states if st in ("locked", "not_found"))
            pub_n = sum(1 for st in states if st == "public")
            folders = sum(1 for p in parsed if p.kind == ItemKind.FOLDER)
            if bad_n > 0:
                if len(parsed) == 1:
                    if states[0] == "locked":
                        self.url_badge_var.set('⚠ Private link — set to "Anyone with the link"')
                    else:
                        self.url_badge_var.set("⚠ Link not found")
                elif pub_n > 0:
                    self.url_badge_var.set(f"✓ {pub_n} open  •  ⚠ {bad_n} locked/missing")
                else:
                    self.url_badge_var.set(f"⚠ {bad_n} of {len(parsed)} not open")
                self._url_badge_lbl.configure(style="CardTitle.TLabel")
                return
            if pub_n == len(parsed):
                if len(parsed) == 1 and folders == 1:
                    self.url_badge_var.set("✓ 1 public folder ready")
                elif len(parsed) == 1:
                    self.url_badge_var.set("✓ 1 public link ready")
                else:
                    self.url_badge_var.set(f"✓ {len(parsed)} public links ready")
                self._url_badge_lbl.configure(style="SessionOk.TLabel")
                return
            if len(parsed) == 1 and folders == 1:
                self.url_badge_var.set("✓ 1 folder ready")
            elif len(parsed) == 1:
                self.url_badge_var.set("✓ 1 link ready")
            else:
                self.url_badge_var.set(f"✓ {len(parsed)} links ready")
            self._url_badge_lbl.configure(style="SessionOk.TLabel")
        elif parsed and invalid:
            states = [self._access_results.get(p.canonical_url, ("", "", ""))[1] for p in parsed]
            bad_n = sum(1 for st in states if st in ("locked", "not_found"))
            if bad_n > 0:
                self.url_badge_var.set(
                    f"✓ {len(parsed) - bad_n} valid  •  ⚠ {bad_n} locked/missing  •  {len(invalid)} skipped"
                )
            else:
                self.url_badge_var.set(f"✓ {len(parsed)} valid  •  ⚠ {len(invalid)} skipped")
            self._url_badge_lbl.configure(style="CardTitle.TLabel")
        else:
            self.url_badge_var.set("⚠ Use a Google Drive / Docs share link")
            self._url_badge_lbl.configure(style="Muted.TLabel")

    def _set_placeholder(self) -> None:
        if not self.url_text.get("1.0", "end").strip():
            self._has_placeholder = True
            self.url_text.configure(fg=self.palette.fg_placeholder)
            self.url_text.delete("1.0", "end")
            self.url_text.insert("1.0", URL_PLACEHOLDER)

    def _clear_placeholder(self) -> None:
        if self._has_placeholder:
            self._has_placeholder = False
            self.url_text.delete("1.0", "end")
            self.url_text.configure(fg=self.palette.fg_primary)

    def _get_url_text(self) -> str:
        if self._has_placeholder:
            return ""
        return self.url_text.get("1.0", "end").strip()

    def _on_url_focus_in(self, _e=None) -> None:
        self._clear_placeholder()

    def _on_url_focus_out(self, _e=None) -> None:
        if not self.url_text.get("1.0", "end").strip():
            self._set_placeholder()
        self._update_url_badge()
        self._update_buttons()

    def _schedule_dest_check(self, *_args) -> None:
        if self._dest_trace_after_id:
            try:
                self.root.after_cancel(self._dest_trace_after_id)
            except tk.TclError:
                pass
        self._smart_dismissed_key = None
        self._dest_trace_after_id = self.root.after(
            350, lambda: self._check_existing_session(load_items=not self.engine.is_running)
        )

    def _append_log(self, level: str, message: str, ts: Optional[float] = None) -> None:
        stamp = datetime.fromtimestamp(ts or datetime.now().timestamp()).strftime("%H:%M:%S")
        line = f"[{stamp}] [{level:5s}] {message}\n"
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line, level if level in ("INFO", "OK", "WARN", "ERROR") else "INFO")
        line_count = int(self.log_text.index("end-1c").split(".")[0])
        if line_count > 4000:
            self.log_text.delete("1.0", "1000.0")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _persist_settings(self) -> None:
        self.settings.last_dest_dir = self.dest_var.get().strip()
        try:
            self.settings.window_geometry = self.root.geometry()
        except tk.TclError:
            pass
        save_settings(self.settings)

    def _update_free_disk_badge(self, dest: str) -> None:
        if not dest:
            self.disk_free_var.set("")
            return
        try:
            free = get_free_disk_bytes(dest)
            self.disk_free_var.set(f"{format_bytes(free)} free")
        except OSError:
            self.disk_free_var.set("")

    # --- Smart task detection, per-URL progress & internet-reconnect resume ---

    @staticmethod
    def _default_net_probe() -> bool:
        try:
            with socket.create_connection(("drive.google.com", 443), timeout=4):
                return True
        except OSError:
            return False

    def _record_recent_tasks(self, dest: str, root_ids: list[str]) -> None:
        if not dest or not root_ids:
            return
        norm_dest = os.path.normpath(dest)
        changed = False
        for rid in root_ids:
            if not rid:
                continue
            if self.settings.recent_tasks.get(rid) != norm_dest:
                self.settings.recent_tasks[rid] = norm_dest
                changed = True
        if changed:
            while len(self.settings.recent_tasks) > 40:
                oldest_key = next(iter(self.settings.recent_tasks))
                del self.settings.recent_tasks[oldest_key]
            try:
                save_settings(self.settings)
            except Exception:
                pass

    def _hide_smart_banner(self) -> None:
        if self._smart_banner_visible and self._smart_banner_frame is not None:
            self._smart_banner_frame.pack_forget()
            self._smart_banner_visible = False
        self._smart_banner_action = None
        self._smart_banner_var.set("")

    def _show_smart_banner(
        self,
        key: str,
        text: str,
        *,
        btn_text: Optional[str] = None,
        action=None,
    ) -> None:
        if self._smart_dismissed_key == key or self._smart_banner_frame is None:
            self._hide_smart_banner()
            return
        self._smart_banner_var.set(text)
        self._smart_banner_action = action
        if self._smart_banner_btn is not None:
            if btn_text and action is not None:
                self._smart_banner_btn.configure(text=btn_text)
                if not self._smart_banner_btn.winfo_ismapped():
                    self._smart_banner_btn.pack(side="left")
            elif self._smart_banner_btn.winfo_ismapped():
                self._smart_banner_btn.pack_forget()
        if not self._smart_banner_visible:
            self._smart_banner_frame.pack(fill="x", pady=(6, 0))
            self._smart_banner_visible = True

    def _on_smart_banner_action(self) -> None:
        fn = self._smart_banner_action
        if callable(fn):
            fn()

    def _on_dismiss_smart_banner(self) -> None:
        self._smart_dismissed_key = self._current_smart_banner_key
        self._hide_smart_banner()

    def _switch_and_resume(self, target_dir: str) -> None:
        if not target_dir or not os.path.isdir(target_dir):
            self.toast.show("That folder is no longer available")
            return
        self._cancel_net_retry()
        self._smart_dismissed_key = None
        self.dest_var.set(os.path.normpath(target_dir))
        self._persist_settings()
        self._check_existing_session(load_items=True)
        self._start_run("resume")

    def _format_bytes_pair(self, done_b: int, total_b: int) -> str:
        if total_b > 0:
            return f"{format_bytes(done_b)} / {format_bytes(total_b)}"
        if done_b > 0:
            return format_bytes(done_b)
        return ""

    def _find_other_saved_task(
        self,
        current_dest: str,
        item_ids: Optional[list[str]] = None,
        *,
        interrupted_only: bool = False,
    ) -> Optional[tuple[str, dict[str, object]]]:
        cur_norm = os.path.normcase(os.path.abspath(current_dest)) if current_dest else ""
        checked_dirs: set[str] = set()
        candidates: list[str] = []
        if item_ids:
            for iid in item_ids:
                p = self.settings.recent_tasks.get(iid)
                if p:
                    candidates.append(p)
        else:
            candidates.extend(reversed(list(self.settings.recent_tasks.values())))

        for d in candidates:
            if not d or not os.path.isdir(d):
                continue
            nd = os.path.normcase(os.path.abspath(d))
            if nd == cur_norm or nd in checked_dirs:
                continue
            checked_dirs.add(nd)
            if not has_state_db(d):
                continue
            try:
                pinfo = inspect_task_progress(d, item_ids=item_ids)
            except Exception:
                continue
            if item_ids and pinfo["total"] == 0:
                continue
            if interrupted_only:
                if pinfo["left"] > 0 and (pinfo["has_interrupted"] or pinfo["paused"] > 0):
                    return d, pinfo
            elif pinfo["total"] > 0:
                return d, pinfo
        return None

    def _refresh_smart_detection(self) -> None:
        """Inspect pasted URLs against current folder (and remembered folders) and update banner + mode."""
        if self.engine.is_running:
            self._hide_smart_banner()
            return
        dest = self.dest_var.get().strip()
        raw_urls = self._get_url_text()
        parsed, _ = parse_urls_from_text(raw_urls) if raw_urls else ([], [])
        pasted_ids = [p.item_id for p in parsed]

        info = self._last_task_info or inspect_task_progress(dest)
        by_root: dict[str, dict[str, object]] = info.get("by_root", {})  # type: ignore[assignment]
        self._current_smart_banner_key = ""

        # Case 1: User has pasted URL(s) in Step 1 -> inspect each exact URL against current folder.
        if parsed:
            matched: list[tuple[object, dict[str, object]]] = []
            unmatched: list[object] = []
            for p in parsed:
                rec = by_root.get(p.item_id)
                if rec is not None and int(rec.get("total", 0) or 0) > 0:
                    matched.append((p, rec))
                else:
                    unmatched.append(p)

            if matched:
                total_left = sum(int(r["left"]) for _, r in matched)
                total_failed = sum(int(r["failed"]) for _, r in matched)
                any_interrupted = any(bool(r["has_interrupted"]) for _, r in matched)
                if not unmatched and total_left > 0:
                    self._smart_primary_mode = "resume"
                elif unmatched and total_left > 0:
                    self._smart_primary_mode = "scan_and_download"
                elif not unmatched and total_failed > 0:
                    self._smart_primary_mode = "retry_failed"
                else:
                    self._smart_primary_mode = "scan_and_download"

                key = f"urls:{dest}:{','.join(sorted(set(pasted_ids)))}:{total_left}:{total_failed}:{int(info.get('done', 0))}"
                self._current_smart_banner_key = key

                if len(parsed) == 1:
                    _, rec = matched[0]
                    bp = self._format_bytes_pair(int(rec["bytes_done"]), int(rec["bytes_total_known"]))
                    bp_txt = f" ({bp})" if bp else ""
                    if int(rec["left"]) > 0:
                        prefix = "⚡ Interrupted download detected" if any_interrupted else "↻ Saved progress for this link"
                        part_note = (
                            f" • {rec['part_count']} partial temp file(s)"
                            if int(rec["part_count"]) > 0
                            else ""
                        )
                        self._show_smart_banner(
                            key,
                            f"{prefix}: {rec['done']} of {rec['total']} saved{bp_txt} — {rec['left']} left{part_note}.",
                            btn_text="Resume Now",
                            action=lambda: self._start_run("resume"),
                        )
                    elif int(rec["failed"]) > 0:
                        self._show_smart_banner(
                            key,
                            f"⚠ Previously stopped with {rec['failed']} failed file(s): "
                            f"{rec['done']} of {rec['total']} saved{bp_txt}.",
                            btn_text="Retry Failed",
                            action=lambda: self._start_run("retry_failed"),
                        )
                    else:
                        self._show_smart_banner(
                            key,
                            f"✓ Already downloaded in this folder: {rec['done']} of {rec['total']} saved{bp_txt}.",
                        )
                else:
                    header = (
                        "⚡ Interrupted / saved progress found for your pasted links:"
                        if any_interrupted
                        else "↻ Progress check for your pasted links in this folder:"
                    )
                    lines = [header]
                    shown = 0
                    for p_obj, rec in matched:
                        if shown >= 5:
                            break
                        shown += 1
                        nm = str(rec["name"] or p_obj.item_id)
                        bp = self._format_bytes_pair(int(rec["bytes_done"]), int(rec["bytes_total_known"]))
                        bp_txt = f" ({bp})" if bp else ""
                        if int(rec["left"]) > 0:
                            lines.append(f"  • {nm} — {rec['done']}/{rec['total']} saved{bp_txt}, {rec['left']} left")
                        elif int(rec["failed"]) > 0:
                            lines.append(f"  • {nm} — {rec['done']}/{rec['total']} saved{bp_txt}, {rec['failed']} failed")
                        else:
                            lines.append(f"  • {nm} — ✓ Complete ({rec['done']}/{rec['total']}{bp_txt})")
                    for p_obj in unmatched:
                        if shown >= 6:
                            break
                        shown += 1
                        lines.append(f"  • {p_obj.canonical_url} — New (not in this folder yet)")
                    total_entries = len(matched) + len(unmatched)
                    if total_entries > shown:
                        lines.append(f"  … and {total_entries - shown} more")
                    if total_left > 0 and not unmatched:
                        self._show_smart_banner(
                            key, "\n".join(lines), btn_text="Resume Now", action=lambda: self._start_run("resume")
                        )
                    elif total_left > 0 and unmatched:
                        self._show_smart_banner(
                            key,
                            "\n".join(lines),
                            btn_text="Resume & Add New",
                            action=lambda: self._start_run("scan_and_download"),
                        )
                    elif total_failed > 0:
                        self._show_smart_banner(
                            key, "\n".join(lines), btn_text="Retry Failed", action=lambda: self._start_run("retry_failed")
                        )
                    else:
                        self._show_smart_banner(key, "\n".join(lines))
                return

            # Not found in current folder -> check remembered recent folders!
            self._smart_primary_mode = "scan_and_download"
            other = self._find_other_saved_task(dest, item_ids=pasted_ids)
            if other is not None:
                other_dir, other_info = other
                bp = self._format_bytes_pair(int(other_info["bytes_done"]), int(other_info["bytes_total_known"]))
                bp_txt = f" ({bp})" if bp else ""
                key = f"other:{other_dir}:{','.join(sorted(set(pasted_ids)))}"
                self._current_smart_banner_key = key
                if int(other_info["left"]) > 0:
                    self._show_smart_banner(
                        key,
                        f"↻ Saved progress found in another folder:\n{other_dir}\n"
                        f"{other_info['done']} of {other_info['total']} saved{bp_txt} — {other_info['left']} left.",
                        btn_text="Switch & Resume",
                        action=lambda d=other_dir: self._switch_and_resume(d),
                    )
                else:
                    self._show_smart_banner(
                        key,
                        f"✓ Already saved in another folder:\n{other_dir}\n"
                        f"{other_info['done']} of {other_info['total']} files{bp_txt}.",
                    )
                return

            # Orphan .gdrive_part files without DB when user pastes URL to resume
            if int(info.get("orphan_parts", 0) or 0) > 0:
                key = f"orphan:{dest}:{info['orphan_parts']}"
                self._current_smart_banner_key = key
                self._show_smart_banner(
                    key,
                    f"⚡ Found {info['orphan_parts']} unfinished temp download(s) "
                    f"({format_bytes(int(info['part_bytes']))}) in this folder. "
                    "Click Download Files to resume from them.",
                )
                return

            self._hide_smart_banner()
            return

        # Case 2: URL box is empty -> detect interrupted/saved task in current folder (or remembered folder).
        left = int(info.get("left", 0) or 0)
        failed = int(info.get("failed", 0) or 0)
        done = int(info.get("done", 0) or 0)
        total = int(info.get("total", 0) or 0)
        if info.get("has_db") and left > 0:
            self._smart_primary_mode = "resume"
            bp = self._format_bytes_pair(int(info["bytes_done"]), int(info["bytes_total_known"]))
            bp_txt = f" ({bp})" if bp else ""
            prefix = (
                "⚡ Interrupted download detected"
                if info.get("has_interrupted")
                else "↻ Saved task ready to resume"
            )
            part_note = (
                f" • {info['part_count']} partial file(s)"
                if int(info.get("part_count", 0) or 0) > 0
                else ""
            )
            key = f"dest:{dest}:{done}:{left}:{info.get('part_count', 0)}"
            self._current_smart_banner_key = key
            self._show_smart_banner(
                key,
                f"{prefix}: {done} of {total} saved{bp_txt} — {left} left{part_note}.",
                btn_text="Resume Now",
                action=lambda: self._start_run("resume"),
            )
            return

        if info.get("has_db") and failed > 0:
            self._smart_primary_mode = "retry_failed"
            key = f"dest_fail:{dest}:{done}:{failed}"
            self._current_smart_banner_key = key
            self._show_smart_banner(
                key,
                f"⚠ Previous run stopped with {failed} failed file(s) ({done} of {total} saved).",
                btn_text="Retry Failed",
                action=lambda: self._start_run("retry_failed"),
            )
            return

        self._smart_primary_mode = "scan_and_download"
        if int(info.get("orphan_parts", 0) or 0) > 0:
            key = f"orphan:{dest}:{info['orphan_parts']}"
            self._current_smart_banner_key = key
            self._show_smart_banner(
                key,
                f"⚡ Found {info['orphan_parts']} unfinished temp download(s) "
                f"({format_bytes(int(info['part_bytes']))}) in this folder — "
                "paste the original link(s) above to resume them.",
            )
            return

        other_int = self._find_other_saved_task(dest, interrupted_only=True)
        if other_int is not None:
            other_dir, other_info = other_int
            bp = self._format_bytes_pair(int(other_info["bytes_done"]), int(other_info["bytes_total_known"]))
            bp_txt = f" ({bp})" if bp else ""
            key = f"other_int:{other_dir}:{other_info['done']}:{other_info['left']}"
            self._current_smart_banner_key = key
            self._show_smart_banner(
                key,
                f"⚡ Interrupted download found in another folder:\n{other_dir}\n"
                f"{other_info['done']} of {other_info['total']} saved{bp_txt} — {other_info['left']} left.",
                btn_text="Switch & Resume",
                action=lambda d=other_dir: self._switch_and_resume(d),
            )
            return

        self._hide_smart_banner()

    def _cancel_net_retry(self) -> None:
        self._waiting_for_network = False
        self._net_retry_gen += 1
        if self._net_retry_after_id:
            try:
                self.root.after_cancel(self._net_retry_after_id)
            except tk.TclError:
                pass
            self._net_retry_after_id = None

    def _schedule_net_retry(self, delay_ms: int = 12000) -> None:
        if self._closing or not self.settings.auto_resume_on_reconnect:
            return
        self._waiting_for_network = True
        self._net_retry_gen += 1
        gen = self._net_retry_gen
        if self._net_retry_after_id:
            try:
                self.root.after_cancel(self._net_retry_after_id)
            except tk.TclError:
                pass
        self.phase_var.set("Internet dropped — auto-resuming when back online…")
        self._net_retry_after_id = self.root.after(delay_ms, lambda g=gen: self._run_net_probe(g))

    def _run_net_probe(self, gen: int) -> None:
        self._net_retry_after_id = None
        if self._closing or not self._waiting_for_network or gen != self._net_retry_gen or self.engine.is_running:
            return
        probe = self._net_probe_fn

        def _worker() -> None:
            online = False
            try:
                online = bool(probe())
            except Exception:
                online = False
            if not self._closing and gen == self._net_retry_gen:
                self.event_queue.put(EngineEvent(type="net_check_result", payload={"online": online, "gen": gen}))

        threading.Thread(target=_worker, daemon=True, name="NetReconnectCheck").start()

    def _on_net_check_result(self, online: bool, gen: int) -> None:
        if self._closing or not self._waiting_for_network or gen != self._net_retry_gen or self.engine.is_running:
            return
        if online:
            self._cancel_net_retry()
            dest = self.dest_var.get().strip()
            if has_state_db(dest):
                self._append_log("OK", "Internet connection restored — auto-resuming download.")
                self.toast.show("✓ Back online — resuming download")
                pinfo = inspect_task_progress(dest)
                mode = "retry_failed" if int(pinfo.get("failed", 0) or 0) > 0 else "resume"
                self._start_run(mode)
        else:
            self._schedule_net_retry(delay_ms=12000)

    def _check_existing_session(self, load_items: bool = False, on_launch: bool = False) -> None:
        dest = self.dest_var.get().strip()
        self._update_free_disk_badge(dest)
        info = inspect_task_progress(dest)
        self._last_task_info = info
        if dest and info["has_db"]:
            try:
                store = StateStore(dest)
                try:
                    summary = store.get_summary()
                    roots = store.get_roots()
                    items = store.get_items() if load_items else None
                finally:
                    store.close()
                if roots:
                    self._record_recent_tasks(dest, [r.root_id for r in roots])
                left = int(info["left"])
                issues = summary["failed"] + summary["quota_exceeded"] + summary["access_denied"]
                if left > 0 or issues > 0:
                    extra = f"  •  {issues} need attention" if issues else ""
                    prefix = "⚡ Interrupted" if info["has_interrupted"] else "✓ Saved session"
                    self.session_hint_var.set(
                        f"{prefix}: {summary['done']} of {summary['total']} saved, {left} left{extra}"
                    )
                else:
                    self.session_hint_var.set(
                        f"✓ Complete: {summary['done']} of {summary['total']} files saved here"
                    )
                self.session_hint_label.configure(style="SessionOk.TLabel")
                if load_items and items is not None:
                    self._apply_snapshot(items, summary)
                    if not self._get_url_text() and roots:
                        self._clear_placeholder()
                        self.url_text.insert("1.0", "\n".join(r.url for r in roots))
                        self._update_url_badge()
                        self._schedule_access_check(delay_ms=250)
                    self._append_log("INFO", f"Loaded previous session from: {dest}")
                # Optional automatic resume on launch when interrupted work exists.
                if (
                    on_launch
                    and self.settings.auto_resume_on_launch
                    and left > 0
                    and (info["has_interrupted"] or info["paused"] > 0)
                    and not self.engine.is_running
                ):
                    self.toast.show("⚡ Auto-resuming interrupted download…")
                    self._auto_resume_after_id = self.root.after(
                        900,
                        lambda: (
                            self._start_run("resume")
                            if (not self._closing and not self.engine.is_running and has_state_db(self.dest_var.get().strip()))
                            else None
                        ),
                    )
            except Exception as exc:
                self.session_hint_var.set(f"Could not read saved session: {exc}")
                self.session_hint_label.configure(style="SessionNone.TLabel")
        elif int(info.get("orphan_parts", 0) or 0) > 0:
            self.session_hint_var.set(
                f"⚡ Found {info['orphan_parts']} unfinished temp download(s) — paste original link(s) to continue."
            )
            self.session_hint_label.configure(style="CardTitle.TLabel")
            if load_items:
                self._apply_snapshot([], {})
        else:
            self.session_hint_var.set(
                "Downloads save one by one so you can pause and resume anytime."
            )
            self.session_hint_label.configure(style="SessionNone.TLabel")
            if load_items:
                self._apply_snapshot([], {})
        self._refresh_smart_detection()
        self._update_buttons()

    def _on_window_focus_in(self, event: tk.Event) -> None:
        if event.widget is not self.root or self._closing:
            return
        # Throttle focus checks (5s cooldown) so rapid Alt-Tab never triggers redundant checks.
        if (time.monotonic() - self._last_sc_check_mono) >= 5.0:
            self._check_shortcuts_tick(initial=False)

    def _schedule_shortcut_monitor(self) -> None:
        if self._closing or not self.root.winfo_exists():
            return
        # Skip work completely while minimized/hidden to save resources.
        try:
            if self.root.state() in ("normal", "zoomed"):
                self._check_shortcuts_tick(initial=False)
        except tk.TclError:
            return
        self.root.after(15000, self._schedule_shortcut_monitor)

    def _check_shortcuts_tick(self, *, initial: bool) -> None:
        """Stat-only change detector: exits in <1 ms with zero COM/threads if nothing changed."""
        if self._closing or self._sc_monitor_busy:
            return
        if not initial and not self.settings.auto_update_shortcuts:
            return

        self._last_sc_check_mono = time.monotonic()
        try:
            fp = get_shortcut_fingerprint()
        except Exception:
            return

        # Fast path: metadata fingerprint identical to last verified check -> do literally nothing!
        if not initial and fp == self._last_sc_fingerprint:
            return

        self._sc_monitor_busy = True
        cur_dir = str(get_current_project_root())
        auto_upd = bool(self.settings.auto_update_shortcuts)
        dismissed = bool(self.settings.shortcut_prompt_dismissed)

        def _worker() -> None:
            repaired: list[str] = []
            has_system = False
            new_fp = fp
            try:
                has_system = fp[1][0] or fp[2][0]
                has_any_incl_local = has_system or fp[3][0]
                if has_any_incl_local and auto_upd:
                    repaired = sync_existing_shortcuts_if_moved()
                    new_fp = get_shortcut_fingerprint() if repaired else fp
            except Exception:
                pass
            if not self._closing:
                self.event_queue.put(
                    EngineEvent(
                        type="shortcut_check_done",
                        payload={
                            "has_any": has_system,
                            "repaired": repaired,
                            "cur_dir": cur_dir,
                            "dismissed": dismissed,
                            "new_fp": new_fp,
                            "initial": initial,
                        },
                    )
                )

        threading.Thread(target=_worker, daemon=True, name="ShortcutMonitor").start()

    def _on_fast_shortcut_check_done(
        self,
        *,
        has_any: bool,
        repaired: list[str],
        cur_dir: str,
        dismissed: bool,
        new_fp=None,
        initial: bool = False,
    ) -> None:
        self._sc_monitor_busy = False
        self._last_sc_fingerprint = new_fp
        if self._closing or not self.root.winfo_exists():
            return
        if self.settings.last_app_dir != cur_dir:
            self.settings.last_app_dir = cur_dir
            try:
                save_settings(self.settings)
            except Exception:
                pass
        if repaired:
            joined = " & ".join(repaired)
            self._append_log("INFO", f"Updated {joined} shortcut(s) to moved folder: {cur_dir}")
            self.toast.show(f"✓ Updated {joined} shortcut(s) to new folder")
        elif (
            initial
            and not has_any
            and not dismissed
            and not self._sc_prompt_shown
            and not self.engine.is_running
        ):
            self._sc_prompt_shown = True
            ShortcutPromptDialog(self.root, self.palette, self._on_shortcut_prompt_choice)

    def _on_shortcut_prompt_choice(
        self, add_desktop: bool, add_menu: bool, add_local: bool, dismiss: bool
    ) -> None:
        if dismiss and not self.settings.shortcut_prompt_dismissed:
            self.settings.shortcut_prompt_dismissed = True
            try:
                save_settings(self.settings)
            except Exception:
                pass
        if not (add_desktop or add_menu or add_local):
            return

        def _create() -> None:
            created: list[str] = []
            errors: list[str] = []
            if add_desktop:
                try:
                    create_desktop_shortcut()
                    created.append("Desktop")
                except Exception as exc:
                    errors.append(f"Desktop: {exc}")
            if add_menu:
                try:
                    create_start_menu_shortcut()
                    created.append("Start Menu" if sys.platform == "win32" else "App List")
                except Exception as exc:
                    errors.append(f"Menu: {exc}")
            if add_local:
                try:
                    create_local_shortcut()
                    created.append("Folder")
                except Exception as exc:
                    errors.append(f"Folder: {exc}")
            if not self._closing:
                self.event_queue.put(
                    EngineEvent(
                        type="shortcuts_created",
                        payload={"created": created, "errors": errors},
                    )
                )

        threading.Thread(target=_create, daemon=True).start()

    def _on_shortcuts_created(self, created: list[str], errors: list[str]) -> None:
        if not self.root.winfo_exists():
            return
        try:
            self._last_sc_fingerprint = get_shortcut_fingerprint()
        except Exception:
            pass
        if created:
            joined = ", ".join(created)
            self._append_log("OK", f"Created app shortcut(s) with icon: {joined}")
            self.toast.show(f"✓ Shortcut(s) added: {joined}")
        if errors:
            messagebox.showwarning("Shortcut Warning", "\n".join(errors), parent=self.root)

    def _quick_add_desktop_sc(self) -> None:
        try:
            path = create_desktop_shortcut()
            self._last_sc_fingerprint = get_shortcut_fingerprint()
            self._append_log("OK", f"Created Desktop shortcut: {path}")
            self.toast.show("✓ Desktop shortcut added")
        except Exception as exc:
            messagebox.showerror("Shortcut Error", str(exc), parent=self.root)

    def _quick_add_start_sc(self) -> None:
        try:
            path = create_start_menu_shortcut()
            self._last_sc_fingerprint = get_shortcut_fingerprint()
            self._append_log("OK", f"Created Start Menu / App List entry: {path}")
            where = "Start Menu" if sys.platform == "win32" else "App List"
            self.toast.show(f"✓ Added to {where}")
        except Exception as exc:
            messagebox.showerror("Shortcut Error", str(exc), parent=self.root)

    def _on_load_session(self) -> None:
        if self.engine.is_running:
            self.toast.show("Pause the active download first")
            return
        dest = self.dest_var.get().strip()
        chosen = filedialog.askdirectory(
            title="Choose a Folder With a Previous Download",
            initialdir=dest if os.path.isdir(dest) else os.path.expanduser("~"),
        )
        if not chosen:
            return
        self.dest_var.set(os.path.normpath(chosen))
        if not has_state_db(chosen):
            messagebox.showinfo(
                "No Previous Download Found",
                "That folder doesn't have saved progress from this app yet.\n"
                "Paste a Google Drive link above and click Download Files to start.",
                parent=self.root,
            )
            return
        self._check_existing_session(load_items=True)
        self.toast.show("✓ Loaded previous session")

    def _on_paste_urls(self) -> None:
        try:
            clip = self.root.clipboard_get()
        except tk.TclError:
            return
        if not clip or not clip.strip():
            self.toast.show("Clipboard is empty")
            return
        self._clear_placeholder()
        cur = self.url_text.get("1.0", "end").strip()
        if cur:
            self.url_text.insert("end", "\n" + clip.strip())
        else:
            self.url_text.insert("1.0", clip.strip())
        parsed, _ = parse_urls_from_text(clip)
        self._smart_dismissed_key = None
        self._cancel_net_retry()
        self._update_url_badge()
        self._refresh_smart_detection()
        self._update_buttons()
        self._schedule_access_check(delay_ms=150)
        if parsed:
            self.toast.show(f"✓ Pasted {len(parsed)} Google Drive link(s)")

    def _on_import_txt(self) -> None:
        path = filedialog.askopenfilename(
            title="Import Links From a Text File",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                content = fh.read()
        except OSError as exc:
            messagebox.showerror("Could Not Open File", str(exc), parent=self.root)
            return
        parsed, invalid = parse_urls_from_text(content)
        if not parsed:
            messagebox.showwarning(
                "No Google Drive Links Found",
                "That text file didn't contain any recognizable Google Drive or Docs links.",
                parent=self.root,
            )
            return
        self._clear_placeholder()
        existing = self.url_text.get("1.0", "end").strip()
        new_lines = "\n".join(p.canonical_url for p in parsed)
        if existing:
            self.url_text.insert("end", "\n" + new_lines)
        else:
            self.url_text.insert("1.0", new_lines)
        self._smart_dismissed_key = None
        self._cancel_net_retry()
        self._update_url_badge()
        self._refresh_smart_detection()
        self._update_buttons()
        self._schedule_access_check(delay_ms=150)
        extra = f" ({len(invalid)} skipped)" if invalid else ""
        self.toast.show(f"✓ Added {len(parsed)} link(s){extra}")
        self._append_log("INFO", f"Imported {len(parsed)} link(s) from {os.path.basename(path)}{extra}.")

    def _on_clear_urls(self) -> None:
        self._cancel_access_check()
        self._cancel_net_retry()
        self._smart_dismissed_key = None
        self._access_check_gen += 1
        self._access_results.clear()
        self._hide_access_warning()
        self._has_placeholder = False
        self.url_text.delete("1.0", "end")
        if self.root.focus_get() != self.url_text:
            self._set_placeholder()
        self._update_url_badge()
        self._refresh_smart_detection()
        self._update_buttons()

    def _on_browse_dest(self) -> None:
        current = self.dest_var.get().strip()
        initial = current if os.path.isdir(current) else os.path.expanduser("~")
        chosen = filedialog.askdirectory(title="Choose Where to Save Your Files", initialdir=initial)
        if chosen:
            self.dest_var.set(os.path.normpath(chosen))
            self._persist_settings()
            self._check_existing_session(load_items=not self.engine.is_running)

    def _on_open_dest(self) -> None:
        dest = self.dest_var.get().strip()
        if not dest:
            return
        os.makedirs(dest, exist_ok=True)
        self._open_in_os(dest)

    @staticmethod
    def _open_in_os(path: str, select: bool = False) -> None:
        clean = strip_fs_prefix(path)
        if sys.platform == "win32":
            if select and os.path.exists(clean):
                subprocess.Popen(
                    ["explorer", "/select,", os.path.normpath(clean)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                os.startfile(clean)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", clean] if select else ["open", clean])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(clean) if select else clean])

    def _on_open_settings(self, initial_tab: int = 0) -> None:
        prev_mode = self.settings.theme_mode
        dlg = SettingsDialog(
            self.root,
            self.settings,
            self.palette,
            on_theme_preview=self._on_preview_theme_mode,
            initial_tab=initial_tab,
            available_update=self._update_info_available,
            update_unread=self._update_unread,
            on_update_seen=self._clear_update_unread,
        )
        dlg._on_check_updates = self._apply_staged_update
        self.root.wait_window(dlg)
        try:
            self._last_sc_fingerprint = get_shortcut_fingerprint()
        except Exception:
            pass
        if dlg.result is not None:
            dlg.result.last_dest_dir = self.dest_var.get().strip()
            dlg.result.window_geometry = self.settings.window_geometry
            self.settings = dlg.result
            self._apply_theme(resolve_palette(self.settings.theme_mode))
            self._refresh_tree()
            self._persist_settings()
            self._schedule_periodic_update_check()
            self.toast.show("✓ Settings saved")
        elif self.settings.theme_mode != prev_mode:
            self.settings.theme_mode = prev_mode
            self._apply_theme(resolve_palette(prev_mode))
            self._refresh_tree()

    # --- Updates ---

    def _effective_repo(self) -> str:
        return normalize_repo_slug(self.settings.github_repo) or self._bundled_repo

    # --- Updates (in-app launch popup + unread dot on Settings -> Updates) ---

    def _paint_settings_unread_dot(self) -> None:
        p = self.palette
        c = self._settings_unread_dot
        c.configure(bg=p.bg_card)
        c.delete("all")
        if self._update_unread:
            # High-contrast crisp dot with 1px card-colored ring so it pops in both Light & Dark themes.
            c.create_oval(1, 1, 9, 9, fill=p.accent_bg, outline=p.bg_card, width=1)
            c.place(relx=1.0, rely=0.0, x=-1, y=0, anchor="ne")
            tk.Misc.lift(c)
        else:
            c.place_forget()

    def _set_update_unread(self, info: UpdateInfo) -> None:
        self._update_info_available = info
        self._update_unread = True
        self._paint_settings_unread_dot()
        self._append_log("INFO", f"Update available: v{info.latest_version} (current v{info.current_version}).")

    def _clear_update_unread(self) -> None:
        if not self._update_unread:
            return
        self._update_unread = False
        self._paint_settings_unread_dot()

    def _has_open_modal_child(self) -> bool:
        try:
            return any(isinstance(w, tk.Toplevel) and w.winfo_exists() for w in self.root.winfo_children())
        except tk.TclError:
            return False

    def _cancel_periodic_update_check(self) -> None:
        if self._upd_interval_after_id:
            try:
                self.root.after_cancel(self._upd_interval_after_id)
            except tk.TclError:
                pass
            self._upd_interval_after_id = None

    def _schedule_periodic_update_check(self) -> None:
        self._cancel_periodic_update_check()
        if self._closing or not self.settings.auto_check_updates:
            return
        interval_ms = max(5, int(self.settings.update_check_interval_min)) * 60_000
        self._upd_interval_after_id = self.root.after(interval_ms, self._on_periodic_update_tick)

    def _on_periodic_update_tick(self) -> None:
        self._upd_interval_after_id = None
        if self._closing or not self.settings.auto_check_updates:
            return
        if not self._upd_check_busy:
            self._maybe_auto_check_updates(from_interval=True)
        self._schedule_periodic_update_check()

    def _maybe_auto_check_updates(self, *, from_interval: bool = False) -> None:
        """Check at launch (shows popup once) and silently on intervals (lights up unread dot)."""
        if not self.settings.auto_check_updates or self._upd_check_busy:
            return
        repo = self._effective_repo()
        if not repo:
            return
        self._upd_check_busy = True

        def _bg() -> None:
            info = None
            try:
                if getattr(sys, "frozen", False):
                    info = check_for_updates(
                        repo,
                        current_version=self._app_version,
                        timeout_s=8,
                        use_cache=not from_interval,
                    )
                else:
                    info = check_for_repo_updates(
                        repo,
                        timeout_s=8,
                        use_cache=not from_interval,
                    )
            except Exception:
                info = None
            if not self._closing:
                self.event_queue.put(
                    EngineEvent(
                        type="launch_update_found",
                        payload={"info": info, "from_interval": from_interval},
                    )
                )

        threading.Thread(target=_bg, daemon=True, name="AutoUpdateCheck").start()

    def _on_launch_update_found(self, info: Optional[UpdateInfo], *, from_interval: bool = False) -> None:
        self._upd_check_busy = False
        if self._closing or not self.root.winfo_exists() or info is None:
            return
        if info.has_update:
            self._set_update_unread(info)
            if not from_interval and not self._launch_update_popup_shown:
                self._launch_update_popup_pending = True
                self._maybe_show_launch_update_popup()
        elif from_interval:
            self._clear_update_unread()

    def _maybe_show_launch_update_popup(self) -> None:
        if (
            self._closing
            or not self._launch_update_popup_pending
            or self._launch_update_popup_shown
            or self._update_info_available is None
        ):
            return
        if not self.root.winfo_exists():
            return
        # Avoid stacking two popups (e.g. ShortcutPromptDialog on first launch).
        if self._has_open_modal_child():
            self.root.after(500, self._maybe_show_launch_update_popup)
            return
        self._launch_update_popup_pending = False
        self._launch_update_popup_shown = True
        UpdateDialog(self.root, self._update_info_available, self.palette, self._apply_staged_update)

    def _on_check_updates_click(self) -> None:
        repo = self._effective_repo()
        if not repo:
            self._on_open_settings(initial_tab=2)
            self.toast.show("Set your GitHub repo here to enable updates")
            return
        self.toast.show(f"Checking {repo}…", duration_ms=4000)

        def _bg() -> None:
            try:
                if getattr(sys, "frozen", False):
                    info = check_for_updates(repo, current_version=self._app_version, use_cache=False)
                else:
                    info = check_for_repo_updates(repo, use_cache=False)
                if not self._closing:
                    self.event_queue.put(
                        EngineEvent(type="manual_update_result", payload={"info": info, "error": None})
                    )
            except UpdateError as exc:
                if not self._closing:
                    self.event_queue.put(
                        EngineEvent(type="manual_update_result", payload={"info": None, "error": str(exc)})
                    )

        threading.Thread(target=_bg, daemon=True).start()

    def _on_manual_update_result(self, info: UpdateInfo) -> None:
        if info.has_update:
            self._set_update_unread(info)
            UpdateDialog(self.root, info, self.palette, self._apply_staged_update)
        else:
            self._clear_update_unread()
            if info.update_mode == "repo_sync":
                self.toast.show(f"✓ Up to date with {info.repo} ({info.latest_version})")
            else:
                self.toast.show(f"✓ Up to date (v{info.current_version})")

    def _apply_staged_update(self, staged_dir, new_version: str, commit_sha: str = "") -> None:
        self._clear_update_unread()
        if self.engine.is_running:
            ok = messagebox.askyesno(
                "Pause Download to Update?",
                "A download is currently active.\n\n"
                "Pause safely, save progress, and restart with the new version now?",
                parent=self.root,
            )
            if not ok:
                return
            self.engine.request_stop()
            self.engine.wait(timeout=4.0)
        self._persist_settings()
        try:
            launch_detached_updater(staged_dir, new_version=new_version, commit_sha=commit_sha)
        except Exception as exc:
            messagebox.showerror("Update Error", f"Could not launch updater:\n{exc}", parent=self.root)
            return
        self.root.destroy()

    # --- Download controls ---

    def _on_primary_click(self) -> None:
        if self.engine.is_running:
            self._on_pause()
            return
        self._cancel_net_retry()
        raw_text = self._get_url_text()
        dest = self.dest_var.get().strip()
        if self._smart_primary_mode == "resume" and has_state_db(dest):
            self._start_run("resume")
            return
        if self._smart_primary_mode == "retry_failed" and has_state_db(dest):
            self._start_run("retry_failed")
            return
        if not raw_text and has_state_db(dest):
            store = StateStore(dest)
            try:
                summary = store.get_summary()
            finally:
                store.close()
            if summary.get("pending", 0) + summary.get("paused", 0) + summary.get("downloading", 0) > 0:
                self._start_run("resume")
                return
            if summary.get("failed", 0) + summary.get("quota_exceeded", 0) > 0:
                self._start_run("retry_failed")
                return
            self.toast.show("✓ Everything in this folder is already saved")
            return
        self._start_run("scan_and_download")

    def _start_run(self, mode: str) -> None:
        if self.engine.is_running:
            return
        dest = self.dest_var.get().strip()
        if not dest:
            self.toast.show("⚠ Choose a destination folder first")
            return

        urls = []
        if mode in ("scan_only", "scan_and_download"):
            raw_text = self._get_url_text()
            if not raw_text:
                if mode == "scan_and_download" and has_state_db(dest):
                    mode = "resume"
                else:
                    self.toast.show("⚠ Paste a Google Drive link in Step 1 first")
                    self.url_text.focus_set()
                    return
            else:
                urls, invalid = parse_urls_from_text(raw_text)
                if invalid:
                    preview = ", ".join(invalid[:4])
                    more = f" (+{len(invalid) - 4} more)" if len(invalid) > 4 else ""
                    if not urls:
                        messagebox.showerror(
                            "Link Not Recognized",
                            "That doesn't look like a Google Drive or Google Docs link.\n\n"
                            f"Checked: {preview}{more}",
                            parent=self.root,
                        )
                        return
                    proceed = messagebox.askyesno(
                        "Skip Unrecognized Text?",
                        f"Found {len(urls)} valid Google Drive link(s).\n"
                        f"Skipped: {preview}{more}\n\nContinue with the {len(urls)} valid link(s)?",
                        parent=self.root,
                    )
                    if not proceed:
                        return
        elif mode in ("resume", "retry_failed", "verify_and_repair"):
            if not has_state_db(dest):
                self.toast.show("Nothing saved in this folder to check yet")
                return

        self._cancel_net_retry()
        self._hide_smart_banner()
        self._persist_settings()
        if urls:
            self._record_recent_tasks(dest, [u.item_id for u in urls])
        started = self.engine.start(mode=mode, dest_dir=dest, settings=self.settings, urls=urls)
        if started:
            self._phase = "starting"
            self.phase_var.set("Preparing…")
            self.overall_pb.configure(mode="indeterminate")
            self.overall_pb.start(16)
            self.file_pb.configure(value=0.0)
            self.speed_eta_var.set("")
            self._update_buttons()

    def _on_pause(self) -> None:
        if self.engine.is_running:
            self.engine.request_pause()
            self.phase_var.set("Pausing & saving progress…")
            self.btn_primary.configure(state="disabled", text="Pausing…")
            self.btn_cancel.configure(state="disabled")

    def _on_cancel_session(self) -> None:
        if not self.engine.is_running:
            return
        choice = messagebox.askyesno(
            "Cancel & Clear Queue?",
            "Cancel stops this download, removes unfinished temp files (.gdrive_part), "
            "and clears the queue.\n\n"
            "Already saved files will NOT be deleted.\n\n"
            "Choose 'Yes' to cancel & clear, or 'No' to keep going "
            "(use Pause if you want to resume later).",
            parent=self.root,
        )
        if not choice:
            return
        self.engine.request_cancel()
        self.phase_var.set("Cancelling & cleaning temp files…")
        self.btn_primary.configure(state="disabled")
        self.btn_cancel.configure(state="disabled")

    def _on_clear_session(self) -> None:
        if self.engine.is_running:
            return
        dest = self.dest_var.get().strip()
        if not has_state_db(dest):
            return
        ok = messagebox.askyesno(
            "Clear Queue?",
            "Clear the saved queue list and remove unfinished temp files (.gdrive_part)?\n\n"
            "Your already downloaded files will NOT be deleted.",
            parent=self.root,
        )
        if not ok:
            return
        stats = clear_session(dest, remove_part_files=True)
        self._apply_snapshot([], {})
        self.phase_var.set("Ready — paste a link to begin")
        self.current_file_var.set("")
        self.speed_eta_var.set("")
        self.file_pb.configure(value=0.0)
        self._check_existing_session(load_items=False)
        self.toast.show(f"✓ Cleared queue ({stats['removed_parts']} temp file(s) removed)")

    def _on_export_report(self) -> None:
        dest = self.dest_var.get().strip()
        if not has_state_db(dest):
            self.toast.show("Scan or download a folder first")
            return
        path = filedialog.asksaveasfilename(
            title="Export Summary Report",
            defaultextension=".csv",
            initialfile="gdrive_download_report.csv",
            filetypes=[("Excel-friendly CSV", "*.csv"), ("JSON file", "*.json")],
        )
        if not path:
            return
        try:
            count = export_report(dest, path)
            self._append_log("OK", f"Saved report ({count} items) to {path}")
            self.toast.show(f"✓ Exported report ({count} items)")
        except OSError as exc:
            messagebox.showerror("Could Not Save Report", str(exc), parent=self.root)

    def _on_copy_log(self) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(self.log_text.get("1.0", "end-1c"))
        self.toast.show("✓ Copied activity log")

    def _on_clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _on_save_log(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Save Activity Log",
            defaultextension=".txt",
            initialfile="gdrive_downloader_log.txt",
            filetypes=[("Text file", "*.txt"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(self.log_text.get("1.0", "end-1c"))
            self.toast.show("✓ Saved activity log")
        except OSError as exc:
            messagebox.showerror("Save Failed", str(exc), parent=self.root)

    def _update_buttons(self) -> None:
        running = self.engine.is_running
        dest = self.dest_var.get().strip()
        has_db = has_state_db(dest)
        has_urls = bool(self._get_url_text())
        left = (
            self._summary.get("pending", 0)
            + self._summary.get("paused", 0)
            + self._summary.get("downloading", 0)
        )
        attn = (
            self._summary.get("failed", 0)
            + self._summary.get("quota_exceeded", 0)
        )

        if running:
            self.btn_primary.configure(text="Pause", state="normal")
            if self.btn_preview.winfo_ismapped():
                self.btn_preview.pack_forget()
            if not self.btn_cancel.winfo_ismapped():
                self.btn_cancel.pack(side="left", after=self.btn_primary)
            self.btn_cancel.configure(state="normal")
        else:
            if self.btn_cancel.winfo_ismapped():
                self.btn_cancel.pack_forget()
            if not self.btn_preview.winfo_ismapped():
                self.btn_preview.pack(side="left", after=self.btn_primary)
            self.btn_preview.configure(state="normal")
            if self._smart_primary_mode == "resume" and has_db and left > 0:
                self.btn_primary.configure(text=f"Resume ({left} left)", state="normal")
            elif self._smart_primary_mode == "retry_failed" and has_db and attn > 0:
                self.btn_primary.configure(text=f"Retry ({attn} failed)", state="normal")
            elif has_urls and has_db and left > 0:
                self.btn_primary.configure(text="Resume & Add New", state="normal")
            elif not has_urls and has_db and left > 0:
                self.btn_primary.configure(text=f"Resume ({left} left)", state="normal")
            elif not has_urls and has_db and attn > 0:
                self.btn_primary.configure(text=f"Retry ({attn} failed)", state="normal")
            else:
                self.btn_primary.configure(text="Download Files", state="normal")

        # Show inline Retry button right beside filter pills when issues exist.
        if not running and attn > 0:
            if not self.btn_retry_inline.winfo_ismapped():
                self.btn_retry_inline.pack(side="left", padx=(8, 0))
            self.btn_retry_inline.configure(text=f"Retry ({attn})")
        elif self.btn_retry_inline.winfo_ismapped():
            self.btn_retry_inline.pack_forget()

        self.btn_settings.configure(state="disabled" if running else "normal")
        self.more_btn.configure(state="disabled" if running else "normal")
        for label, enabled in (
            (self._lbl_verify, has_db and not running),
            (self._lbl_retry, has_db and not running),
            (self._lbl_clear_session, has_db and not running),
            (self._lbl_report, has_db),
        ):
            try:
                self.more_menu.entryconfigure(label, state="normal" if enabled else "disabled")
            except tk.TclError:
                pass
        self._update_inspector()

    def _stop_indeterminate_pb(self) -> None:
        if str(self.overall_pb.cget("mode")) == "indeterminate":
            self.overall_pb.stop()
            self.overall_pb.configure(mode="determinate")

    # --- Event loop & rendering ---

    def _poll_events(self) -> None:
        try:
            drained = 0
            while drained < 200:
                ev = self.event_queue.get_nowait()
                drained += 1
                self._handle_event(ev)
        except queue.Empty:
            pass

        if self._pending_progress is not None:
            self._render_progress(self._pending_progress)
            self._pending_progress = None

        self.root.after(80, self._poll_events)

    def _handle_event(self, ev: EngineEvent) -> None:
        etype = ev.type
        p = ev.payload
        if etype == "log":
            self._append_log(str(p.get("level", "INFO")), str(p.get("message", "")), p.get("ts"))
        elif etype == "state":
            phase = str(p.get("phase", ""))
            self._phase = phase
            labels = {
                "starting": "Preparing…",
                "scanning": "Scanning Google Drive folders…",
                "reconciling": "Checking existing local files…",
                "verifying": "Verifying file integrity (SHA-256 / MD5)…",
                "downloading": "Downloading files…",
            }
            self.phase_var.set(labels.get(phase, phase.title()))
            if phase in ("scanning", "reconciling", "starting", "verifying"):
                if str(self.overall_pb.cget("mode")) != "indeterminate":
                    self.overall_pb.configure(mode="indeterminate")
                    self.overall_pb.start(16)
            else:
                self._stop_indeterminate_pb()
            self._update_buttons()
        elif etype == "verify_progress":
            self._stop_indeterminate_pb()
            checked = int(p.get("checked", 0) or 0)
            total_v = max(1, int(p.get("total", 1) or 1))
            name = os.path.basename(str(p.get("name", "")))
            bad = int(p.get("corrupt", 0) or 0) + int(p.get("missing", 0) or 0)
            self.phase_var.set(f"Verifying {checked} of {total_v}…")
            self.current_file_var.set(name)
            self.overall_pb.configure(value=min(100.0, (checked / total_v) * 100.0))
            self.speed_eta_var.set(f"{p.get('healthy', 0)} OK  •  {bad} issue(s)")
        elif etype == "scan_progress":
            sf = p.get("scanned_folders", 0)
            df = p.get("discovered_files", 0)
            folder = p.get("folder_name", "")
            self.phase_var.set(f"Found {df} file(s) across {sf} folder(s)…")
            self.current_file_var.set(f"Scanning: {folder}")
        elif etype == "item_started":
            self._stop_indeterminate_pb()
            idx = p.get("index", 1)
            total_q = p.get("total_queue", 1)
            name = os.path.basename(str(p.get("name", "")))
            self.phase_var.set(f"Downloading {idx} of {total_q}…")
            self.current_file_var.set(name)
            self.file_pb.configure(value=0.0)
            self.speed_eta_var.set("Starting…")
        elif etype == "file_progress":
            self._pending_progress = p
        elif etype == "snapshot":
            self._apply_snapshot(p.get("items", []), p.get("summary", {}))
        elif etype == "access_check_done":
            self._on_access_check_done(
                gen=int(p.get("gen", 0)),
                urls_snap=p.get("urls_snap", []),
                results=p.get("results", []),
                force=bool(p.get("force", False)),
            )
        elif etype == "shortcut_check_done":
            self._on_fast_shortcut_check_done(
                has_any=bool(p.get("has_any", False)),
                repaired=p.get("repaired", []),
                cur_dir=str(p.get("cur_dir", "")),
                dismissed=bool(p.get("dismissed", False)),
                new_fp=p.get("new_fp"),
                initial=bool(p.get("initial", False)),
            )
        elif etype == "shortcuts_created":
            self._on_shortcuts_created(p.get("created", []), p.get("errors", []))
        elif etype == "launch_update_found":
            self._on_launch_update_found(
                p.get("info"),
                from_interval=bool(p.get("from_interval", False)),
            )
        elif etype == "manual_update_result":
            err_msg = p.get("error")
            info = p.get("info")
            if err_msg:
                messagebox.showinfo("Update Check", str(err_msg), parent=self.root)
            elif info is not None:
                self._on_manual_update_result(info)
        elif etype == "net_check_result":
            self._on_net_check_result(bool(p.get("online", False)), int(p.get("gen", 0)))
        elif etype == "finished":
            self._stop_indeterminate_pb()
            outcome = str(p.get("outcome", "completed"))
            message = str(p.get("message", ""))
            self._phase = "idle"
            s = self._summary
            done = s.get("done", 0)
            issues = sum(s.get(k, 0) for k in ATTENTION_STATUSES)
            if outcome == "completed":
                self.phase_var.set(
                    f"Finished — {done} saved, {issues} need attention"
                    if issues > 0
                    else f"✓ All done! {done} file(s) saved."
                )
            elif outcome == "scan_complete":
                self.phase_var.set(f"Preview ready — {s.get('total', 0)} file(s) found")
            elif outcome == "verify_complete":
                vs = p.get("verify_summary") or {}
                bad = int(vs.get("corrupt", 0) or 0) + int(vs.get("missing", 0) or 0)
                self.phase_var.set(
                    f"Integrity check found {bad} issue(s)"
                    if bad > 0
                    else f"✓ Integrity verified — {vs.get('healthy', 0)} file(s) intact"
                )
            elif outcome == "storage_error":
                self.phase_var.set("Storage health check failed")
            elif outcome == "paused":
                self.phase_var.set("Paused — click Resume to continue")
            elif outcome == "stopped":
                self.phase_var.set("Paused — progress saved")
            elif outcome == "cancelled":
                self.phase_var.set("Cancelled — queue cleared (saved files kept)")
                self.file_pb.configure(value=0.0)
                self.overall_pb.configure(value=0.0)
            elif outcome == "locked":
                self.phase_var.set("Folder is active in another window")
            elif outcome == "captcha":
                self.phase_var.set("Paused — Google asked for verification")
            elif outcome == "disk_full":
                self.phase_var.set("Paused — low disk space")
            elif outcome == "paused_errors":
                self.phase_var.set("Paused — check your internet connection")
            elif outcome == "error":
                self.phase_var.set("Something went wrong")
            else:
                self.phase_var.set("Ready — paste a link to begin")

            self.speed_eta_var.set("")
            if outcome == "completed" and issues == 0:
                self.current_file_var.set("Click Open Folder above to view your files.")
            elif message:
                self.current_file_var.set(message)
            self._check_existing_session(load_items=False)
            self._update_buttons()
            if outcome == "paused_errors" and self.settings.auto_resume_on_reconnect and not self._closing:
                self._schedule_net_retry(delay_ms=12000)
            access_issues = p.get("access_issues") or []
            if not self._closing:
                if outcome in ("captcha", "disk_full", "paused_errors", "locked", "storage_error"):
                    if outcome == "paused_errors" and self.settings.auto_resume_on_reconnect:
                        # Non-blocking retry mode — don't stall auto-resume behind a modal popup!
                        self.toast.show("Internet dropped — will auto-resume when back online", duration_ms=6000)
                    else:
                        warn_body = message
                        if access_issues and outcome != "locked":
                            extra = self._format_access_issues_message(access_issues)
                            if extra:
                                warn_body = f"{message}\n\n{extra}"
                        messagebox.showwarning(self.phase_var.get(), warn_body, parent=self.root)
                elif access_issues and outcome != "cancelled":
                    warn_body = self._format_access_issues_message(access_issues)
                    if warn_body:
                        title = (
                            "Link Is Not Public"
                            if len(access_issues) == 1 and access_issues[0].get("reason") != "not_found"
                            else (
                                "Link Not Found"
                                if len(access_issues) == 1
                                else "Some Links Are Not Open"
                            )
                        )
                        messagebox.showwarning(title, warn_body, parent=self.root)

    def _render_progress(self, p: dict[str, object]) -> None:
        uid = str(p.get("item_uid", ""))
        name = os.path.basename(str(p.get("name", "")))
        dl = int(p.get("downloaded", 0) or 0)
        total = p.get("total")
        total_int = int(total) if total is not None else None
        speed = float(p.get("speed", 0.0) or 0.0)
        eta = p.get("eta")
        eta_f = float(eta) if eta is not None else None

        self.current_file_var.set(name)
        if total_int and total_int > 0:
            pct = min(100.0, (dl / total_int) * 100.0)
            self.file_pb.configure(value=pct)
            size_txt = f"{format_bytes(dl)} of {format_bytes(total_int)} ({pct:.0f}%)"
        else:
            self.file_pb.configure(value=0.0)
            size_txt = format_bytes(dl)

        parts = [size_txt]
        if speed > 0:
            parts.append(f"{format_bytes(speed)}/s")
        if eta_f is not None and total_int:
            parts.append(f"{format_duration(eta_f)} left")
        self.speed_eta_var.set("  •  ".join(parts))

        if uid and self.tree.exists(uid):
            it = self._items_by_uid.get(uid)
            if it:
                prev_b = it.bytes_downloaded
                it.bytes_downloaded = dl
                if total_int is not None:
                    it.expected_size = total_int
                total_known = self._summary.get("bytes_total_known", 0)
                if total_known > 0:
                    delta = dl - prev_b
                    if delta > 0:
                        self._summary["bytes_done"] = self._summary.get("bytes_done", 0) + delta
                    self.overall_pb.configure(
                        value=min(100.0, (self._summary.get("bytes_done", 0) / total_known) * 100.0)
                    )
                vals = list(self.tree.item(uid, "values"))
                if len(vals) >= 3:
                    vals[1] = format_bytes(total_int) if total_int is not None else format_bytes(dl)
                    vals[2] = STATUS_LABELS["downloading"]
                    self.tree.item(uid, values=vals, tags=("downloading",))

    def _on_select_filter_pill(self, key: str) -> None:
        self._status_filter = key
        for k, pill in self._filter_pills.items():
            pill.set_active(k == key)
        self._refresh_tree()

    def _update_filter_pills(self) -> None:
        total = len(self._items_list)
        waiting = sum(1 for i in self._items_list if i.status.value in WAITING_STATUSES)
        done = sum(1 for i in self._items_list if i.status.value == "done")
        attn = sum(1 for i in self._items_list if i.status.value in ATTENTION_STATUSES)
        labels = {
            "all": f"All ({total})" if total else "All",
            "waiting": f"Waiting ({waiting})" if waiting else "Waiting",
            "done": f"Saved ({done})" if done else "Saved",
            "attention": f"Attention ({attn})" if attn else "Attention",
        }
        for key, text in labels.items():
            self._filter_pills[key].set_text(text)
        self.notebook.tab(0, text=f"  Files ({total})  " if total else "  Files  ")

    def _apply_snapshot(self, items: list[DownloadItem], summary: dict[str, int]) -> None:
        self._items_list = items
        self._items_by_uid = {it.item_uid: it for it in items}
        self._summary = summary

        total = summary.get("total", 0)
        done = summary.get("done", 0)
        skipped = summary.get("skipped", 0)
        unsupported = summary.get("unsupported", 0)
        waiting = sum(summary.get(k, 0) for k in WAITING_STATUSES)
        issues = sum(summary.get(k, 0) for k in ATTENTION_STATUSES)

        if total == 0:
            self.summary_var.set("")
            if str(self.overall_pb.cget("mode")) == "determinate":
                self.overall_pb.configure(value=0.0)
        else:
            parts = [f"{done} of {total} saved"]
            if waiting > 0:
                parts.append(f"{waiting} left")
            if issues > 0:
                parts.append(f"{issues} need attention")
            self.summary_var.set("  •  ".join(parts))
            if str(self.overall_pb.cget("mode")) == "determinate":
                bytes_total = summary.get("bytes_total_known", 0)
                unknown_cnt = summary.get("unknown_size_count", 0)
                if bytes_total > 0 and unknown_cnt == 0:
                    self.overall_pb.configure(
                        value=min(100.0, (summary.get("bytes_done", 0) / bytes_total) * 100.0)
                    )
                else:
                    finished = done + skipped + unsupported
                    self.overall_pb.configure(value=min(100.0, (finished / total) * 100.0))

        self._update_filter_pills()
        self._refresh_tree()
        self._update_buttons()

    def _sort_by(self, col: str) -> None:
        if self._sort_col == col:
            self._sort_reverse = not self._sort_reverse
        else:
            self._sort_col = col
            self._sort_reverse = False
        self._refresh_tree()

    def _refresh_tree(self) -> None:
        selected = self.tree.selection()
        selected_uid = selected[0] if selected else None

        search = self.search_var.get().strip().lower()
        filt = self._status_filter

        filtered: list[DownloadItem] = []
        for it in self._items_list:
            st = it.status.value
            if filt == "waiting" and st not in WAITING_STATUSES:
                continue
            if filt == "done" and st != "done":
                continue
            if filt == "attention" and st not in ATTENTION_STATUSES:
                continue
            if search:
                haystack = f"{it.name} {it.local_rel_path} {it.last_error}".lower()
                if search not in haystack:
                    continue
            filtered.append(it)

        def _sort_key(it: DownloadItem):
            if self._sort_col == "name":
                return it.local_rel_path.lower()
            if self._sort_col == "size":
                return it.expected_size if it.expected_size is not None else -1
            if self._sort_col == "status":
                return it.status.value
            return _friendly_note(it).lower()

        filtered.sort(key=_sort_key, reverse=self._sort_reverse)

        self.tree.delete(*self.tree.get_children())
        for idx, it in enumerate(filtered):
            st = it.status.value
            display_name = it.local_rel_path.replace("\\", "/")
            size_val = it.expected_size if it.expected_size is not None else (
                it.bytes_downloaded if it.bytes_downloaded > 0 else None
            )
            vals = (
                display_name,
                format_bytes(size_val),
                STATUS_LABELS.get(st, st),
                _friendly_note(it),
            )
            tag = "done_alt" if (st == "done" and idx % 2 == 1) else st
            self.tree.insert("", "end", iid=it.item_uid, values=vals, tags=(tag,))

        if selected_uid and self.tree.exists(selected_uid):
            self.tree.selection_set(selected_uid)

        if not self._items_list:
            self.empty_label.configure(text="No files yet — paste a shared link above and click Download.")
            self._place_empty_label()
        elif not filtered:
            self.empty_label.configure(text="No files match the current filter.")
            self._place_empty_label()
        else:
            self.empty_label.place_forget()

        self._update_inspector()

    def _place_empty_label(self) -> None:
        th = self.tree.winfo_height()
        if th > 1 and th < 64:
            self.empty_label.place_forget()
            return
        if th >= 64:
            y_pos = max(46, int((th + 30) / 2))
            self.empty_label.place(relx=0.5, y=y_pos, anchor="center")
        else:
            self.empty_label.place(relx=0.5, rely=0.66, anchor="center")

    def _update_inspector(self) -> None:
        it = self._selected_item()
        running = self.engine.is_running
        if it is None:
            self.inspector_var.set("Select any file to view full details or actions.")
            for b in self._ins_btns:
                b.configure(state="disabled")
            self._ins_skip_btn.configure(text="Skip")
            return

        note = _friendly_note(it)
        summary = f"{it.local_rel_path}  —  {STATUS_LABELS.get(it.status.value, it.status.value)}"
        if note:
            summary += f"  ({note})"
        self.inspector_var.set(summary)
        self._ins_btns[0].configure(state="normal" if it.status == ItemStatus.DONE else "disabled")
        self._ins_btns[1].configure(state="normal")
        self._ins_btns[2].configure(state="normal")
        self._ins_btns[3].configure(state="disabled" if running else "normal")
        self._ins_btns[4].configure(state="disabled" if running else "normal")
        self._ins_skip_btn.configure(text="Include" if it.status == ItemStatus.SKIPPED else "Skip")

    # --- Item actions ---

    def _selected_item(self) -> Optional[DownloadItem]:
        sel = self.tree.selection()
        if not sel:
            return None
        return self._items_by_uid.get(sel[0])

    def _on_tree_right_click(self, event: tk.Event) -> None:
        row_id = self.tree.identify_row(event.y)
        if row_id:
            self.tree.selection_set(row_id)
            self.ctx_menu.tk_popup(event.x_root, event.y_root)

    def _ctx_open_file(self) -> None:
        it = self._selected_item()
        if not it or not it.local_rel_path:
            return
        dest = self.dest_var.get().strip()
        try:
            full = safe_resolve_dest_path(dest, it.local_rel_path)
        except ValueError:
            return
        if os.path.isfile(full):
            self._open_in_os(full)
        else:
            self.toast.show("File hasn't finished downloading yet")

    def _ctx_show_in_folder(self) -> None:
        it = self._selected_item()
        if not it or not it.local_rel_path:
            return
        dest = self.dest_var.get().strip()
        try:
            full = safe_resolve_dest_path(dest, it.local_rel_path)
        except ValueError:
            return
        if os.path.exists(full):
            self._open_in_os(full, select=True)
        else:
            parent = os.path.dirname(strip_fs_prefix(full))
            if os.path.isdir(parent):
                self._open_in_os(parent)

    def _ctx_copy_url(self) -> None:
        it = self._selected_item()
        if not it:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(it.drive_url)
        self.toast.show("✓ Copied Google Drive link")

    def _ctx_retry_item(self) -> None:
        if self.engine.is_running:
            self.toast.show("Pause first before changing an item")
            return
        it = self._selected_item()
        dest = self.dest_var.get().strip()
        if not it or not has_state_db(dest):
            return
        store = StateStore(dest)
        try:
            store.update_item(it.item_uid, status=ItemStatus.PENDING, attempts=0, last_error="")
            self._apply_snapshot(store.get_items(), store.get_summary())
        finally:
            store.close()
        self.toast.show(f"✓ Queued '{it.name}' for retry")

    def _ctx_toggle_skip(self) -> None:
        if self.engine.is_running:
            self.toast.show("Pause first before changing an item")
            return
        it = self._selected_item()
        dest = self.dest_var.get().strip()
        if not it or not has_state_db(dest):
            return
        new_status = ItemStatus.PENDING if it.status == ItemStatus.SKIPPED else ItemStatus.SKIPPED
        store = StateStore(dest)
        try:
            store.update_item(
                it.item_uid,
                status=new_status,
                last_error="Skipped by user" if new_status == ItemStatus.SKIPPED else "",
            )
            self._apply_snapshot(store.get_items(), store.get_summary())
        finally:
            store.close()
        label = "Skipped" if new_status == ItemStatus.SKIPPED else "Included"
        self.toast.show(f"✓ {label} '{it.name}'")

    def _on_close(self) -> None:
        if self.engine.is_running:
            ok = messagebox.askyesno(
                "Save & Close?",
                "Your download is still running.\n\n"
                "Stop safely and save your progress so you can continue later?",
                parent=self.root,
            )
            if not ok:
                return
            self.engine.request_stop()
            self.engine.wait(timeout=4.0)
        self._closing = True
        self._cancel_access_check()
        self._cancel_net_retry()
        self._cancel_periodic_update_check()
        if self._auto_resume_after_id:
            try:
                self.root.after_cancel(self._auto_resume_after_id)
            except tk.TclError:
                pass
            self._auto_resume_after_id = None
        self._access_check_gen += 1
        self._persist_settings()
        self.root.destroy()
