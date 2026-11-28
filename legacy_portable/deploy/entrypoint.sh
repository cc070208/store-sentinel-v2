#!/bin/sh
# 容器入口：先做启动自检，再拉起 Streamlit。
# 自检失败不退出（页面里会显示横幅提示），否则一个 schema 小问题就整站宕机。
set -e

mkdir -p /app/data /app/uploads

if [ "${SKIP_DB_INIT:-0}" != "1" ]; then
  echo "[entrypoint] 初始化数据库 ${SENTINEL_DB}"
  python - <<'PY' || echo "[entrypoint] 建库失败，继续启动（页面内会提示）"
import sentinel_db, sys
info = sentinel_db.init_db()
print("[entrypoint]", info)
sys.exit(0 if info["ok"] else 1)
PY
fi

echo "[entrypoint] 启动 Streamlit :8501"
exec python -m streamlit run app.py \
  --server.address=0.0.0.0 \
  --server.port=8501 \
  --server.headless=true \
  --browser.gatherUsageStats=false
