from pathlib import Path
s=Path('gui/app.py').read_text(encoding='utf-8')
for i,line in enumerate(s.splitlines(),1):
    if '_cancel_periodic_update_check' in line:
        print(f'{i}: {line}')
