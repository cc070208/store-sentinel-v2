#!/usr/bin/env bash
# 重启两个服务并做健康检查。GitHub Actions 拉完代码后调用这个脚本。
# 用法： bash deploy/linux/restart.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LOG="$ROOT/logs/deploy.log"
mkdir -p "$ROOT/logs"

say() { echo "[$(date '+%F %T')] $*" | tee -a "$LOG"; }

say "重启 sentinel-api / sentinel-web"
sudo systemctl restart sentinel-api
sudo systemctl restart sentinel-web

# 后端健康检查：/health 返回 200 才算起来
ok=0
for i in $(seq 1 30); do
  if curl -fsS -m 3 http://127.0.0.1:8000/health >/dev/null 2>&1; then
    ok=1; say "后端就绪（${i}s）"; break
  fi
  sleep 1
done
if [ "$ok" -ne 1 ]; then
  say "后端 30 秒内未就绪，最后 40 行日志："
  tail -n 40 "$ROOT/logs/api.log" | tee -a "$LOG" || true
  exit 1
fi

# 前端健康检查：Streamlit 的探活端点是 /_stcore/health
ok=0
for i in $(seq 1 40); do
  if curl -fsS -m 3 http://127.0.0.1:8501/_stcore/health >/dev/null 2>&1; then
    ok=1; say "前端就绪（${i}s）"; break
  fi
  sleep 1
done
if [ "$ok" -ne 1 ]; then
  say "前端 40 秒内未就绪，最后 40 行日志："
  tail -n 40 "$ROOT/logs/web.log" | tee -a "$LOG" || true
  exit 1
fi

say "部署完成：commit=$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)"
