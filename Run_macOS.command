#!/usr/bin/env bash
# Double-clickable macOS launcher.
set -euo pipefail

DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

find_python() {
    PY=""
    for candidate in /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3 || true)"; do
        if [[ -n "$candidate" && -x "$candidate" ]] && \
           "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
            PY="$candidate"
            return 0
        fi
    done
    return 1
}

install_python() {
    if command -v brew >/dev/null 2>&1; then
        echo "[INFO] Installing Python and Tkinter with Homebrew..."
        brew install python python-tk
        return $?
    fi
    echo "[ERROR] Homebrew is not installed."
    echo "Install Python from https://www.python.org/downloads/macos/"
    open "https://www.python.org/downloads/macos/" >/dev/null 2>&1 || true
    return 1
}

if ! find_python; then
    install_python || exit 1
    find_python || {
        echo "[ERROR] Python 3.10+ was not found after installation."
        echo "Close and reopen this launcher after installing Python."
        exit 1
    }
fi

if ! "$PY" -c 'import tkinter' >/dev/null 2>&1; then
    if command -v brew >/dev/null 2>&1; then
        echo "[INFO] Installing the missing Tkinter runtime with Homebrew..."
        PY_MINOR="$("$PY" -c 'import sys; print(f\"{sys.version_info.major}.{sys.version_info.minor}\")')"
        brew install "python-tk@$PY_MINOR" || brew install python-tk || true
        find_python || true
    fi
    "$PY" -c 'import tkinter' >/dev/null 2>&1 || {
        echo "[ERROR] Python Tkinter is missing. Install Python from python.org or run: brew install python-tk"
        exit 1
    }
fi

if ! "$PY" -m pip --version >/dev/null 2>&1; then
    "$PY" -m ensurepip --upgrade >/dev/null 2>&1 || true
fi

if [[ ! -x "$DIR/.venv/bin/python" ]]; then
    echo "[INFO] Creating the local Python environment..."
    "$PY" -m venv --system-site-packages "$DIR/.venv" || {
        echo "[ERROR] Could not create .venv. Check the Python installation and retry."
        exit 1
    }
fi

RUN_PY="$DIR/.venv/bin/python"
if ! "$RUN_PY" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
    echo "[ERROR] The existing .venv uses an unsupported Python version. Remove .venv and retry."
    exit 1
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

nohup "$RUN_PY" "$DIR/main.py" >/dev/null 2>&1 &
