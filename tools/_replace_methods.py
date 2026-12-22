from pathlib import Path

path = Path('gui/app.py')
s = path.read_text(encoding='utf-8')

old = '''    def _schedule_periodic_update_check(self) -> None:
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
        UpdateDialog(self.root, self._update_info_available, self.palette, self._apply_staged_update)'''

new = '''    def _run_background_update_check(self) -> None:
        """Single background update check after app is fully loaded. No popup, just sets unread dot."""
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
                        use_cache=False,
                    )
                else:
                    info = check_for_repo_updates(
                        repo,
                        timeout_s=8,
                        use_cache=False,
                    )
            except Exception:
                info = None
            if not self._closing:
                self.event_queue.put(
                    EngineEvent(
                        type="background_update_found",
                        payload={"info": info},
                    )
                )

        threading.Thread(target=_bg, daemon=True, name="BackgroundUpdateCheck").start()

    def _on_background_update_found(self, info: Optional[UpdateInfo]) -> None:
        self._upd_check_busy = False
        if self._closing or not self.root.winfo_exists() or info is None:
            return
        if info.has_update:
            self._set_update_unread(info)
        else:
            self._clear_update_unread()'''

if old in s:
    s = s.replace(old, new)
    path.write_text(s, encoding='utf-8')
    print("Replaced successfully")
else:
    print("Old text not found - trying to find difference")
    # Try to find where it differs
    idx = s.find("def _schedule_periodic_update_check")
    if idx >= 0:
        print(f"Found at index {idx}")
        print(repr(s[idx:idx+200]))
