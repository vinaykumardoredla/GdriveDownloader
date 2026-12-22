from pathlib import Path
s=Path('gui/app.py').read_text(encoding='utf-8')
for i,line in enumerate(s.splitlines(),1):
    if '_poll_events' in line or '_poll_system_theme' in line or '_maybe_auto_check_updates' in line or '_schedule_periodic_update_check' in line:
        print(f'{i}: {line}')
