#!/usr/bin/env sh
# Source launcher for Linux. It installs OS-level Python/Tk/venv packages when
# possible, then delegates isolated package setup and runtime validation to the
# standard-library-only Python bootstrap.
set -eu

DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
cd "$DIR"

find_python() {
    PY=""
    for candidate in \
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
        python3.14 python3.13 python3.12 python3.11 python3.10 python3 python; do
        if command -v "$candidate" >/dev/null 2>&1 && \
           "$candidate" -c 'import sys, tkinter; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
            PY="$candidate"
            return 0
        fi
    done
    return 1
}

run_as_root() {
    if [ "$(id -u)" -eq 0 ]; then
        "$@"
    elif command -v sudo >/dev/null 2>&1; then
        sudo "$@"
    else
        echo "[ERROR] System packages need administrator access; run as root or install Python/Tk manually." >&2
        return 1
    fi
}

install_python_packages() {
    echo "[INFO] Installing Python, Tkinter, pip, and venv using the system package manager..."
    if command -v apt-get >/dev/null 2>&1; then
        run_as_root apt-get update || return 1
        run_as_root apt-get install -y python3 python3-venv python3-pip python3-tk
    elif command -v dnf >/dev/null 2>&1; then
        run_as_root dnf install -y python3 python3-pip python3-tkinter
    elif command -v pacman >/dev/null 2>&1; then
        run_as_root pacman -S --needed --noconfirm python python-pip tk
    elif command -v zypper >/dev/null 2>&1; then
        run_as_root zypper --non-interactive install python3 python3-pip python3-tk
    else
        echo "[ERROR] No supported package manager found (apt, dnf, pacman, or zypper)." >&2
        return 1
    fi
}

if ! find_python; then
    install_python_packages || true
    find_python || {
        echo "[ERROR] Python 3.10+ with working Tkinter is still unavailable." >&2
        echo "Your distribution may provide an older Python or require manual setup." >&2
        echo "Install Python 3.10+ with Tkinter and venv, or use the Linux portable release:" >&2
        echo "https://github.com/vinaykumardoredla/GdriveDownloader/releases" >&2
        exit 1
    }
fi

echo "[INFO] Validating Python, Tkinter, pip, and project dependencies..."
if ! RUN_PY="$("$PY" "$DIR/tools/bootstrap_runtime.py" --print-python)"; then
    echo "[ERROR] Could not prepare the isolated project environment." >&2
    echo "Check network access, permissions, and that your distribution provides Python venv/pip." >&2
    exit 1
fi
if [ -z "$RUN_PY" ] || [ ! -x "$RUN_PY" ]; then
    echo "[ERROR] Bootstrap did not return a usable Python interpreter." >&2
    exit 1
fi

# Launch detached so closing the terminal keeps the app open.
nohup "$RUN_PY" "$DIR/main.py" >/dev/null 2>&1 &
