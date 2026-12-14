@echo off
chcp 65001 >nul
set PYTHONUTF8=1
setlocal enabledelayedexpansion

cd /d "%~dp0"

echo.
echo ================================================
echo   AGENTY -- WEB INTERFACE
echo ================================================
echo   Browser: http://127.0.0.1:8000
echo   Press Ctrl+C in this window to stop the server.
echo ================================================
echo.

REM Find Python: try multiple methods.
REM Microsoft Store Python sometimes does not appear in `where python`,
REM but `python --version` works through App Execution Aliases.
set "PYCMD="

REM Method 1: py launcher for 3.13
py -3.13 -c "import sys" >nul 2>&1
if !ERRORLEVEL! == 0 (
    set "PYCMD=py -3.13"
    goto :pyfound
)

REM Method 2: py launcher for 3.12
py -3.12 -c "import sys" >nul 2>&1
if !ERRORLEVEL! == 0 (
    set "PYCMD=py -3.12"
    goto :pyfound
)

REM Method 3: py launcher default
py -c "import sys" >nul 2>&1
if !ERRORLEVEL! == 0 (
    set "PYCMD=py"
    goto :pyfound
)

REM Method 4: direct python check
python -c "import sys" >nul 2>&1
if !ERRORLEVEL! == 0 (
    set "PYCMD=python"
    goto :pyfound
)

REM Method 5: direct python3 check
python3 -c "import sys" >nul 2>&1
if !ERRORLEVEL! == 0 (
    set "PYCMD=python3"
    goto :pyfound
)

REM None worked.
echo [ERROR] Python is not found.
echo.
echo Tried: py -3.13, py -3.12, py, python, python3
echo.
echo If you have Python from Microsoft Store, try opening cmd.exe and run:
echo    python --version
echo If that works -- there is a PATH issue. Try restarting cmd or your computer.
echo.
echo Otherwise install Python 3.12 or 3.13 from https://www.python.org/downloads/
echo During installation, check "Add Python to PATH".
echo.
pause
exit /b 1

:pyfound
echo [OK] Using: !PYCMD!
!PYCMD! --version
echo.

REM Check core dependencies.
!PYCMD! -c "import fastapi, uvicorn, jinja2, pydantic" 2>nul
if !ERRORLEVEL! NEQ 0 (
    echo [ERROR] Missing core web server dependencies.
    echo.
    echo Run this command:
    echo    !PYCMD! -m pip install -r requirements.txt
    echo.
    echo Or simply double-click install_deps.bat in this folder.
    echo.
    pause
    exit /b 1
)

echo Starting web server...
echo.
!PYCMD! app.py

echo.
echo ================================================
echo   Server stopped (exit code: !ERRORLEVEL!)
echo ================================================
echo.
echo If you see an error message above -- please copy it.
echo If startup_error.log file appeared in this folder -- send its content.
pause
