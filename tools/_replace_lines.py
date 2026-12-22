from pathlib import Path

path = Path('gui/app.py')
s = path.read_text(encoding='utf-8')

# Replace the two lines
old = '''        self._poll_events()
        self._poll_system_theme()
        self._maybe_auto_check_updates()
        self._schedule_periodic_update_check()'''

new = '''        self._poll_events()
        self._poll_system_theme()
        # Single background update check after UI is ready (no popup, no intervals).
        self.root.after(3000, self._run_background_update_check)'''

if old in s:
    s = s.replace(old, new)
    path.write_text(s, encoding='utf-8')
    print("Replaced successfully")
else:
    print("Not found - trying alternative...")
    # Try without exact spacing
    import re
    s = re.sub(
        r'self\._maybe_auto_check_updates\(\)\s*\n\s*self\._schedule_periodic_update_check\(\)',
        '# Single background update check after UI is ready (no popup, no intervals).\n        self.root.after(3000, self._run_background_update_check)',
        s
    )
    path.write_text(s, encoding='utf-8')
    print("Done with regex")
