from pathlib import Path
s=Path('gui/app.py').read_text(encoding='utf-8')
for i,line in enumerate(s.splitlines(),1):
    if '_upd_' in line or 'check_updates' in line or 'schedule' in line and 'update' in line.lower():
        print(f'{i}: {line}')
