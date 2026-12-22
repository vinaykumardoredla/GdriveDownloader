from pathlib import Path

path = Path('gui/app.py')
s = path.read_text(encoding='utf-8')

old = '''        self._closing = True
        self._cancel_access_check()
        self._cancel_net_retry()
        self._cancel_periodic_update_check()
        if self._auto_resume_after_id:'''

new = '''        self._closing = True
        self._cancel_access_check()
        self._cancel_net_retry()
        if self._auto_resume_after_id:'''

if old in s:
    s = s.replace(old, new)
    path.write_text(s, encoding='utf-8')
    print("Removed")
else:
    print("Not found")
