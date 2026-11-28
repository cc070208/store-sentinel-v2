# ============================================================
# 门店经营异常哨兵 · 生产镜像
# 目标：单机可跑、非 root、数据在卷里、健康检查可探活
# ============================================================
FROM python:3.12-slim

# 时区必须是门店所在时区：基线按「经营日」切分，容器默认 UTC 会让日报晚 8 小时
ENV TZ=Asia/Singapore \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    SENTINEL_DB=/app/data/sentinel.db

WORKDIR /app

# 依赖先装，代码后拷 —— 改代码不会打掉依赖层
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 非 root 运行：容器被攻破时拿不到宿主文件
RUN useradd -m -u 10001 appuser
COPY --chown=appuser:appuser . .
RUN mkdir -p /app/data /app/uploads && chown -R appuser:appuser /app/data /app/uploads

USER appuser

EXPOSE 8501

# Streamlit 自带的健康端点，反代和冒烟测试都用它
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health',timeout=4).status==200 else 1)"

ENTRYPOINT ["/bin/sh", "/app/deploy/entrypoint.sh"]
