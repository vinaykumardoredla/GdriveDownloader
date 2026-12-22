from pathlib import Path
s=Path('gui/app.py').read_text(encoding='utf-8')
lines=s.splitlines()
for i in range(2960, 3000):
    try:
        print(f'{i+1}: {lines[i]}')
    except:
        print(f'{i+1}: [unicode error]')
