#!/usr/bin/env bash
# ============================================================================
# Sentinel v2 —— 阿里云 ECS 公网 IP 直连部署（Ubuntu 22.04 / Debian，root 执行）
#
# 与 bootstrap-server.sh 的区别：
#   1. 不依赖 git clone（私有仓库在新机器上没凭据），代码用 tar 包上传后铺到 $DIR
#   2. 末尾用 Nginx + Basic Auth 把 127.0.0.1:8501 暴露到公网 $WEB_PORT
#      （原设计走 Cloudflare Tunnel，隧道不通时用这条路）
#   3. 自动把 .env 里的 TRUST_CLOUDFLARE_ACCESS 置 false —— 没有 CF 注入身份头，
#      留 true 会导致全站 403
#
# 用法（Windows 上传后先去掉 CRLF）：
#   scp sentinel-v2.tar.gz root@IP:/tmp/
#   scp deploy/linux/ecs-up.sh root@IP:/tmp/
#   ssh root@IP
#   sed -i 's/\r$//' /tmp/ecs-up.sh && bash /tmp/ecs-up.sh
#
# 可覆盖的变量：
#   DIR=/opt/sentinel-v2  WEB_PORT=8080  AUTH_USER=sentinel  AUTH_PASS=xxx
#   PKG=/tmp/sentinel-v2.tar.gz （tar 包路径，已解压到 $DIR 时忽略）
# ============================================================================
set -euo pipefail

DIR="${DIR:-/opt/sentinel-v2}"
APP_USER="${APP_USER:-sentinel}"
WEB_PORT="${WEB_PORT:-8080}"
AUTH_USER="${AUTH_USER:-sentinel}"
AUTH_PASS="${AUTH_PASS:-}"
# 包名自动探测：优先用显式 PKG，否则在 /tmp 里找 sentinel*.tar.gz
if [ -z "${PKG:-}" ]; then
  for c in /tmp/sentinel-v2-deploy.tar.gz /tmp/sentinel-v2.tar.gz /tmp/sentinel*.tar.gz; do
    [ -f "$c" ] && { PKG="$c"; break; }
  done
  PKG="${PKG:-/tmp/sentinel-v2.tar.gz}"
fi
PY="${PY:-python3}"
PIP_INDEX="${PIP_INDEX:-https://mirrors.aliyun.com/pypi/simple/}"

say()  { printf "\n\033[1m== %s ==\033[0m\n" "$*"; }
warn() { printf "\033[33m!! %s\033[0m\n" "$*"; }
die()  { printf "\033[31mxx %s\033[0m\n" "$*"; exit 1; }

[ "$(id -u)" -eq 0 ] || die "请用 root 执行：sudo bash $0"

# ---------------------------------------------------------------- 1 系统依赖
say "1/9 系统依赖（python3 / venv / nginx / htpasswd）"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq git python3 python3-venv python3-pip curl sqlite3 \
    nginx apache2-utils tar >/dev/null
"$PY" -c 'import sys; assert sys.version_info >= (3, 10), sys.version' \
  || die "需要 Python 3.10+（Ubuntu 22.04 自带 3.10，符合）"
echo "OK  $(python3 -V)"

# ---------------------------------------------------------------- 2 运行账号
say "2/9 运行账号 $APP_USER"
if ! id "$APP_USER" >/dev/null 2>&1; then
  useradd -r -m -s /bin/bash "$APP_USER"
  echo "已创建 $APP_USER"
else
  echo "$APP_USER 已存在"
fi

# ---------------------------------------------------------------- 3 代码就位
say "3/9 代码铺到 $DIR"
if [ ! -f "$DIR/backend/main.py" ]; then
  [ -f "$PKG" ] || die "既没有 $DIR/backend/main.py，也找不到 tar 包 $PKG —— 先把代码传上来"
  mkdir -p "$DIR"
  tar -xzf "$PKG" -C "$DIR" --strip-components=1
  echo "已从 $PKG 解压"
else
  echo "代码已在 $DIR，跳过解压"
fi
chown -R "$APP_USER:$APP_USER" "$DIR"

# ---------------------------------------------------------------- 4 依赖
say "4/9 Python 依赖（阿里云内网镜像）"
cd "$DIR"
if [ ! -d .venv ]; then
  sudo -u "$APP_USER" "$PY" -m venv .venv
fi
sudo -u "$APP_USER" .venv/bin/pip install -q --upgrade pip -i "$PIP_INDEX"
sudo -u "$APP_USER" .venv/bin/pip install -q -r requirements.txt -i "$PIP_INDEX"
echo "依赖安装完成"

# ---------------------------------------------------------------- 5 目录/配置
say "5/9 目录、.env、Streamlit 生产配置"
sudo -u "$APP_USER" mkdir -p logs data
chown -R "$APP_USER:$APP_USER" "$DIR/logs" "$DIR/data"

# 公网 IP：优先元数据服务，失败回退出口 IP
PUBIP="$(curl -fsS -m 3 http://100.100.100.200/latest/meta-data/eipv4 2>/dev/null || true)"
[ -n "${PUBIP:-}" ] || PUBIP="$(curl -fsS -m 5 https://api.ipify.org 2>/dev/null || true)"
[ -n "${PUBIP:-}" ] || PUBIP="127.0.0.1"
echo "公网 IP：$PUBIP"

if [ ! -f .env ]; then
  sudo -u "$APP_USER" cp .env.example .env
  echo "已从 .env.example 生成 .env"
