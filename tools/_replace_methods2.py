from pathlib import Path
import re

path = Path('gui/app.py')
s = path.read_text(encoding='utf-8')

# Use regex to find and replace the entire block
pattern = re.compile(
    r'def _schedule_periodic_update_check\(self\) -> None:.*?def _maybe_show_launch_update_popup\(self\) -> None:.*?UpdateDialog\(self\.root, self\._update_info_available, self\.palette, self\._apply_staged_update\)',
    re.DOTALL
)

match = pattern.search(s)
if match:
    print(f"Found match at {match.start()}-{match.end()}")
    new_text = '''    def _run_background_update_check(self) -> None:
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
    s = s[:match.start()] + new_text + s[match.end():]
    path.write_text(s, encoding='utf-8')
    print("Replaced via regex")
else:
    print("No match found")
