@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title 门店经营异常哨兵 v2
if not exist "logs" mkdir "logs"
set "LOG=%~dp0logs\start.log"
echo [start] %date% %time% >> "%LOG%"

echo ==================================================
echo   门店经营异常哨兵 v2  (FastAPI 8000 + Streamlit 8501)
echo ==================================================
echo.

rem ---------- 1. 找装了依赖的 python ----------
set "PY="
call :try_file "%~dp0.venv\Scripts\python.exe"
if not defined PY call :try_file "%USERPROFILE%\.workbuddy-ai\binaries\python\envs\default\Scripts\python.exe"
if not defined PY call :try_path
if not defined PY (
    echo [错误] 没找到已安装依赖的 Python。
    echo.
    echo 请先在本目录执行一次：
    echo     python -m pip install -r requirements.txt
    echo [error] no python with deps >> "%LOG%"
    pause
    exit /b 1
)
echo [1/4] 解释器：%PY%
echo [1/4] python=%PY% >> "%LOG%"

rem ---------- 2. 依赖 ----------
%PY% -c "import fastapi,uvicorn,sqlalchemy,streamlit,multipart,pandas" >nul 2>&1
if errorlevel 1 (
    echo [2/4] 首次运行，安装依赖（约 1-3 分钟）...
    %PY% -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [错误] 依赖安装失败，检查网络后重试
        echo [error] pip failed >> "%LOG%"
        pause
        exit /b 1
    )
) else (
    echo [2/4] 依赖已就绪
)
echo [2/4] deps ok >> "%LOG%"

rem ---------- 3. 生产版 Streamlit 配置（隧道场景必需）----------
rem 走公网隧道时，Streamlit 自带的 CORS/XSRF 校验会因为 Host 变化掐断 WebSocket。
rem 这样本地跑的和明天演示的是同一份配置，避免"本机好的、公网坏的"。
if not exist ".streamlit\config.toml" (
    if exist "deploy\streamlit\config.toml" (
        mkdir ".streamlit" 2>nul
        copy /y "deploy\streamlit\config.toml" ".streamlit\config.toml" >nul
        echo [3/4] 已写入 .streamlit\config.toml（关 CORS/XSRF，只听 127.0.0.1）
    )
) else (
    echo [3/4] 沿用已有 .streamlit\config.toml
)

rem ---------- 4. 开两个窗口 ----------
echo [4/4] 启动后端 8000 与 前端 8501
start "哨兵-后端8000" /d "%~dp0" cmd /k "%PY% -m uvicorn backend.main:app --host 127.0.0.1 --port 8000"
timeout /t 5 /nobreak >nul
start "哨兵-前端8501" /d "%~dp0" cmd /k "%PY% -m streamlit run frontend/app.py --server.port 8501"
timeout /t 8 /nobreak >nul
start "" http://127.0.0.1:8501

echo.
echo 已启动。两个新窗口（后端 8000 / 前端 8501）不要关，关掉就是停服务。
echo 接口文档：http://127.0.0.1:8000/docs
echo 要开公网链接，再双击 start_tunnel.bat
echo [start] done >> "%LOG%"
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