fi
# 幂等修正关键项：身份信任、跨域、数据库路径
sed -i -E "s#^TRUST_CLOUDFLARE_ACCESS=.*#TRUST_CLOUDFLARE_ACCESS=false#" .env
sed -i -E "s#^ALLOWED_ORIGINS=.*#ALLOWED_ORIGINS=http://${PUBIP}:${WEB_PORT},http://127.0.0.1:8501,http://localhost:8501#" .env
grep -q '^DATABASE_URL=' .env || echo 'DATABASE_URL=sqlite:///./data/sentinel.db' >> .env
chown "$APP_USER:$APP_USER" .env

mkdir -p .streamlit
cp -f deploy/streamlit/config.toml .streamlit/config.toml
chown -R "$APP_USER:$APP_USER" "$DIR/.streamlit"

if [ ! -f data/sentinel.db ]; then
  warn "data/sentinel.db 不存在 —— 页面会全空，务必从本机传种子库："
  warn "  scp data/sentinel.db root@${PUBIP}:${DIR}/data/ && chown ${APP_USER}: ${DIR}/data/sentinel.db"
fi

# ---------------------------------------------------------------- 6 systemd
say "6/9 注册 systemd 双单元"
for unit in sentinel-api sentinel-web; do
  sed -e "s#/opt/sentinel-v2#$DIR#g" \
      -e "s#^User=sentinel#User=$APP_USER#" \
      -e "s#^Group=sentinel#Group=$APP_USER#" \
      "deploy/linux/$unit.service" > "/etc/systemd/system/$unit.service"
done
systemctl daemon-reload
systemctl enable --now sentinel-api sentinel-web >/dev/null 2>&1
sleep 5
systemctl is-active sentinel-api sentinel-web || warn "有单元未 active，看 journalctl -u sentinel-api -n 50"

# ---------------------------------------------------------------- 7 Nginx
say "7/9 Nginx 反代 $WEB_PORT -> 127.0.0.1:8501（含 Basic Auth）"
if [ -z "$AUTH_PASS" ]; then
  AUTH_PASS="$(openssl rand -hex 4 2>/dev/null || date +%s | tail -c 6)"
fi
htpasswd -bc /etc/nginx/.sentinel.htpasswd "$AUTH_USER" "$AUTH_PASS" >/dev/null 2>&1
chmod 640 /etc/nginx/.sentinel.htpasswd
chown root:www-data /etc/nginx/.sentinel.htpasswd

cat > /etc/nginx/sites-available/sentinel <<NGINX
server {
    listen ${WEB_PORT};
    server_name _;
    client_max_body_size 64m;

    auth_basic "Sentinel";
    auth_basic_user_file /etc/nginx/.sentinel.htpasswd;

    location / {
        proxy_pass http://127.0.0.1:8501;
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        proxy_buffering off;
    }

    # Streamlit 的 WebSocket 通道，超时必须放宽，否则页面一直 "Connecting"
    location /_stcore/stream {
        proxy_pass http://127.0.0.1:8501/_stcore/stream;
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host \$host;
        proxy_read_timeout 3600s;
        proxy_buffering off;
    }
}
NGINX

ln -sf /etc/nginx/sites-available/sentinel /etc/nginx/sites-enabled/sentinel
nginx -t >/dev/null 2>&1 || die "nginx 配置校验失败，跑 nginx -t 看详情"
systemctl reload nginx
echo "Nginx 已生效"

# ---------------------------------------------------------------- 8 防火墙
say "8/9 防火墙"
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
  ufw allow "${WEB_PORT}/tcp" >/dev/null
  ufw allow 22/tcp >/dev/null
  echo "ufw 已放行 ${WEB_PORT}/tcp 与 22/tcp"
else
  echo "本机 ufw 未启用，无需处理（阿里云走安全组）"
fi
warn "阿里云控制台安全组务必手动放行：入方向 TCP ${WEB_PORT}（8000 不要开）"

# ---------------------------------------------------------------- 9 健康检查
say "9/9 健康检查"
ok=0
for i in $(seq 1 30); do
  curl -fsS -m 3 http://127.0.0.1:8000/health >/dev/null 2>&1 && { ok=1; break; }
  sleep 1
done
[ "$ok" -eq 1 ] && echo "后端 127.0.0.1:8000 正常" || warn "后端未就绪：journalctl -u sentinel-api -n 50"

ok=0
for i in $(seq 1 40); do
  curl -fsS -m 3 http://127.0.0.1:8501/_stcore/health >/dev/null 2>&1 && { ok=1; break; }
  sleep 1
done
[ "$ok" -eq 1 ] && echo "前端 127.0.0.1:8501 正常" || warn "前端未就绪：journalctl -u sentinel-web -n 50"

ok=0
curl -fsS -m 5 -u "${AUTH_USER}:${AUTH_PASS}" "http://127.0.0.1:${WEB_PORT}/_stcore/health" >/dev/null 2>&1 && ok=1
[ "$ok" -eq 1 ] && echo "Nginx ${WEB_PORT} 带认证可通" || warn "Nginx 层未通，检查 nginx -t 与 auth_basic_user_file 权限"

cat <<EOF

────────────────────────────────────────
部署完成。对外访问：

  http://${PUBIP}:${WEB_PORT}
  账号 ${AUTH_USER}
  口令 ${AUTH_PASS}          ← 记下来，脚本不落盘

服务管理：
  systemctl status sentinel-api sentinel-web
  journalctl -u sentinel-web -n 80 --no-pager
  bash ${DIR}/deploy/linux/restart.sh

排查顺序（页面白屏 / 一直 Connecting）：
  1. 安全组是否放行 ${WEB_PORT}（最常见的坑）
  2. nginx -t && systemctl reload nginx
  3. 临时注释掉 auth_basic 两行，排除口令问题
  4. curl -I http://127.0.0.1:8501/_stcore/health 看 Streamlit 本身
────────────────────────────────────────
EOF
