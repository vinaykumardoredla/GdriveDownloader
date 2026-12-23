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

echo [INFO] Preparing a validated project runtime and dependencies...
set "RUNPY="
for /f "usebackq delims=" %%P in (`%PY% "%CD%\tools\bootstrap_runtime.py" --print-python`) do if not defined RUNPY set "RUNPY=%%P"
if not defined RUNPY (
    echo [ERROR] Could not prepare a working Python environment.
    goto :fail
)
if not exist "%RUNPY%" (
    echo [ERROR] The selected Python runtime is missing.
    goto :fail
)

set "RUNPYW=%RUNPY:python.exe=pythonw.exe%"
if exist "%RUNPYW%" (
    start "" "%RUNPYW%" "%CD%\main.py"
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
