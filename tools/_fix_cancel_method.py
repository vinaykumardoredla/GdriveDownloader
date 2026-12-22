from pathlib import Path

path = Path('gui/app.py')
s = path.read_text(encoding='utf-8')

# Remove the _cancel_periodic_update_check method
old = '''    def _cancel_periodic_update_check(self) -> None:
        if self._upd_interval_after_id:
            try:
                self.root.after_cancel(self._upd_interval_after_id)
            except tk.TclError:
                pass
            self._upd_interval_after_id = None

        def _run_background_update_check(self) -> None:'''

new = '''    def _run_background_update_check(self) -> None:'''

if old in s:
    s = s.replace(old, new)
    path.write_text(s, encoding='utf-8')
    print("Removed _cancel_periodic_update_check method")
else:
    print("Not found")

# Also fix the indentation of _run_background_update_check
s = s.replace('        def _run_background_update_check', '    def _run_background_update_check')
s = s.replace('        """Single background', '    """Single background')
s = s.replace('        if not self.settings', '    if not self.settings')
s = s.replace('        return', '    return')
s = s.replace('        repo = self', '    repo = self')
s = s.replace('        if not repo:', '    if not repo:')
s = s.replace('        return', '    return')
s = s.replace('        self._upd_check_busy', '    self._upd_check_busy')
s = s.replace('        def _bg', '    def _bg')
s = s.replace('            info = None', '        info = None')
s = s.replace('            try:', '        try:')
s = s.replace('                if getattr', '            if getattr')
s = s.replace('                    info = check_for_updates', '                info = check_for_updates')
s = s.replace('                        repo,', '                    repo,')
s = s.replace('                        current_version=self._app_version,', '                    current_version=self._app_version,')
s = s.replace('                        timeout_s=8,', '                    timeout_s=8,')
s = s.replace('                        use_cache=False,', '                    use_cache=False,')
s = s.replace('                    )', '                )')
s = s.replace('                else:', '            else:')
s = s.replace('                    info = check_for_repo_updates', '                info = check_for_repo_updates')
s = s.replace('                        repo,', '                    repo,')
s = s.replace('                        timeout_s=8,', '                    timeout_s=8,')
s = s.replace('                        use_cache=False,', '                    use_cache=False,')
s = s.replace('                    )', '                )')
s = s.replace('            except Exception:', '        except Exception:')
s = s.replace('                info = None', '            info = None')
s = s.replace('            if not self._closing:', '        if not self._closing:')
s = s.replace('                self.event_queue.put', '            self.event_queue.put')
s = s.replace('                    EngineEvent(', '                EngineEvent(')
s = s.replace('                        type="background_update_found",', '                    type="background_update_found",')
s = s.replace('                        payload={"info": info},', '                    payload={"info": info},')
s = s.replace('                    )', '                )')
s = s.replace('                )', '            )')
s = s.replace('        threading.Thread', '    threading.Thread')
s = s.replace('            target=_bg', '        target=_bg')
s = s.replace('            daemon=True', '        daemon=True')
s = s.replace('            name="BackgroundUpdateCheck"', '        name="BackgroundUpdateCheck"')
s = s.replace('            )', '        )')
s = s.replace('        .start()', '    .start()')

path.write_text(s, encoding='utf-8')
print("Fixed indentation")
