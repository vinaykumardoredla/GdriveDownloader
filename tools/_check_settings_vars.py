from pathlib import Path
s=Path('gui/app.py').read_text(encoding='utf-8')
for i,line in enumerate(s.splitlines(),1):
    if 'launch_update_popup' in line or '_upd_interval_after_id' in line or '_upd_check_busy' in line:
        print(f'{i}: {line}')
