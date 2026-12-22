from pathlib import Path
s=Path('gui/app.py').read_text(encoding='utf-8')
lines=s.splitlines()
for i in range(1250, 1300):
    print(f'{i+1}: {lines[i]}')
