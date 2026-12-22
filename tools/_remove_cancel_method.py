from pathlib import Path

path = Path('gui/app.py')
s = path.read_text(encoding='utf-8')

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
