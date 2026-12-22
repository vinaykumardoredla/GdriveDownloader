from pathlib import Path
s=Path('gui/app.py').read_text(encoding='utf-8')
lines=s.splitlines()
for i,line in enumerate(lines,1):
    if '_maybe_auto_check_updates' in line or '_schedule_periodic_update_check' in line or '_on_check_updates_click' in line or '_run_update_check' in line:
        print(f'{i}: {line}')
