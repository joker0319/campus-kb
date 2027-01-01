"""内容助手 API 入口（T2.5 分层后的应用装配层）。

只负责：sys.path 引导、lifespan、中间件与路由注册。
- 共享依赖：`api/deps.py`（规则引擎、登录与角色、归属范围、限流）
- 业务编排：`api/services/*`（校稿、指标、维护、助手流式、任务可见性等）
- 路由模块：`api/routes/*`（按业务域拆分，`register_routes` 统一挂载）

启动（在 campus-kb/ 下）：
  uv run uvicorn api.main:app --reload --port 8000
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# checker.py 与 api/ 同级，保证 uvicorn 任意 cwd 启动都能导入
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import checker  # noqa: E402
from . import auth, db as db_store, jobs as jobs_store, telemetry  # noqa: E402
from .routes import register_routes  # noqa: E402

# 本地没配 CAMPUS_AUTH_SECRET 时，把随机密钥落进 .env：否则每次重启旧登录 token 全失效，
# 用户正用着就弹「请先登录后再使用」。生产环境由部署注入环境变量，不会触发。
auth.ensure_secret_persisted()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    telemetry.configure_logging()
    telemetry.log_event(logger, logging.INFO, "app.startup", dataDir=str(db_store.data_dir()))
    # 空库启动自动建表；已有库不动。需要版本化迁移时在 campus-kb/ 下跑 `alembic upgrade head`
    db_store.init_db()
    # 启动自恢复：上次进程中断的任务（running/pending）在后台续跑，不阻塞服务启动。
    # CAMPUS_INPROCESS_JOBS=0 时 API 进程不执行任务（含自恢复），由独立 worker 负责。
    inprocess_jobs = jobs_store.inprocess_jobs_enabled()
    if not inprocess_jobs:
        telemetry.log_event(logger, logging.INFO, "app.jobs.external")
    recover_task = None
    if inprocess_jobs and jobs_store.unfinished_jobs():
        rules, _skipped = checker.load_rules()
        recover_task = asyncio.create_task(jobs_store.recover_unfinished_jobs(rules))
    try:
        yield
    finally:
        if recover_task is not None and not recover_task.done():
            recover_task.cancel()
            with suppress(asyncio.CancelledError):
                await recover_task
        telemetry.log_event(logger, logging.INFO, "app.shutdown")


app = FastAPI(
    title="内容助手 API",
    description="RAG 知识库 + Agent 助手 → 生成可溯源公众号文章；规范校验为其中一项功能",
    version="0.2.0",
    lifespan=_lifespan,
)

# 默认放行：本地 dev（5173）与线上同源部署都要能调；allow_credentials=False。
# Docker 部署时后端不对外暴露端口，公网只能经 nginx（已加 Basic Auth 与限流）。
# 若需要收紧，设置 CAMPUS_ALLOW_ORIGINS="https://your-domain.com,http://127.0.0.1:5173"。
_allowed_origins = [
    origin.strip()
    for origin in os.environ.get("CAMPUS_ALLOW_ORIGINS", "*").split(",")
    if origin.strip()
] or ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

# 请求 ID / 访问日志 / HTTP 指标（纯 ASGI 中间件；后注册者最先执行，覆盖 CORS 预检）
app.add_middleware(telemetry.RequestContextMiddleware)

# 路由按业务域拆分在 api/routes/*，此处统一挂载
register_routes(app)
