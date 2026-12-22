from pathlib import Path
s=Path('gui/app.py').read_text(encoding='utf-8')
lines=s.splitlines()
for i,line in enumerate(lines,1):
    if '_set_update_unread' in line or '_clear_update_unread' in line or '_settings_unread_dot' in line:
        print(f'{i}: {line}')
