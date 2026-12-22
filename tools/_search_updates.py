from pathlib import Path
s=Path('gui/app.py').read_text(encoding='utf-8')
for i,line in enumerate(s.splitlines(),1):
    if 'update' in line.lower() and ('check' in line.lower() or 'interval' in line.lower() or 'periodic' in line.lower() or 'auto_check' in line.lower() or '_upd_' in line):
        print(f'{i}: {line}')
