#!/usr/bin/env bash
# 服务器一次性初始化（Ubuntu / Debian，root 执行）
#
#   curl -fsSL https://raw.githubusercontent.com/cc070208/store-sentinel-v2/main/deploy/linux/bootstrap-server.sh -o /tmp/bs.sh
#   sudo bash /tmp/bs.sh
#
# 做完这一步，剩下的只有三件事（脚本会打印出来）：
#   1. 编辑 .env（数据库地址、域名）
#   2. 放一份初始数据库到 data/
#   3. 配 Cloudflare Tunnel
set -euo pipefail

REPO="${REPO:-https://github.com/cc070208/store-sentinel-v2.git}"
DIR="${DIR:-/opt/sentinel-v2}"
APP_USER="${APP_USER:-sentinel}"
PY="${PY:-python3}"

say() { printf "\n\033[1m== %s ==\033[0m\n" "$*"; }
warn() { printf "\033[33m!! %s\033[0m\n" "$*"; }

[ "$(id -u)" -eq 0 ] || { echo "请用 root 执行（sudo bash $0）"; exit 1; }

say "1/7 系统依赖"
if command -v apt-get >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq git python3 python3-venv python3-pip curl sqlite3 >/dev/null
else
  warn "非 apt 系统，请自行确保 git / python3-venv / curl / sqlite3 已安装"
fi
"$PY" -c 'import sys; assert sys.version_info >= (3, 10), sys.version' \
  || { echo "需要 Python 3.10+"; exit 1; }

say "2/7 运行账号 $APP_USER"
if ! id "$APP_USER" >/dev/null 2>&1; then
  useradd -r -m -s /bin/bash "$APP_USER"
  echo "已创建 $APP_USER"
else
  echo "$APP_USER 已存在"
fi

say "3/7 拉取代码到 $DIR"
if [ ! -d "$DIR/.git" ]; then
  mkdir -p "$DIR"
  chown "$APP_USER:$APP_USER" "$DIR"
  # 私有仓库需要先放好凭据（Deploy Key 或 Token），否则这里会失败
  sudo -u "$APP_USER" git clone "$REPO" "$DIR" || {
    warn "克隆失败：私有仓库请先在 $APP_USER 账号下配置 Deploy Key"
    exit 1
  }
else
  echo "目录已存在，跳过克隆"
  sudo -u "$APP_USER" git -C "$DIR" fetch --prune origin
fi

say "4/7 Python 依赖"
cd "$DIR"
if [ ! -d .venv ]; then
  sudo -u "$APP_USER" "$PY" -m venv .venv
fi
sudo -u "$APP_USER" .venv/bin/pip install -q --upgrade pip
sudo -u "$APP_USER" .venv/bin/pip install -q -r requirements.txt
echo "依赖安装完成"

say "5/7 目录与配置"
sudo -u "$APP_USER" mkdir -p logs data
chown -R "$APP_USER:$APP_USER" "$DIR/logs" "$DIR/data"

if [ ! -f .env ]; then
  sudo -u "$APP_USER" cp .env.example .env
  warn "已生成 .env，请务必编辑： DATABASE_URL / ALLOWED_ORIGINS / SENTINEL_LLM_KEY"
fi

mkdir -p .streamlit
cp deploy/streamlit/config.toml .streamlit/config.toml
chown -R "$APP_USER:$APP_USER" "$DIR/.streamlit"
echo "Streamlit 生产配置已就位（关 CORS/XSRF、只听 127.0.0.1）"

if [ ! -f data/sentinel.db ]; then
  warn "data/sentinel.db 不存在 —— 首次部署需要从本机上传一份种子库："
  warn "  scp data/sentinel.db 用户@服务器:$DIR/data/"
fi

say "6/7 注册 systemd 服务"
for unit in sentinel-api sentinel-web; do
  sed -e "s#/opt/sentinel-v2#$DIR#g" -e "s#^User=sentinel#User=$APP_USER#" \
      -e "s#^Group=sentinel#Group=$APP_USER#" \
      "deploy/linux/$unit.service" > "/etc/systemd/system/$unit.service"
done
systemctl daemon-reload
systemctl enable --now sentinel-api sentinel-web
sleep 5
systemctl is-active sentinel-api sentinel-web

say "7/7 健康检查"
ok=0
for i in $(seq 1 30); do
  if curl -fsS -m 3 http://127.0.0.1:8000/health >/dev/null 2>&1; then ok=1; break; fi
  sleep 1
done
[ "$ok" -eq 1 ] && echo "后端 8000 正常" || { warn "后端未就绪，看日志： journalctl -u sentinel-api -n 50"; }

ok=0
for i in $(seq 1 40); do
  if curl -fsS -m 3 http://127.0.0.1:8501/_stcore/health >/dev/null 2>&1; then ok=1; break; fi
  sleep 1
done
[ "$ok" -eq 1 ] && echo "前端 8501 正常" || { warn "前端未就绪，看日志： journalctl -u sentinel-web -n 50"; }

cat <<EOF

────────────────────────────────────────
初始化完成。本机已可访问：
  前端  http://127.0.0.1:8501
  接口  http://127.0.0.1:8000/docs

还需要你做三件事：
  1. 编辑 $DIR/.env（数据库、域名、模型 Key）
  2. 确认 $DIR/data/sentinel.db 已就位（否则页面全空）
  3. 配 Cloudflare Tunnel，见 deploy/README.md 模块 3

装好隧道后再把 GitHub 的 DEPLOY_ENABLED 设为 true，
之后 push 即自动部署。
────────────────────────────────────────
EOF
