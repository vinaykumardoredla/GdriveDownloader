@echo off
setlocal EnableExtensions
cd /d "%~dp0"

echo [GdriveDownloader] Checking Python and required components...
set "PY="
call :find_python

if not defined PY (
    echo [INFO] Python 3.10+ was not found.
    where winget >nul 2>&1
    if errorlevel 1 goto :python_missing
    choice /C YN /N /M "Install Python 3.12 automatically with winget? [Y/N] "
    if errorlevel 2 goto :python_missing
    winget install --id Python.Python.3.12 -e --source winget --accept-source-agreements --accept-package-agreements
    if errorlevel 1 goto :python_install_failed
    set "PY="
    call :find_python
    if not defined PY goto :python_install_failed
)

%PY% -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python 3.10 or newer is required.
    goto :fail
)

%PY% -c "import tkinter" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python Tkinter is missing. Install Python from python.org with Tcl/Tk enabled.
    goto :fail
)

if not exist "%CD%\.venv\Scripts\python.exe" (
    echo [INFO] Creating the local Python environment...
    %PY% -m venv --system-site-packages "%CD%\.venv"
    if errorlevel 1 (
        echo [ERROR] Could not create .venv.
        goto :fail
    )
)

set "RUNPY=%CD%\.venv\Scripts\python.exe"
if not exist "%RUNPY%" (
    echo [ERROR] Local Python environment is incomplete.
    goto :fail
)

"%RUNPY%" -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
if errorlevel 1 (
    echo [INFO] Rebuilding the local environment with the supported Python version...
    %PY% -m venv --clear --system-site-packages "%CD%\.venv"
    if errorlevel 1 (
        echo [ERROR] Could not repair the local Python environment.
        goto :fail
    )
)

"%RUNPY%" -m pip install --upgrade pip >nul 2>&1
echo [INFO] Checking and updating application dependencies...
"%RUNPY%" -m pip install --upgrade -r "%CD%\requirements.txt"
if errorlevel 1 (
    echo [WARN] Dependency update failed. Trying the already-installed packages...
    "%RUNPY%" -c "import requests, bs4, tkinter" >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] Required dependencies are unavailable.
        goto :fail
    )
)

if exist "%CD%\.venv\Scripts\pythonw.exe" (
    start "" "%CD%\.venv\Scripts\pythonw.exe" "%CD%\main.py"
) else (
    start "" "%RUNPY%" "%CD%\main.py"
)
exit /b 0

:find_python
set "PY="
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
if not errorlevel 1 (
    set "PY=py -3"
    exit /b 0
)
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
if not errorlevel 1 set "PY=python"
exit /b 0

:python_missing
echo [ERROR] Python is required but was not installed.
echo Install Python 3.10+ from https://www.python.org/downloads/windows/
echo Enable "Add Python to PATH" during installation, then run this file again.
goto :fail

:python_install_failed
echo [ERROR] Automatic Python installation failed.
echo Install Python 3.10+ from https://www.python.org/downloads/windows/
goto :fail

:fail
pause
exit /b 1
