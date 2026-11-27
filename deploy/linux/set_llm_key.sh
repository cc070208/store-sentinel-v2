#!/usr/bin/env bash
# 服务器端一键设置 LLM API Key。
#
# 为什么需要这个脚本：
#   systemd 用 EnvironmentFile=/opt/sentinel-v2/.env 注入环境变量，后端
#   SENTINEL_LLM_KEY 的优先级高于网页存在数据库里的 Key。手改 .env 容易
#   漏掉权限、忘记重启，或者在 shell 历史里留下明文 Key。这个脚本把三件事
#   一次做完：安全写入 → 收紧权限 → 重启服务。
#
# 用法（推荐交互式，输入不回显、不进 shell 历史）：
#   sudo bash deploy/linux/set_llm_key.sh
#   sudo bash deploy/linux/set_llm_key.sh --clear     # 移除锁定，改回网页配置
#   echo 'sk-xxx' | sudo bash deploy/linux/set_llm_key.sh --stdin   # 自动化场景
set -euo pipefail

ENV_FILE="${SENTINEL_ENV_FILE:-/opt/sentinel-v2/.env}"
SERVICE="${SENTINEL_API_SERVICE:-sentinel-api}"
OWNER="${SENTINEL_OWNER:-sentinel:sentinel}"

usage() {
  cat <<'EOF'
用法:
  set_llm_key.sh              交互式输入 Key（推荐，不回显、不进历史）
  set_llm_key.sh --stdin      从标准输入读 Key（自动化用）
  set_llm_key.sh --clear      移除 SENTINEL_LLM_KEY，改回网页配置
  set_llm_key.sh --help       显示本帮助
EOF
}

clear_key() {
  [ -f "$ENV_FILE" ] || { echo "文件不存在：$ENV_FILE" >&2; exit 1; }
  awk '
    /^[[:space:]]*#?[[:space:]]*SENTINEL_LLM_KEY[[:space:]]*=/ { next }
    { print }
  ' "$ENV_FILE" > "${ENV_FILE}.tmp"
  mv "${ENV_FILE}.tmp" "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  chown "$OWNER" "$ENV_FILE" 2>/dev/null || true
  systemctl daemon-reload
  systemctl restart "$SERVICE"
  echo "已移除 SENTINEL_LLM_KEY 并重启 $SERVICE；现在可在网页「系统配置 → ④ AI 引擎」设置 Key。"
}

case "${1:-}" in
  --help|-h)
    usage
    exit 0
    ;;
  --clear)
    clear_key
    exit 0
    ;;
  --stdin)
    IFS= read -r KEY || true
    ;;
  "")
    if [ -t 0 ]; then
      read -rsp "请输入 API Key（不回显）：" KEY
      echo
    else
      IFS= read -r KEY || true
    fi
    ;;
  *)
    echo "未知参数：$1" >&2
    usage
    exit 2
    ;;
esac

# 用环境变量传给 awk，避免 Key 里的 / & \ 被 sed/awk -v 当转义处理
export SENTINEL_NEW_KEY="$(printf '%s' "$KEY" | tr -d '\r\n')"
if [ -z "$SENTINEL_NEW_KEY" ]; then
  echo "Key 不能为空" >&2
  exit 2
fi

# systemd EnvironmentFile 对含空白 / # 的值要求加引号；常见 sk-xxx 不受影响
export SENTINEL_NEW_VALUE="$SENTINEL_NEW_KEY"
case "$SENTINEL_NEW_KEY" in
  *[[:space:]#]*)
    esc="${SENTINEL_NEW_KEY//\\/\\\\}"
    esc="${esc//\"/\\\"}"
    export SENTINEL_NEW_VALUE="\"$esc\""
    ;;
esac

touch "$ENV_FILE"
awk '
  BEGIN { key = ENVIRON["SENTINEL_NEW_VALUE"]; done = 0 }
  /^[[:space:]]*#?[[:space:]]*SENTINEL_LLM_KEY[[:space:]]*=/ {
    if (!done) { print "SENTINEL_LLM_KEY=" key; done = 1 }
    next
  }
  { print }
  END { if (!done) print "SENTINEL_LLM_KEY=" key }
' "$ENV_FILE" > "${ENV_FILE}.tmp"
mv "${ENV_FILE}.tmp" "$ENV_FILE"
chmod 600 "$ENV_FILE"
chown "$OWNER" "$ENV_FILE" 2>/dev/null || true

systemctl daemon-reload
systemctl restart "$SERVICE"

mask="…${SENTINEL_NEW_KEY: -4}"
echo "已写入 $ENV_FILE（$mask）并重启 $SERVICE。"
echo "刷新页面后，「系统配置 → ④ AI 引擎」会显示 Key 来源为服务器环境变量，输入框锁定。"
unset SENTINEL_NEW_KEY
