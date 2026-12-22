from pathlib import Path
s=Path('gui/app.py').read_text(encoding='utf-8')
lines=s.splitlines()
for i in range(2990, 3010):
    print(f'{i+1}: {repr(lines[i])}')
