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

if ! "$PY" -m venv --help >/dev/null 2>&1; then
    install_python_packages || true
fi

echo "[INFO] Preparing a validated project runtime and dependencies..."
RUN_PY="$("$PY" "$DIR/tools/bootstrap_runtime.py" --print-python)"
if [ -z "$RUN_PY" ] || [ ! -x "$RUN_PY" ]; then
    echo "[ERROR] Could not prepare a working Python environment."
    exit 1
fi

# Launch detached so closing the terminal keeps the app open.
nohup "$RUN_PY" "$DIR/main.py" >/dev/null 2>&1 &
