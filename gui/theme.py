"""Minimalist monochrome Black & White dynamic theme engine (Auto / Light / Dark)."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import subprocess
import sys
import tkinter as tk
from tkinter import ttk


@dataclass(frozen=True)
class ThemePalette:
    name: str  # "light" | "dark"
    is_dark: bool
    bg_app: str
    bg_card: str
    bg_subtle: str
    bg_hover: str
    bg_input: str
    bg_log: str
    fg_log: str
    border: str
    border_strong: str
    fg_primary: str
    fg_muted: str
    fg_placeholder: str
    accent_bg: str      # Primary solid button (black on light, white on dark)
    accent_fg: str
    accent_hover: str
    accent_disabled_bg: str
    accent_disabled_fg: str
    row_alt: str
    row_select_bg: str
    row_select_fg: str
    row_active_bg: str
    row_active_fg: str
    pb_track: str
    pb_fill: str
    pb_fill_sub: str
    menu_bg: str
    menu_fg: str
    menu_active_bg: str
    menu_active_fg: str


LIGHT_THEME = ThemePalette(
    name="light",
    is_dark=False,
    bg_app="#F5F5F5",
    bg_card="#FFFFFF",
    bg_subtle="#EEEEEE",
    bg_hover="#E2E2E2",
    bg_input="#FFFFFF",
    bg_log="#FAFAFA",
    fg_log="#111111",
    border="#DCDCDC",
    border_strong="#BDBDBD",
    fg_primary="#0B0B0B",
    fg_muted="#5C5C5C",
    fg_placeholder="#8C8C8C",
    accent_bg="#0B0B0B",
    accent_fg="#FFFFFF",
    accent_hover="#2A2A2A",
    accent_disabled_bg="#D4D4D4",
    accent_disabled_fg="#7A7A7A",
    row_alt="#FAFAFA",
    row_select_bg="#E4E4E4",
    row_select_fg="#000000",
    row_active_bg="#F0F0F0",
    row_active_fg="#000000",
    pb_track="#E5E5E5",
    pb_fill="#0B0B0B",
    pb_fill_sub="#4A4A4A",
    menu_bg="#FFFFFF",
    menu_fg="#0B0B0B",
    menu_active_bg="#0B0B0B",
    menu_active_fg="#FFFFFF",
)

DARK_THEME = ThemePalette(
    name="dark",
    is_dark=True,
    bg_app="#0A0A0A",
    bg_card="#141414",
    bg_subtle="#202020",
    bg_hover="#2E2E2E",
    bg_input="#1B1B1B",
    bg_log="#0E0E0E",
    fg_log="#EDEDED",
    border="#2A2A2A",
    border_strong="#404040",
    fg_primary="#FAFAFA",
    fg_muted="#A3A3A3",
    fg_placeholder="#666666",
    accent_bg="#FAFAFA",
    accent_fg="#0A0A0A",
    accent_hover="#DFDFDF",
    accent_disabled_bg="#2B2B2B",
    accent_disabled_fg="#6E6E6E",
    row_alt="#181818",
    row_select_bg="#2C2C2C",
    row_select_fg="#FFFFFF",
    row_active_bg="#242424",
    row_active_fg="#FFFFFF",
    pb_track="#262626",
    pb_fill="#FAFAFA",
    pb_fill_sub="#A8A8A8",
    menu_bg="#181818",
    menu_fg="#FAFAFA",
    menu_active_bg="#FAFAFA",
    menu_active_fg="#0A0A0A",
)


def detect_system_is_dark() -> bool:
    """Detect OS light/dark theme without spawning any visible window."""
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return int(val) == 0
        except OSError:
            return False
    if sys.platform == "darwin":
        try:
            res = subprocess.run(
                ["defaults", "read", "-g", "AppleInterfaceStyle"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
            )
            return "dark" in (res.stdout or "").lower()
        except Exception:
            return False
    return False


def resolve_palette(mode: str) -> ThemePalette:
    norm = (mode or "auto").lower()
    if norm == "dark":
        return DARK_THEME
    if norm == "light":
        return LIGHT_THEME
    return DARK_THEME if detect_system_is_dark() else LIGHT_THEME


def theme_button_label(mode: str) -> str:
    norm = (mode or "auto").lower()
    if norm == "dark":
        return "● Dark"
    if norm == "light":
        return "○ Light"
    return "◑ Auto"


def next_theme_mode(mode: str) -> str:
    order = ("auto", "light", "dark")
    norm = (mode or "auto").lower()
    idx = order.index(norm) if norm in order else 0
    return order[(idx + 1) % len(order)]


def apply_windows_titlebar_theme(window: tk.Misc, is_dark: bool) -> None:
    """Toggle Windows 10/11 native title bar between dark black and crisp white."""
    if sys.platform != "win32":
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id()) or window.winfo_id()
        val = ctypes.c_int(1 if is_dark else 0)
        # DWMWA_USE_IMMUTABLE_DARK_MODE = 20 (Win11 / Win10 20H1+), fallback 19 for older Win10.
        res = ctypes.windll.dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd), 20, ctypes.byref(val), ctypes.sizeof(val)
        )
        if res != 0:
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd), 19, ctypes.byref(val), ctypes.sizeof(val)
            )
    except Exception:
        pass


def configure_ttk_styles(root: tk.Misc, p: ThemePalette) -> None:
    """Configure all ttk styles cleanly for the active monochrome black/white palette."""
    style = ttk.Style(root)
    try:
        if "clam" in style.theme_names():
            style.theme_use("clam")
    except tk.TclError:
        pass

    base_font = ("Segoe UI", 9)
    bold_font = ("Segoe UI", 9, "bold")
    title_font = ("Segoe UI", 14, "bold")

    style.configure(".", font=base_font, background=p.bg_card, foreground=p.fg_primary)
    style.configure("App.TFrame", background=p.bg_app)
    style.configure("Card.TFrame", background=p.bg_card)
    style.configure("Header.TFrame", background=p.bg_card)

    style.configure("Title.TLabel", font=title_font, background=p.bg_card, foreground=p.fg_primary)
    style.configure("Subtitle.TLabel", font=("Segoe UI", 9), background=p.bg_card, foreground=p.fg_muted)
    style.configure("StepTitle.TLabel", font=("Segoe UI", 10, "bold"), background=p.bg_card, foreground=p.fg_primary)
    style.configure("CardTitle.TLabel", font=bold_font, background=p.bg_card, foreground=p.fg_primary)
    style.configure("Muted.TLabel", font=("Segoe UI", 8), background=p.bg_card, foreground=p.fg_muted)
    style.configure("StatusBig.TLabel", font=("Segoe UI", 11, "bold"), background=p.bg_card, foreground=p.fg_primary)
    style.configure("SessionOk.TLabel", font=("Segoe UI", 8, "bold"), background=p.bg_card, foreground=p.fg_primary)
    style.configure("SessionNone.TLabel", font=("Segoe UI", 8), background=p.bg_card, foreground=p.fg_muted)
    style.configure("Empty.TLabel", font=("Segoe UI", 10), background=p.bg_card, foreground=p.fg_muted)

    # Primary solid button (black on light, white on dark)
    style.configure(
        "Accent.TButton",
        background=p.accent_bg,
        foreground=p.accent_fg,
        font=("Segoe UI", 10, "bold"),
        padding=(22, 9),
        borderwidth=0,
        focuscolor=p.accent_bg,
    )
    style.map(
        "Accent.TButton",
        background=[("active", p.accent_hover), ("pressed", p.accent_hover), ("disabled", p.accent_disabled_bg)],
        foreground=[("disabled", p.accent_disabled_fg)],
    )

    # Secondary button
    style.configure(
        "Secondary.TButton",
        background=p.bg_subtle,
        foreground=p.fg_primary,
        font=base_font,
        padding=(11, 6),
        borderwidth=1,
        bordercolor=p.border,
        lightcolor=p.bg_subtle,
        darkcolor=p.bg_subtle,
    )
    style.map(
        "Secondary.TButton",
        background=[("active", p.bg_hover), ("disabled", p.bg_card)],
        foreground=[("disabled", p.fg_placeholder)],
        bordercolor=[("active", p.border_strong)],
    )

    style.configure(
        "Small.TButton",
        background=p.bg_subtle,
        foreground=p.fg_primary,
        font=("Segoe UI", 8),
        padding=(8, 3),
        borderwidth=1,
        bordercolor=p.border,
        lightcolor=p.bg_subtle,
        darkcolor=p.bg_subtle,
    )
    style.map(
        "Small.TButton",
        background=[("active", p.bg_hover)],
        bordercolor=[("active", p.border_strong)],
    )

    style.configure(
        "Control.TButton",
        background=p.bg_card,
        foreground=p.fg_primary,
        font=bold_font,
        padding=(14, 9),
        borderwidth=1,
        bordercolor=p.border_strong,
        lightcolor=p.bg_card,
        darkcolor=p.bg_card,
    )
    style.map(
        "Control.TButton",
        background=[("active", p.bg_subtle), ("disabled", p.bg_app)],
        foreground=[("disabled", p.fg_placeholder)],
        bordercolor=[("disabled", p.border)],
    )

    style.configure(
        "Menu.TMenubutton",
        background=p.bg_card,
        foreground=p.fg_primary,
        font=bold_font,
        padding=(12, 8),
        borderwidth=1,
        bordercolor=p.border,
        arrowcolor=p.fg_primary,
    )
    style.map(
        "Menu.TMenubutton",
        background=[("active", p.bg_subtle)],
        bordercolor=[("active", p.border_strong)],
    )

    # Inputs & comboboxes
    style.configure(
        "TEntry",
        fieldbackground=p.bg_input,
        foreground=p.fg_primary,
        insertcolor=p.fg_primary,
        bordercolor=p.border_strong,
        lightcolor=p.border_strong,
        darkcolor=p.border_strong,
        padding=(6, 4),
    )
    style.configure(
        "TCombobox",
        fieldbackground=p.bg_input,
        background=p.bg_subtle,
        foreground=p.fg_primary,
        arrowcolor=p.fg_primary,
        bordercolor=p.border_strong,
        lightcolor=p.border_strong,
        darkcolor=p.border_strong,
        padding=(5, 3),
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", p.bg_input)],
        foreground=[("readonly", p.fg_primary)],
        selectbackground=[("readonly", p.bg_input)],
        selectforeground=[("readonly", p.fg_primary)],
    )

    # Checkbutton
    style.configure(
        "TCheckbutton",
        background=p.bg_card,
        foreground=p.fg_primary,
        indicatorbackground=p.bg_input,
        indicatorforeground=p.fg_primary,
        focuscolor=p.bg_card,
    )
    style.map(
        "TCheckbutton",
        background=[("active", p.bg_card)],
        indicatorbackground=[("selected", p.accent_bg), ("!selected", p.bg_input)],
        indicatorforeground=[("selected", p.accent_fg)],
    )

    # LabelFrame
    style.configure(
        "TLabelframe",
        background=p.bg_card,
        bordercolor=p.border,
        lightcolor=p.border,
        darkcolor=p.border,
    )
    style.configure(
        "TLabelframe.Label",
        background=p.bg_card,
        foreground=p.fg_primary,
        font=bold_font,
    )

    # Notebook
    style.configure("TNotebook", background=p.bg_app, borderwidth=0, tabmargins=(0, 0, 0, 0))
    style.configure(
        "TNotebook.Tab",
        background=p.bg_app,
        foreground=p.fg_muted,
        font=bold_font,
        padding=(14, 7),
        borderwidth=0,
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", p.bg_card), ("active", p.bg_subtle)],
        foreground=[("selected", p.fg_primary), ("active", p.fg_primary)],
    )

    # Treeview
    style.configure(
        "Treeview",
        font=("Segoe UI", 9),
        rowheight=28,
        background=p.bg_card,
        fieldbackground=p.bg_card,
        foreground=p.fg_primary,
        bordercolor=p.border,
        lightcolor=p.border,
        darkcolor=p.border,
    )
    style.configure(
        "Treeview.Heading",
        font=("Segoe UI", 9, "bold"),
        background=p.bg_subtle,
        foreground=p.fg_primary,
        bordercolor=p.border,
        lightcolor=p.bg_subtle,
        darkcolor=p.bg_subtle,
        padding=(8, 6),
    )
    style.map(
        "Treeview.Heading",
        background=[("active", p.bg_hover)],
    )
    style.map(
        "Treeview",
        background=[("selected", p.row_select_bg)],
        foreground=[("selected", p.row_select_fg)],
    )

    # Scrollbars
    style.configure(
        "Vertical.TScrollbar",
        background=p.bg_subtle,
        troughcolor=p.bg_card,
        bordercolor=p.bg_card,
        arrowcolor=p.fg_muted,
    )
    style.map("Vertical.TScrollbar", background=[("active", p.bg_hover)])

    # Progress bars (crisp monochrome black/white)
    style.configure(
        "MonoMain.Horizontal.TProgressbar",
        troughcolor=p.pb_track,
        background=p.pb_fill,
        bordercolor=p.pb_track,
        lightcolor=p.pb_fill,
        darkcolor=p.pb_fill,
        thickness=10,
    )
    style.configure(
        "MonoSub.Horizontal.TProgressbar",
        troughcolor=p.pb_track,
        background=p.pb_fill_sub,
        bordercolor=p.pb_track,
        lightcolor=p.pb_fill_sub,
        darkcolor=p.pb_fill_sub,
        thickness=6,
    )

    # Style combobox dropdown listbox colors globally for Tk
    try:
        root.option_add("*TCombobox*Listbox.background", p.bg_input)
        root.option_add("*TCombobox*Listbox.foreground", p.fg_primary)
        root.option_add("*TCombobox*Listbox.selectBackground", p.accent_bg)
        root.option_add("*TCombobox*Listbox.selectForeground", p.accent_fg)
    except tk.TclError:
        pass
