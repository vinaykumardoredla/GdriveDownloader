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

echo "[INFO] Preparing a validated project runtime and dependencies..."
RUN_PY="$("$PY" "$DIR/tools/bootstrap_runtime.py" --print-python)"
if [[ -z "$RUN_PY" || ! -x "$RUN_PY" ]]; then
    echo "[ERROR] Could not prepare a working Python environment."
    exit 1
fi

nohup "$RUN_PY" "$DIR/main.py" >/dev/null 2>&1 &
