from pathlib import Path
s=Path('gui/app.py').read_text(encoding='utf-8')
for i,line in enumerate(s.splitlines(),1):
    if 'def _handle_event' in line or 'launch_update_found' in line or 'manual_update_result' in line:
        print(f'{i}: {line}')
