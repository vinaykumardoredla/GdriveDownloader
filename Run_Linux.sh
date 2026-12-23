#!/usr/bin/env sh
# Double-clickable / terminal launcher for Linux.
set -eu

DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
cd "$DIR"

find_python() {
    PY=""
    for candidate in python3 python; do
        if command -v "$candidate" >/dev/null 2>&1 && \
           "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
            PY="$candidate"
            return 0
        fi
    done
    return 1
}

install_python_packages() {
    echo "[INFO] Python/Tkinter is missing. Attempting automatic system setup..."
    if command -v apt-get >/dev/null 2>&1; then
        sudo apt-get update && sudo apt-get install -y python3 python3-venv python3-pip python3-tk
    elif command -v dnf >/dev/null 2>&1; then
        sudo dnf install -y python3 python3-pip python3-tkinter
    elif command -v pacman >/dev/null 2>&1; then
        sudo pacman -Sy --needed --noconfirm python python-pip tk
    elif command -v zypper >/dev/null 2>&1; then
        sudo zypper --non-interactive install python3 python3-pip python3-tk
    else
        return 1
    fi
}

if ! find_python; then
    install_python_packages || true
    find_python || {
        echo "[ERROR] Python 3.10+ is not installed."
        echo "Install Python using your distribution's package manager, then run this file again."
        exit 1
    }
fi

if ! "$PY" -c 'import tkinter' >/dev/null 2>&1; then
    install_python_packages || true
    "$PY" -c 'import tkinter' >/dev/null 2>&1 || {
        echo "[ERROR] Python Tkinter is missing."
        echo "Install the tkinter package for your Linux distribution, then run this file again."
        exit 1
    }
fi

if ! "$PY" -m pip --version >/dev/null 2>&1; then
    install_python_packages || true
fi

if [ ! -x "$DIR/.venv/bin/python" ]; then
    echo "[INFO] Creating the local Python environment..."
    "$PY" -m venv --system-site-packages "$DIR/.venv" || {
        echo "[ERROR] Could not create .venv. Install the python3-venv package and retry."
        exit 1
    }
fi

RUN_PY="$DIR/.venv/bin/python"
if ! "$RUN_PY" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
    echo "[INFO] Rebuilding the local environment with the supported Python version..."
    "$PY" -m venv --clear --system-site-packages "$DIR/.venv" || {
        echo "[ERROR] Could not repair the local Python environment."
        exit 1
    }
fi

echo "[INFO] Checking and updating application dependencies..."
"$RUN_PY" -m pip install --upgrade pip >/dev/null 2>&1 || true
if ! "$RUN_PY" -m pip install --upgrade -r "$DIR/requirements.txt"; then
    echo "[WARN] Dependency update failed. Trying the already-installed packages..."
    "$RUN_PY" -c 'import requests, bs4, tkinter' >/dev/null 2>&1 || {
        echo "[ERROR] Required dependencies are unavailable. Check your internet connection and retry."
        exit 1
    }
fi

# Launch detached so closing the terminal keeps the app open.
nohup "$RUN_PY" "$DIR/main.py" >/dev/null 2>&1 &
