@echo off
setlocal
cd /d "%~dp0"
title 门店经营异常哨兵 Agent

echo ============================================================
echo    门店经营异常哨兵 Agent
echo ============================================================
echo.

rem ===================== 第一步：找 Python =====================
set "PY="

rem 1) 随包附带的绿色版运行时（如果有）
if exist "%~dp0runtime\python.exe" (
    set "PY=%~dp0runtime\python.exe"
    goto :found
)

rem 2) 本机 WorkBuddy 自带环境（已装好依赖，直接复用最省事）
if exist "%USERPROFILE%\.workbuddy-ai\binaries\python\envs\default\Scripts\python.exe" (
    set "PY=%USERPROFILE%\.workbuddy-ai\binaries\python\envs\default\Scripts\python.exe"
    goto :found
)

rem 3) PATH 里的 python
where python >nul 2>nul
if not errorlevel 1 (
    set "PY=python"
    goto :found
)

rem 4) 常见安装位置（用户级安装可能不进 PATH）
for %%P in (
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
    "C:\Python312\python.exe"
    "C:\Python311\python.exe"
) do (
    if exist %%P (
        set "PY=%%~P"
        goto :found
    )
)

goto :no_python

rem ===================== 找到后：交给 bootstrap =====================
:found
"%PY%" -c "import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>nul
if errorlevel 1 (
    echo [错误] 找到的 Python 版本过低，本程序需要 3.10 或更高。
    echo        当前版本：
    "%PY%" --version
    echo.
    echo        请安装新版 Python 后重新运行本脚本。
    echo        https://www.python.org/downloads/
    echo.
    pause
    exit /b 1
)

"%PY%" "%~dp0bootstrap.py" %*
goto :end

rem ===================== 没找到：征求同意后安装 =====================
:no_python
echo [检测结果] 没有找到 Python。
echo.
echo   本程序需要 Python 3.10 或更高版本。
echo.
echo   可以让我自动下载安装，也可以你自己装：
echo     下载地址 https://www.python.org/downloads/
echo     安装时务必勾选 "Add python.exe to PATH"
echo.
echo   自动安装说明：
echo     - 只装给当前用户，不需要管理员权限
echo     - 不会覆盖或影响系统里已有的 Python
echo     - 需要联网下载约 25 MB
echo.
set /p ANSWER=是否自动下载并安装 Python 3.12？(Y/N):
if /i not "%ANSWER%"=="Y" goto :manual

echo.
echo 正在下载 Python 3.12.7，请稍候…
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; try { Invoke-WebRequest -Uri 'https://www.python.org/ftp/python/3.12.7/python-3.12.7-amd64.exe' -OutFile \"$env:TEMP\python-installer.exe\" -UseBasicParsing } catch { exit 1 }"
if not exist "%TEMP%\python-installer.exe" goto :dl_fail

echo 正在安装（约 1-2 分钟，请勿关闭窗口）…
"%TEMP%\python-installer.exe" /quiet InstallAllUsers=0 PrependPath=1 Include_pip=1 Include_test=0
del "%TEMP%\python-installer.exe" >nul 2>nul

set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not exist "%PY%" goto :install_fail

echo 安装完成 √
echo.
"%PY%" "%~dp0bootstrap.py" %*
goto :end

:dl_fail
echo.
echo [失败] 下载没有成功，可能是网络或代理问题。
goto :manual

:install_fail
echo.
echo [失败] 安装没有完成，可能被安全软件拦截了。
goto :manual

:manual
echo.
echo 请手动安装 Python 后，重新双击本脚本即可。
echo   下载地址：https://www.python.org/downloads/
echo.
pause
exit /b 1

:end
echo.
echo 服务已停止，可以关闭本窗口。
pause
