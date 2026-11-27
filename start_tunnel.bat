@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title 临时公网隧道 (trycloudflare)
if not exist "logs" mkdir "logs"

rem cloudflared 装完不一定在 PATH 里（winget 装到 Program Files 需重开终端），
rem 所以这里逐个位置找，别因为 PATH 没刷新就报"没安装"。
set "CF="
call :find_cf
if not defined CF (
    echo [错误] 找不到 cloudflared。
    echo.
    echo 安装：
    echo     winget install --id Cloudflare.cloudflared
    echo 装完把本窗口关掉重开一次（让 PATH 生效），或直接放到默认路径：
    echo     "C:\Program Files (x86)\cloudflared\cloudflared.exe"
    pause
    exit /b 1
)
echo 使用：%CF%
echo.

set "WEBLOG=logs\tunnel_web.log"
del /q "%WEBLOG%" 2>nul

echo 正在建立前端隧道（本机 8501）...
start "cloudflared-前端" /d "%~dp0" "%CF%" tunnel --url http://localhost:8501 --loglevel info --logfile logs\tunnel_web.log

set /a N=0
:waitweb
timeout /t 2 /nobreak >nul
set /a N+=1
findstr /C:"trycloudflare.com" "%WEBLOG%" >nul 2>&1
if errorlevel 1 (
    if !N! GEQ 30 goto :fail
    goto :waitweb
)

echo.
echo ==================================================
echo   前端公网地址（复制到浏览器）
echo ==================================================
for /f "tokens=*" %%L in ('findstr /C:"https://" "%WEBLOG%"') do echo    %%L
echo.
echo 如果打开显示 530 或一直转圈：隧道没连上 Cloudflare 边缘。
echo   看 cloudflared 窗口里的报错，常见是本机/路由器代理劫持了
echo   argotunnel.com（fake-IP），TLS 会被重置。这种情况改用 start_lan.bat。
echo.

if /i "%~1"=="api" (
    echo [注意] 你要求同时开后端隧道，等于把这套没有认证的接口暴露到公网。
    echo        演示完记得关窗口。
    echo.
    set "APILOG=logs\tunnel_api.log"
    del /q "%APILOG%" 2>nul
    start "cloudflared-后端" /d "%~dp0" "%CF%" tunnel --url http://localhost:8000 --loglevel info --logfile logs\tunnel_api.log
    set /a M=0
    :waitapi
    timeout /t 2 /nobreak >nul
    set /a M+=1
    findstr /C:"trycloudflare.com" "%APILOG%" >nul 2>&1
    if errorlevel 1 (
        if !M! GEQ 30 goto :failapi
        goto :waitapi
    )
    echo ==================================================
    echo   后端公网地址（仅临时调试）
    echo ==================================================
    for /f "tokens=*" %%L in ('findstr /C:"https://" "%APILOG%"') do echo    %%L
    echo.
)

echo 提示：不需要改 .env 里的 API_BASE 与 ALLOWED_ORIGINS（浏览器不直接调后端）。
echo.
pause
exit /b 0

:fail
echo.
echo [失败] 30 秒内没拿到公网地址，看 cloudflared 窗口里的报错。
echo        若出现 TLS handshake with edge error 或 530，
echo        是本机网络/代理拦了 Cloudflare 隧道，请改用 start_lan.bat。
pause
exit /b 1

:failapi
echo.
echo [失败] 后端隧道没起来，看 cloudflared-后端 窗口。
pause
exit /b 1

:find_cf
where cloudflared >nul 2>&1 && set "CF=cloudflared" && goto :eof
if exist "%ProgramFiles(x86)%\cloudflared\cloudflared.exe" set "CF=%ProgramFiles(x86)%\cloudflared\cloudflared.exe" && goto :eof
if exist "%ProgramFiles%\cloudflared\cloudflared.exe" set "CF=%ProgramFiles%\cloudflared\cloudflared.exe" && goto :eof
if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links\cloudflared.exe" set "CF=%LOCALAPPDATA%\Microsoft\WinGet\Links\cloudflared.exe" && goto :eof
goto :eof
