#!/usr/bin/env bash
# Source launcher for macOS. Prefer a working Python/Tk runtime already on the
# machine; if needed, install the matching Homebrew Python + Tk formula.
set -euo pipefail

DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

find_python() {
    PY=""
    local brew312=""
    if command -v brew >/dev/null 2>&1; then
        brew312="$(brew --prefix python@3.12 2>/dev/null || true)"
    fi
    local candidates=(
        "$DIR/.venv/bin/python" "$DIR/venv/bin/python" "$DIR/.env/bin/python" \
        "$DIR/runtime/bin/python3" "$DIR/runtime/bin/python" \
        "$DIR/runtime/bin/python3.14" "$DIR/runtime/bin/python3.13" "$DIR/runtime/bin/python3.12" "$DIR/runtime/bin/python3.11" "$DIR/runtime/bin/python3.10" \
        "$DIR/runtime/python/bin/python3" "$DIR/runtime/python/bin/python" \
        "$DIR/runtime/python/bin/python3.14" "$DIR/runtime/python/bin/python3.13" "$DIR/runtime/python/bin/python3.12" "$DIR/runtime/python/bin/python3.11" "$DIR/runtime/python/bin/python3.10" \
        "$DIR/.runtime/bin/python3" "$DIR/.runtime/bin/python" \
        "$DIR/.runtime/bin/python3.14" "$DIR/.runtime/bin/python3.13" "$DIR/.runtime/bin/python3.12" "$DIR/.runtime/bin/python3.11" "$DIR/.runtime/bin/python3.10" \
        "$DIR/.runtime/python/bin/python3" "$DIR/.runtime/python/bin/python" \
        "$DIR/.runtime/python/bin/python3.14" "$DIR/.runtime/python/bin/python3.13" "$DIR/.runtime/python/bin/python3.12" "$DIR/.runtime/python/bin/python3.11" "$DIR/.runtime/python/bin/python3.10" \
        "$DIR/python/bin/python3" "$DIR/python/bin/python" \
        "$DIR/python/bin/python3.14" "$DIR/python/bin/python3.13" "$DIR/python/bin/python3.12" "$DIR/python/bin/python3.11" "$DIR/python/bin/python3.10" \
        "${brew312:+$brew312/bin/python3.12}"
        /opt/homebrew/opt/python@3.12/bin/python3.12
        /usr/local/opt/python@3.12/bin/python3.12
        /opt/homebrew/bin/python3
        /usr/local/bin/python3
        /opt/homebrew/opt/python@*/bin/python3*
        /usr/local/opt/python@*/bin/python3*
        /Library/Frameworks/Python.framework/Versions/*/bin/python3
        "$(command -v python3 || true)"
    )
    local candidate
    for candidate in "${candidates[@]}"; do
        if [[ -n "$candidate" && -x "$candidate" ]] && \
           "$candidate" -c 'import sys, tkinter; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
            PY="$candidate"
            return 0
        fi
    done
    return 1
}

activate_brew_path() {
    if [[ -x /opt/homebrew/bin/brew ]]; then
        eval "$(/opt/homebrew/bin/brew shellenv)"
    elif [[ -x /usr/local/bin/brew ]]; then
        eval "$(/usr/local/bin/brew shellenv)"
    fi
}

install_homebrew() {
    local answer=""
    echo "[INFO] Homebrew is the supported automatic macOS installer for Python + Tk."
    echo "Installing it changes your system and may request an administrator password."
    if ! read -r -p "Install official Homebrew and Python/Tk now? [y/N] " answer; then
        answer=""
    fi
    case "$answer" in
        y|Y|yes|YES) ;;
        *) return 1 ;;
    esac

    local installer
    installer="$(mktemp "${TMPDIR:-/tmp}/gdrive-homebrew.XXXXXX")" || return 1
    if ! curl --fail --location --silent --show-error \
        https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh \
        --output "$installer"; then
        rm -f "$installer"
        echo "[ERROR] Could not download the official Homebrew installer." >&2
        return 1
    fi
    if ! /bin/bash "$installer"; then
        rm -f "$installer"
        echo "[ERROR] Homebrew installation failed; check the message above (Command Line Tools may be required)." >&2
        return 1
    fi
    rm -f "$installer"
    activate_brew_path
    command -v brew >/dev/null 2>&1
}

install_python_runtime() {
    activate_brew_path
    if ! command -v brew >/dev/null 2>&1; then
        if ! install_homebrew; then
            echo "[INFO] Install Python 3.10+ with Tkinter from https://www.python.org/downloads/macos/"
            echo "or install Homebrew and run: brew install python@3.12 python-tk@3.12"
            open "https://www.python.org/downloads/macos/" >/dev/null 2>&1 || true
            return 1
        fi
    fi
    echo "[INFO] Installing Python 3.12 and its matching Tk runtime with Homebrew..."
    brew install python@3.12 python-tk@3.12
}

if ! find_python; then
    install_python_runtime || {
        echo "[ERROR] Python/Tk installation did not complete. No project files were changed."
        exit 1
    }
    find_python || {
        echo "[ERROR] Python 3.10+ with working Tkinter was not found after installation."
        echo "Close and reopen this launcher after installing Python/Tk."
        exit 1
    }
fi

echo "[INFO] Validating Python, Tkinter, pip, and project dependencies..."
if ! RUN_PY="$("$PY" "$DIR/tools/bootstrap_runtime.py" --print-python)"; then
    echo "[ERROR] Could not prepare the isolated project environment."
    echo "Check internet access, write permissions, and pip package availability."
    exit 1
fi
if [[ -z "$RUN_PY" || ! -x "$RUN_PY" ]]; then
    echo "[ERROR] Bootstrap did not return a usable Python interpreter."
    exit 1
fi

nohup "$RUN_PY" "$DIR/main.py" >/dev/null 2>&1 &
