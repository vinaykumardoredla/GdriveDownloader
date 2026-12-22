"""Reusable monochrome UI widgets for clear interaction feedback and layout polish."""

from __future__ import annotations

import tkinter as tk
from typing import Callable, Optional

from .theme import ThemePalette


class FilterPill(tk.Label):
    """Clickable monochrome pill button with clear active/hover states and live counts."""

    def __init__(
        self,
        parent: tk.Misc,
        text: str,
        key: str,
        on_click: Callable[[str], None],
        palette: ThemePalette,
        active: bool = False,
    ):
        super().__init__(
            parent,
            text=text,
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=4,
            cursor="hand2",
            bd=1,
            relief="solid",
        )
        self.key = key
        self._on_click = on_click
        self._active = active
        self._hovered = False
        self._palette = palette
        self.bind("<Button-1>", lambda _e: self._on_click(self.key))
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.apply_palette(palette)

    def set_active(self, active: bool) -> None:
        self._active = active
        self._paint()

    def set_text(self, text: str) -> None:
        self.configure(text=text)

    def apply_palette(self, palette: ThemePalette) -> None:
        self._palette = palette
        self._paint()

    def _on_enter(self, _e=None) -> None:
        self._hovered = True
        self._paint()

    def _on_leave(self, _e=None) -> None:
        self._hovered = False
        self._paint()

    def _paint(self) -> None:
        p = self._palette
        if self._active:
            bg, fg = p.accent_bg, p.accent_fg
            highlight = p.accent_bg
        elif self._hovered:
            bg, fg = p.bg_hover, p.fg_primary
            highlight = p.border_strong
        else:
            bg, fg = p.bg_card, p.fg_muted
            highlight = p.border
        self.configure(bg=bg, fg=fg, highlightbackground=highlight, highlightthickness=1, bd=0)


class ToastBanner:
    """Non-blocking inverted monochrome toast notification that auto-dismisses cleanly."""

    def __init__(self, parent: tk.Misc, palette: ThemePalette):
        self._parent = parent
        self._palette = palette
        self._after_id: Optional[str] = None
        self._label = tk.Label(
            parent,
            text="",
            font=("Segoe UI", 9, "bold"),
            padx=16,
            pady=8,
            bd=0,
            cursor="hand2",
        )
        self._label.bind("<Button-1>", lambda _e: self.hide())
        self.apply_palette(palette)

    def apply_palette(self, palette: ThemePalette) -> None:
        self._palette = palette
        self._label.configure(bg=palette.accent_bg, fg=palette.accent_fg)

    def show(self, message: str, duration_ms: int = 3200) -> None:
        if self._after_id:
            try:
                self._parent.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None
        self._label.configure(text=message)
        self._label.place(relx=0.5, rely=1.0, y=-18, anchor="s")
        self._label.lift()
        self._after_id = self._parent.after(duration_ms, self.hide)

    def hide(self) -> None:
        if self._after_id:
            try:
                self._parent.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None
        self._label.place_forget()
