# NSSM 安装脚本：把 FastAPI(8000) 与 Streamlit(8501) 注册成 Windows 服务
# 用法（管理员 PowerShell）：
#   Set-ExecutionPolicy -Scope Process Bypass -Force
#   .\deploy\windows\install-services.ps1
#   .\deploy\windows\install-services.ps1 -Uninstall   # 卸载
param(
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

# deploy\windows -> 项目根
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$LogDir = Join-Path $Root "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

$SvcApi = "SentinelAPI"
$SvcWeb = "SentinelWeb"

function Get-Nssm {
    $cmd = Get-Command nssm -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($p in @("C:\ProgramData\chocolatey\bin\nssm.exe", "C:\nssm\win64\nssm.exe", "C:\nssm\nssm.exe")) {
        if (Test-Path $p) { return $p }
    }
    throw "找不到 nssm.exe。请先安装： choco install nssm -y  或从 https://nssm.cc/download 解压后把 nssm.exe 放进 PATH"
}

function Get-Python {
    # 优先用项目自带 venv，避免服务跑在"另一个没装依赖的 python"上
    $venv = Join-Path $Root ".venv\Scripts\python.exe"
    if (Test-Path $venv) { return $venv }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    throw "找不到 python.exe。请先在项目目录创建虚拟环境： python -m venv .venv"
}

$nssm = Get-Nssm

function Remove-ServiceIfExists([string]$Name) {
    $svc = Get-Service -Name $Name -ErrorAction SilentlyContinue
    if ($svc) {
        Write-Host "  停止并删除已存在的服务 $Name"
        & $nssm stop $Name | Out-Null
        Start-Sleep -Seconds 1
        & $nssm remove $Name confirm | Out-Null
        Start-Sleep -Seconds 1
    }
}

if ($Uninstall) {
    foreach ($n in @($SvcWeb, $SvcApi)) {
        Remove-ServiceIfExists $n
        Write-Host "已卸载 $n"
    }
    exit 0
}

$python = Get-Python
Write-Host "项目根 : $Root"
Write-Host "Python : $python"
Write-Host "NSSM   : $nssm"

foreach ($n in @($SvcWeb, $SvcApi)) { Remove-ServiceIfExists $n }

# ---------------- 后端 ----------------
& $nssm install $SvcApi $python
& $nssm set $SvcApi AppParameters "-m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --workers 1 --proxy-headers"
& $nssm set $SvcApi AppDirectory $Root
& $nssm set $SvcApi DisplayName "Sentinel API (FastAPI 8000)"
& $nssm set $SvcApi Description "门店经营异常哨兵 · 后端接口"
& $nssm set $SvcApi Start SERVICE_AUTO_START
& $nssm set $SvcApi AppExit Default Restart
& $nssm set $SvcApi AppRestartDelay 3000
& $nssm set $SvcApi AppThrottle 5000
# 日志：stdout/stderr 分开存，单文件 20MB 自动轮转（不轮转的话跑几个月会把盘写满）
& $nssm set $SvcApi AppStdout (Join-Path $LogDir "api.log")
& $nssm set $SvcApi AppStderr (Join-Path $LogDir "api.log")
& $nssm set $SvcApi AppRotateFiles 1
& $nssm set $SvcApi AppRotateOnline 1
& $nssm set $SvcApi AppRotateBytes 20971520
& $nssm set $SvcApi AppStopMethodConsole 15000

# ---------------- 前端 ----------------
& $nssm install $SvcWeb $python
& $nssm set $SvcWeb AppParameters "-m streamlit run frontend/app.py --server.address 127.0.0.1 --server.port 8501 --server.headless true --browser.gatherUsageStats false"
& $nssm set $SvcWeb AppDirectory $Root
& $nssm set $SvcWeb DisplayName "Sentinel Web (Streamlit 8501)"
& $nssm set $SvcWeb Description "门店经营异常哨兵 · 前端页面"
# 前端依赖后端，先起 API 再起 Web
& $nssm set $SvcWeb DependOnService $SvcApi
& $nssm set $SvcWeb AppEnvironmentExtra "API_BASE=http://127.0.0.1:8000"
& $nssm set $SvcWeb Start SERVICE_AUTO_START
& $nssm set $SvcWeb AppExit Default Restart
& $nssm set $SvcWeb AppRestartDelay 3000
& $nssm set $SvcWeb AppThrottle 5000
& $nssm set $SvcWeb AppStdout (Join-Path $LogDir "web.log")
& $nssm set $SvcWeb AppStderr (Join-Path $LogDir "web.log")
& $nssm set $SvcWeb AppRotateFiles 1
& $nssm set $SvcWeb AppRotateOnline 1
& $nssm set $SvcWeb AppRotateBytes 20971520
& $nssm set $SvcWeb AppStopMethodConsole 15000

Write-Host ""
Write-Host "启动服务..."
Start-Service $SvcApi
Start-Sleep -Seconds 4
Start-Service $SvcWeb

Start-Sleep -Seconds 5
Get-Service $SvcApi, $SvcWeb | Format-Table Name, Status, StartType -AutoSize

foreach ($u in @("http://127.0.0.1:8000/health", "http://127.0.0.1:8501/_stcore/health")) {
    try {
        $r = Invoke-WebRequest -Uri $u -TimeoutSec 10 -UseBasicParsing
        Write-Host ("  {0} -> HTTP {1}" -f $u, $r.StatusCode)
    } catch {
        Write-Host ("  {0} -> 失败：{1}" -f $u, $_.Exception.Message)
    }
}

Write-Host ""
Write-Host "完成。日志在 $LogDir\api.log 与 $LogDir\web.log"
Write-Host "日常命令： nssm restart SentinelAPI / nssm restart SentinelWeb"
