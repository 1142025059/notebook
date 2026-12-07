# syntax=docker/dockerfile:1
# 两阶段构建：builder 只装依赖，运行层只带 venv + 源码，镜像里不留 pip 缓存和编译残留。

# ---------- 阶段 1：装依赖 ----------
FROM python:3.13-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# 依赖装在独立 venv 里，下一步整目录复制，不污染系统 Python
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /build
# 先只拷 requirements：依赖没变时这层直接命中缓存，改代码不会重新装包
COPY requirements.txt ./
RUN pip install -r requirements.txt

# ---------- 阶段 2：运行 ----------
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    TZ=Asia/Shanghai

# 非 root 运行。data/ 属主设为 app，命名卷首次挂载时会继承这个属主，非 root 才写得进去
# slim 镜像默认没有 tzdata，不装的话 TZ 不生效，时间会差 8 小时
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system app \
    && useradd --system --gid app --home-dir /app app \
    && mkdir -p /app/data \
    && chown -R app:app /app

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY --chown=app:app app ./app
COPY --chown=app:app mcp_server ./mcp_server
COPY --chown=app:app logging.json ./

USER app

# api 用 8000，同一镜像跑 mcp 时用 8765
EXPOSE 8000 8765

# 不用 curl（slim 里没有），直接用 Python 探首页
HEALTHCHECK --interval=30s --timeout=3s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/', timeout=2)"

# 生产不要 --reload；SQLite 单写者，workers 只能 1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--log-config", "logging.json"]
