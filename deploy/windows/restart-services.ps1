# 重启两个 Windows 服务并做健康检查（GitHub Actions 拉完代码后调用）
# 用法： powershell -ExecutionPolicy Bypass -File deploy\windows\restart-services.ps1
param(
    [int]$WaitSeconds = 40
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

$nssm = (Get-Command nssm -ErrorAction SilentlyContinue)
if ($nssm) { $nssm = $nssm.Source }
elseif (Test-Path "C:\ProgramData\chocolatey\bin\nssm.exe") { $nssm = "C:\ProgramData\chocolatey\bin\nssm.exe" }
else { throw "找不到 nssm.exe" }

Say "重启 SentinelAPI / SentinelWeb"
& $nssm restart SentinelAPI | Out-Null
& $nssm restart SentinelWeb | Out-Null

function Wait-Healthy([string]$Url, [string]$Name, [int]$Seconds) {
    for ($i = 1; $i -le $Seconds; $i++) {
        try {
            $r = Invoke-WebRequest -Uri $Url -TimeoutSec 3 -UseBasicParsing
            if ($r.StatusCode -ge 200 -and $r.StatusCode -lt 400) {
                Say "$Name 就绪（${i}s）"
                return $true
            }
        } catch { }
        Start-Sleep -Seconds 1
    }
    Say "$Name ${Seconds}s 内未就绪"
    return $false
}

$okApi = Wait-Healthy "http://127.0.0.1:8000/health" "后端" $WaitSeconds
$okWeb = Wait-Healthy "http://127.0.0.1:8501/_stcore/health" "前端" $WaitSeconds

if (-not $okApi) {
    Say "后端日志尾部："
    Get-Content (Join-Path $LogDir "api.log") -Tail 40 -ErrorAction SilentlyContinue |
        ForEach-Object { Say "  $_" }
    exit 1
}
if (-not $okWeb) {
    Say "前端日志尾部："
    Get-Content (Join-Path $LogDir "web.log") -Tail 40 -ErrorAction SilentlyContinue |
        ForEach-Object { Say "  $_" }
    exit 1
}

$sha = "unknown"
try { $sha = (git -C $Root rev-parse --short HEAD) } catch { }
Say "部署完成：commit=$sha"
exit 0
