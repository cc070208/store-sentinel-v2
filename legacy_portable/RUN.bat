@echo off
setlocal
cd /d "%~dp0"
title Store Sentinel Agent - Launcher

echo ==========================================================
echo    Store Sentinel Agent  /  One-click Launcher
echo ==========================================================
echo.
echo   Folder : %CD%
echo   Guide  : HOW_TO_RUN.md
echo.

rem ---------- locate a Python interpreter ----------
set "PYEXE="
set "PYARG="

where python >nul 2>nul
if not errorlevel 1 (
    set "PYEXE=python"
    goto :found
)
where py >nul 2>nul
if not errorlevel 1 (
    set "PYEXE=py"
    set "PYARG=-3"
    goto :found
)
for %%P in (
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
) do (
    if exist %%P (
        set "PYEXE=%%~P"
        goto :found
    )
)
goto :nopy

:found
echo [1/3] Python interpreter found.
"%PYEXE%" %PYARG% -c "import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>nul
if errorlevel 1 (
    echo.
    echo [ERROR] Python 3.10 or newer is required.
    "%PYEXE%" %PYARG% --version
    echo         Download: https://www.python.org/downloads/
    echo.
    pause
    exit /b 1
)

echo [2/3] Checking dependencies and data.
echo       First run installs 5 packages from PyPI (needs internet, 40-80 MB).
echo.
"%PYEXE%" %PYARG% bootstrap.py --yes
echo.
echo [3/3] Server stopped. Press any key to close this window.
pause >nul
exit /b 0

:nopy
echo [ERROR] Python was not found on this machine.
echo.
echo   Install Python 3.10 - 3.13 from https://www.python.org/downloads/
echo   IMPORTANT: tick "Add python.exe to PATH" during installation,
echo   then double-click RUN.bat again.
echo.
pause
exit /b 1
