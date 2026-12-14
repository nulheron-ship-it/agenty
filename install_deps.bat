@echo off
chcp 65001 >nul
set PYTHONUTF8=1
setlocal enabledelayedexpansion
cd /d "%~dp0"

echo.
echo ================================================
echo   AGENTY -- installing dependencies
echo ================================================
echo.

REM Find Python with multiple fallback methods (Microsoft Store compatible).
set "PYCMD="

py -3.13 -c "import sys" >nul 2>&1
if !ERRORLEVEL! == 0 ( set "PYCMD=py -3.13" & goto :pyfound )

py -3.12 -c "import sys" >nul 2>&1
if !ERRORLEVEL! == 0 ( set "PYCMD=py -3.12" & goto :pyfound )

py -c "import sys" >nul 2>&1
if !ERRORLEVEL! == 0 ( set "PYCMD=py" & goto :pyfound )

python -c "import sys" >nul 2>&1
if !ERRORLEVEL! == 0 ( set "PYCMD=python" & goto :pyfound )

python3 -c "import sys" >nul 2>&1
if !ERRORLEVEL! == 0 ( set "PYCMD=python3" & goto :pyfound )

echo [ERROR] Python not found.
echo Install Python 3.12 or 3.13 from https://www.python.org/downloads/
pause
exit /b 1

:pyfound
echo [OK] Python found: !PYCMD!
!PYCMD! --version
echo.

echo Upgrading pip...
!PYCMD! -m pip install --upgrade pip
echo.

echo Installing dependencies from requirements.txt...
echo (This may take several minutes -- crewai pulls a lot of libraries.)
echo.
!PYCMD! -m pip install -r requirements.txt
set "INSTALL_RC=!ERRORLEVEL!"

echo.
if !INSTALL_RC! == 0 (
    echo ================================================
    echo   Done. Run Start_Web.bat to launch the server.
    echo ================================================
) else (
    echo ================================================
    echo   [WARNING] Installation finished with errors
    echo   exit code: !INSTALL_RC!
    echo ================================================
    echo.
    echo Possible reasons:
    echo   1. Python 3.14+ is not supported by crewai --
    echo      use Python 3.12 or 3.13.
    echo   2. Corporate firewall is blocking pypi.org.
    echo   3. pip has no permission to write to system folders --
    echo      try with --user flag:
    echo         !PYCMD! -m pip install --user -r requirements.txt
)
echo.
pause
