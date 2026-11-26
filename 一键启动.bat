@echo off
setlocal
cd /d "%~dp0"
title 门店经营异常哨兵 v2 启动器
set "LOG=%~dp0启动日志.txt"
echo [start] %date% %time% >> "%LOG%"

echo ==================================================
echo   门店经营异常哨兵 v2
echo ==================================================
echo.

rem ---------- 1. 找一个真的装了依赖的 python ----------
rem 这台机器上 PATH 里的 python 指向裸解释器（versions\3.13.12），
rem 依赖其实装在 .workbuddy-ai 的 envs\default 里。先探测再决定用哪个。
set "PY="
call :probe python
if not defined PY call :probe "%USERPROFILE%\.workbuddy-ai\binaries\python\envs\default\Scripts\python.exe"
if not defined PY call :probe "%USERPROFILE%\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
if not defined PY (
    py -3 -c "import fastapi" >nul 2>&1 && set "PY=py -3"
)
if not defined PY (
    echo [错误] 没找到已安装依赖的 Python。
    echo.
    echo 请先在这个目录执行：python -m pip install -r requirements.txt
    echo 或把 Python 装到 PATH 后重试。
    echo [error] no python with deps >> "%LOG%"
    pause
    exit /b 1
)
echo [1/4] 解释器：%PY%
echo [1/4] python=%PY% >> "%LOG%"

rem ---------- 2. 依赖 ----------
%PY% -c "import fastapi, uvicorn, sqlalchemy, streamlit, multipart" >nul 2>&1
if errorlevel 1 (
    echo [2/4] 首次运行，安装依赖（约 1-3 分钟）...
    %PY% -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo [错误] 依赖安装失败：检查网络，或手动执行
        echo    %PY% -m pip install -r requirements.txt
        echo [error] pip failed >> "%LOG%"
        pause
        exit /b 1
    )
) else (
    echo [2/4] 依赖已就绪
)
echo [2/4] deps ok >> "%LOG%"

rem ---------- 3/4. 先看端口是否已经在跑（重复双击不该报端口冲突）----------
set "SKIP_API="
set "SKIP_WEB="
netstat -ano | findstr ":8000" | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 set "SKIP_API=1"
netstat -ano | findstr ":8501" | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 set "SKIP_WEB=1"

if defined SKIP_API (
    echo [3/4] 后端 8000 已在运行，跳过启动
) else (
    echo [3/4] 启动后端  http://127.0.0.1:8000
    start "哨兵-后端8000" /d "%~dp0" cmd /k "%PY% -m uvicorn backend.main:app --host 127.0.0.1 --port 8000"
    timeout /t 6 /nobreak >nul
)

if defined SKIP_WEB (
    echo [4/4] 前端 8501 已在运行，跳过启动
) else (
    echo [4/4] 启动前端  http://127.0.0.1:8501
    start "哨兵-前端8501" /d "%~dp0" cmd /k "%PY% -m streamlit run frontend/app.py --server.port 8501"
    timeout /t 8 /nobreak >nul
)
start "" http://127.0.0.1:8501

echo.
echo 已就绪。若刚才新开了窗口（后端 8000 / 前端 8501），请勿关闭——关掉就是停服务。
echo 接口文档：http://127.0.0.1:8000/docs
echo 若页面打不开，先看上面的日志，或查看 启动日志.txt
echo [done] %date% %time% >> "%LOG%"
echo.
pause
exit /b 0

:probe
%~1 -c "import fastapi" >nul 2>&1
if not errorlevel 1 set "PY=%~1"
goto :eof
