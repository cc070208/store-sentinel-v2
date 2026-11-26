# Windows 一键部署：git 拉取 + 重启服务 + 健康检查
# 由 GitHub Actions 调用，也可以在服务器上手动执行
param(
    [string]$Branch = "main"
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$LogDir = Join-Path $Root "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Log = Join-Path $LogDir "deploy.log"

function Say($msg) {
    $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Write-Host $line
    Add-Content -Path $Log -Value $line -Encoding UTF8
}

Say "== 拉取代码 ($Branch) =="
Set-Location $Root
$before = (git rev-parse HEAD)
git fetch --prune origin
git reset --hard "origin/$Branch"
$after = (git rev-parse HEAD)
Say "$before -> $after"

$changed = git diff --name-only $before $after
Say ("变更文件数: " + ($changed | Measure-Object).Count)

if ($changed -match "requirements.txt") {
    Say "== requirements.txt 有变化，更新依赖 =="
    $py = Join-Path $Root ".venv\Scripts\python.exe"
    if (-not (Test-Path $py)) { $py = "python" }
    & $py -m pip install -q -r requirements.txt
}

if ($changed -match "^(shared/|migrate_business\.py)") {
    Say "== 表结构相关文件有变化，执行迁移（幂等） =="
    $py = Join-Path $Root ".venv\Scripts\python.exe"
    if (-not (Test-Path $py)) { $py = "python" }
    try { & $py migrate_business.py } catch { Say "迁移跳过：$($_.Exception.Message)" }
}

Say "== 重启服务 =="
& (Join-Path $PSScriptRoot "restart-services.ps1")
