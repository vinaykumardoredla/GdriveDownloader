#!/usr/bin/env bash
# Double-clickable macOS launcher (equivalent of Windows .bat)
set -euo pipefail

DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

# Locate Python 3 (prefer Homebrew or python.org over older Apple stub)
PY=""
for cand in /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3 || true)"; do
    if [[ -n "$cand" && -x "$cand" ]]; then
        PY="$cand"
        break
    fi
done

if [[ -z "$PY" ]]; then
    echo "[ERROR] Python 3 is not installed."
    echo "Install from https://www.python.org/downloads/macos/ (includes Tkinter)"
    echo "or via Homebrew: brew install python python-tk"
    read -r -p "Press Enter to close..." _
    exit 1
fi

if ! "$PY" -c "import tkinter" >/dev/null 2>&1; then
    echo "[ERROR] Python tkinter (GUI library) is missing."
    echo "Install python-tk via Homebrew (brew install python-tk) or use the official python.org installer."
    read -r -p "Press Enter to close..." _
    exit 1
fi

if [[ -x "$DIR/.venv/bin/python" ]] && "$DIR/.venv/bin/python" -c "import requests, bs4, tkinter" >/dev/null 2>&1; then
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

nohup "$RUN_PY" "$DIR/main.py" >/dev/null 2>&1 &
