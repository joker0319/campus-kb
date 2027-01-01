# 后端：规则引擎 + FastAPI + RAG。语料不进镜像，运行时按数据卷挂载。
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS builder

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_HTTP_TIMEOUT=180 \
    UV_HTTP_RETRIES=5

COPY campus-kb/pyproject.toml campus-kb/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

FROM python:3.12-slim-bookworm

# OCI 标签：发布流水线通过 build-arg 注入版本与提交号（本地构建可用默认值）
ARG VERSION=dev
ARG REVISION=unknown
LABEL org.opencontainers.image.title="campus-kb-api" \
      org.opencontainers.image.description="校园知识库后端：FastAPI + 规则引擎 + RAG" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.source="https://github.com/joker0319/campus-kb"

# onnxruntime（本地语义检索）需要 libgomp1；HTTPS 调模型需要 CA 证书
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY campus-kb/checker.py campus-kb/authority.json ./
COPY campus-kb/rules ./rules
COPY campus-kb/api ./api
# 迁移脚本进镜像：升级旧库可在容器内执行 `docker compose run --rm api alembic upgrade head`
COPY campus-kb/alembic.ini ./
COPY campus-kb/alembic ./alembic

RUN useradd --system --create-home --uid 10001 appuser \
    && mkdir -p /app/corpus/text /app/corpus/.index /app/corpus/images /app/data \
    && mkdir -p /home/appuser/.cache/huggingface \
    && chown -R appuser:appuser /app/corpus /app/data /home/appuser

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CAMPUS_CORPUS_DIR=/app/corpus/text \
    CAMPUS_INDEX_DIR=/app/corpus/.index

USER appuser
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2)"

# SSE 是 async 单 worker 即可；多 worker 会把向量模型重复加载进内存
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
