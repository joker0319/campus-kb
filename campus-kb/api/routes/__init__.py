"""路由包（T2.5 分层）：按业务域拆分 FastAPI 路由，由 register_routes(app) 统一挂载。"""

from __future__ import annotations

from fastapi import FastAPI

from . import admin, agent, auth, content, health, resources, review

ROUTERS = (
    health.router,
    auth.router,
    admin.router,
    review.router,
    agent.router,
    content.router,
    resources.router,
)


def register_routes(app: FastAPI) -> None:
    for router in ROUTERS:
        app.include_router(router)
