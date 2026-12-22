#!/usr/bin/env sh
# Double-clickable / terminal launcher for Linux (Ubuntu, Debian, Mint, Fedora, Arch, openSUSE, etc.)
set -eu

DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
cd "$DIR"

# Find Python 3
if command -v python3 >/dev/null 2>&1; then
    PY="python3"
elif command -v python >/dev/null 2>&1; then
    PY="python"
else
    echo "[ERROR] Python 3 is not installed."
    echo "  Ubuntu/Debian/Mint/Pop!_OS: sudo apt install python3 python3-venv python3-tk"
    echo "  Fedora:                     sudo dnf install python3 python3-tkinter"
    echo "  Arch/Manjaro:               sudo pacman -S python tk"
    echo "  openSUSE:                   sudo zypper install python3 python3-tk"
    exit 1
fi

# Verify tkinter is available (often a separate system package on Linux)
if ! "$PY" -c "import tkinter" >/dev/null 2>&1; then
    echo "[ERROR] Python tkinter (GUI library) is missing."
    echo "Install it for your distro:"
    echo "  Ubuntu/Debian/Mint/Pop!_OS: sudo apt install python3-tk python3-venv"
    echo "  Fedora:                     sudo dnf install python3-tkinter"
    echo "  Arch/Manjaro:               sudo pacman -S tk"
    echo "  openSUSE:                   sudo zypper install python3-tk"
    exit 1
fi

# Prefer local .venv if created earlier, else system Python if deps already exist.
if [ -x "$DIR/.venv/bin/python" ] && "$DIR/.venv/bin/python" -c "import requests, bs4, tkinter" >/dev/null 2>&1; then
    RUN_PY="$DIR/.venv/bin/python"
elif "$PY" -c "import requests, bs4, tkinter" >/dev/null 2>&1; then
    RUN_PY="$PY"
else
    echo "Setting up local Python environment (.venv) and installing dependencies..."
    "$PY" -m venv --system-site-packages "$DIR/.venv"
    "$DIR/.venv/bin/python" -m pip install --upgrade pip >/dev/null
    "$DIR/.venv/bin/python" -m pip install -r "$DIR/requirements.txt"
    RUN_PY="$DIR/.venv/bin/python"
fi

# Launch detached so closing the terminal keeps the app open
nohup "$RUN_PY" "$DIR/main.py" >/dev/null 2>&1 &
