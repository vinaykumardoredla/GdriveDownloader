from pathlib import Path

path = Path('gui/app.py')
s = path.read_text(encoding='utf-8')

# Remove the three unused variable declarations
lines_to_remove = [
    '        self._launch_update_popup_pending = False\n',
    '        self._launch_update_popup_shown = False\n',
    '        self._upd_interval_after_id: Optional[str] = None\n',
]

for line in lines_to_remove:
    s = s.replace(line, '')

path.write_text(s, encoding='utf-8')
print("Removed unused variable declarations")
