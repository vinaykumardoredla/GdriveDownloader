@echo off
setlocal EnableExtensions
cd /d "%~dp0"

echo [GdriveDownloader] Checking for Python 3.10+ with working Tkinter...
set "PY_EXE="
set "PY_ARGS="
call :find_python

if not defined PY_EXE (
    echo [INFO] No usable Python + Tkinter runtime was found.
    where winget >nul 2>&1
    if errorlevel 1 goto :python_unavailable
    choice /C YN /N /M "Install the official Python 3.12 runtime with winget? [Y/N] "
    if errorlevel 2 goto :python_unavailable
    winget install --id Python.Python.3.12 -e --source winget --accept-source-agreements --accept-package-agreements
    if errorlevel 1 goto :python_install_failed
    set "PY_EXE="
    set "PY_ARGS="
    call :find_python
    if not defined PY_EXE goto :python_install_failed
)

echo [INFO] Preparing a validated project-local environment and dependencies...
set "RUNPY="
set "PY_OUT=%TEMP%\GdriveDownloader-python-%RANDOM%-%RANDOM%.txt"
"%PY_EXE%" %PY_ARGS% "%CD%\tools\bootstrap_runtime.py" --print-python > "%PY_OUT%"
if errorlevel 1 (
    del /q "%PY_OUT%" >nul 2>&1
    echo [ERROR] Could not prepare a working Python environment.
    echo Check internet access and permissions, or use the Windows portable release.
    goto :fail
)
set /p "RUNPY="<"%PY_OUT%"
del /q "%PY_OUT%" >nul 2>&1
if not defined RUNPY (
    echo [ERROR] Bootstrap returned no Python interpreter path.
    goto :fail
)
if not exist "%RUNPY%" (
    echo [ERROR] The selected Python runtime is missing: "%RUNPY%"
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
set "PY_EXE="
set "PY_ARGS="
call :try_local "%CD%\.venv\Scripts\python.exe"
if defined PY_EXE exit /b 0
call :try_local "%CD%\venv\Scripts\python.exe"
if defined PY_EXE exit /b 0
call :try_local "%CD%\.env\Scripts\python.exe"
if defined PY_EXE exit /b 0
call :try_local "%CD%\python.exe"
if defined PY_EXE exit /b 0
call :try_local "%CD%\runtime\python.exe"
if defined PY_EXE exit /b 0
call :try_local "%CD%\runtime\python\python.exe"
if defined PY_EXE exit /b 0
call :try_local "%CD%\.runtime\python.exe"
if defined PY_EXE exit /b 0
call :try_local "%CD%\.runtime\python\python.exe"
if defined PY_EXE exit /b 0
call :try_local "%CD%\python\python.exe"
if defined PY_EXE exit /b 0

rem Prefer the runtime installed by our explicit winget recovery path, then the user's default.
py -3.12 -c "import sys, tkinter; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
if not errorlevel 1 (
    set "PY_EXE=py"
    set "PY_ARGS=-3.12"
    exit /b 0
)
py -3 -c "import sys, tkinter; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
if not errorlevel 1 (
    set "PY_EXE=py"
    set "PY_ARGS=-3"
    exit /b 0
)
python -c "import sys, tkinter; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
if not errorlevel 1 set "PY_EXE=python"
exit /b 0

:try_local
if not exist "%~1" exit /b 0
"%~1" -c "import sys, tkinter; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
if not errorlevel 1 set "PY_EXE=%~1"
exit /b 0

:python_unavailable
echo [ERROR] A usable Python 3.10+ runtime with Tkinter is required for the source launcher.
echo Install Python from https://www.python.org/downloads/windows/ with Tcl/Tk enabled,
echo or download the zero-Python Windows portable release from GitHub Releases.
start "" "https://www.python.org/downloads/windows/"
goto :fail

:python_install_failed
echo [ERROR] Automatic Python installation or validation failed.
echo Install Python 3.10+ from https://www.python.org/downloads/windows/
echo Be sure the installer includes Tcl/Tk, then run this launcher again.
goto :fail

:fail
pause
exit /b 1
