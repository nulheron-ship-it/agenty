@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"

echo.
echo ================================================
echo   AGENTY -- CLI MODE
echo ================================================
echo.

where python >nul 2>&1
if %ERRORLEVEL% == 0 (
    python agency.py
) else (
    py agency.py
)

echo.
pause
