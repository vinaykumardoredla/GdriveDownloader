from pathlib import Path

path = Path('gui/app.py')
s = path.read_text(encoding='utf-8')

# Replace the launch_update_found handler with background_update_found
old = '''        elif etype == "launch_update_found":
            self._on_launch_update_found(
                p.get("info"),
                from_interval=bool(p.get("from_interval", False)),
            )'''

new = '''        elif etype == "background_update_found":
            self._on_background_update_found(p.get("info"))'''

if old in s:
    s = s.replace(old, new)
    path.write_text(s, encoding='utf-8')
    print("Replaced event handler")
else:
    print("Old text not found")
