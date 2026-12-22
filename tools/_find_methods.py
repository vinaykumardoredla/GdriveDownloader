from pathlib import Path
s=Path('gui/app.py').read_text(encoding='utf-8')
for i,line in enumerate(s.splitlines(),1):
    if 'def _maybe_auto_check_updates' in line or 'def _schedule_periodic_update_check' in line or 'def _on_periodic_update_tick' in line or 'def _on_launch_update_found' in line or 'def _maybe_show_launch_update_popup' in line:
        print(f'{i}: {line}')
