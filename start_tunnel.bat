@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title 临时公网隧道 (trycloudflare)
if not exist "logs" mkdir "logs"

where cloudflared >nul 2>&1
if errorlevel 1 (
    echo [错误] 找不到 cloudflared。
    echo.
    echo 安装（一条命令，装完重开本窗口）：
    echo     winget install --id Cloudflare.cloudflared
    echo.
    pause
    exit /b 1
)

set "WEBLOG=logs\tunnel_web.log"
del /q "%WEBLOG%" 2>nul

echo 正在建立前端隧道（本机 8501）...
start "cloudflared-前端" /d "%~dp0" cmd /k "cloudflared tunnel --url http://localhost:8501 --loglevel info --logfile logs\tunnel_web.log"

set /a N=0
:waitweb
timeout /t 2 /nobreak >nul
set /a N+=1
findstr /C:"trycloudflare.com" "%WEBLOG%" >nul 2>&1
if errorlevel 1 (
    if !N! GEQ 25 goto :fail
    goto :waitweb
)

echo.
echo ==================================================
echo   前端公网地址（复制到浏览器即可）
echo ==================================================
for /f "tokens=*" %%L in ('findstr /C:"https://" "%WEBLOG%"') do echo    %%L
echo.

rem ---------- 可选：再开一条后端隧道 ----------
rem 默认不开。Streamlit 是"服务端"调后端（127.0.0.1:8000），
rem 浏览器根本不碰 8000，多暴露一条等于多一个没鉴权的入口。
if /i "%~1"=="api" (
    echo [注意] 你要求同时开后端隧道。这会把你没有任何认证的接口
    echo        直接暴露到公网，任何人拿到链接都能调。演示结束记得关窗口。
    echo.
    set "APILOG=logs\tunnel_api.log"
    del /q "%APILOG%" 2>nul
    start "cloudflared-后端" /d "%~dp0" cmd /k "cloudflared tunnel --url http://localhost:8000 --loglevel info --logfile logs\tunnel_api.log"
    set /a M=0
    :waitapi
    timeout /t 2 /nobreak >nul
    set /a M+=1
    findstr /C:"trycloudflare.com" "%APILOG%" >nul 2>&1
    if errorlevel 1 (
        if !M! GEQ 25 goto :failapi
        goto :waitapi
    )
    echo ==================================================
    echo   后端公网地址（仅供临时调试，用完即关）
    echo ==================================================
    for /f "tokens=*" %%L in ('findstr /C:"https://" "%APILOG%"') do echo    %%L
    echo.
)

echo 提示：
echo   1. 浏览器直接打开上面的 https 地址，就是完整页面
echo   2. 不需要改 .env 里的 API_BASE（保持 http://127.0.0.1:8000）
echo   3. 不需要改 ALLOWED_ORIGINS（浏览器不直接调后端）
echo   4. 链接是临时的，关掉 cloudflared 窗口就失效
echo   5. 演示结束把两个黑窗口都关掉
echo.
pause
exit /b 0

:fail
echo.
echo [失败] 25 秒内没拿到公网地址。请在 cloudflared 窗口里看具体报错：
echo        常见原因：网络被墙、代理软件拦截、公司防火墙
pause
exit /b 1

:failapi
echo.
echo [失败] 后端隧道没起来，看 cloudflared-后端 窗口
pause
exit /b 1
