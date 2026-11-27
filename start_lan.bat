@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title 门店经营异常哨兵 v2 · 局域网演示
if not exist "logs" mkdir "logs"

set "PY="
call :try_file "%~dp0.venv\Scripts\python.exe"
if not defined PY call :try_file "%USERPROFILE%\.workbuddy-ai\binaries\python\envs\default\Scripts\python.exe"
if not defined PY call :try_path
if not defined PY (
    echo [错误] 没找到已安装依赖的 Python，先执行：
    echo     python -m pip install -r requirements.txt
    pause
    exit /b 1
)

rem 取本机局域网 IP（取最后一个 IPv4，通常就是当前联网那块网卡）
set "IP=127.0.0.1"
for /f "tokens=2 delims=:" %%A in ('ipconfig ^| findstr /c:"IPv4"') do (
    set "T=%%A"
    set "T=!T: =!"
    if not "!T!"=="" set "IP=!T!"
)

echo ==================================================
echo   局域网演示：同一 WiFi 下的手机 / 电脑都能打开
echo ==================================================
echo.

echo [1/3] 启动后端 8000（只监听本机，不对外暴露）
start "哨兵-后端8000" /d "%~dp0" cmd /k "%PY% -m uvicorn backend.main:app --host 127.0.0.1 --port 8000"
timeout /t 5 /nobreak >nul

echo [2/3] 启动前端 8501（监听 0.0.0.0，局域网可访问）
start "哨兵-前端8501" /d "%~dp0" cmd /k "%PY% -m streamlit run frontend/app.py --server.port 8501 --server.address 0.0.0.0"
timeout /t 8 /nobreak >nul

echo [3/3] 打开本机页面
start "" http://127.0.0.1:8501

echo.
echo ==================================================
echo   本机      http://127.0.0.1:8501
echo   局域网    http://%IP%:8501      ^<-- 手机 / 别人的电脑用这个
echo ==================================================
echo.
echo 注意：
echo   1. 首次启动若弹出 Windows 防火墙提示，必须勾选"专用网络"并允许，
echo      否则其他设备连不进来（提示只会出现一次）。
echo   2. 电脑要一直开着，别让它睡眠。
echo   3. 手机和电脑必须在同一个 WiFi 下。
echo.
pause
exit /b 0

:try_file
if not exist "%~1" goto :eof
"%~1" -c "import fastapi" >nul 2>&1
if errorlevel 1 goto :eof
set "PY=%~1"
goto :eof

:try_path
python -c "import fastapi" >nul 2>&1
if errorlevel 1 goto :eof
set "PY=python"
goto :eof
