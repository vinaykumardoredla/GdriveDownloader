from pathlib import Path
s=Path('gui/app.py').read_text(encoding='utf-8')
for i,line in enumerate(s.splitlines(),1):
    if 'def _cancel_periodic_update_check' in line:
        print(f'{i}: {line}')
        # Print next 10 lines
        for j in range(i, min(i+10, len(s.splitlines()))):
            print(f'{j+1}: {s.splitlines()[j]}')
        break
