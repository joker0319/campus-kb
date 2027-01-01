"""后端分层（T2.5）：main 只做装配，路由在 api/routes/*，共享依赖在 api/deps.py，业务在 api/services/*。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI

from api import deps
from api.routes import ROUTERS, register_routes
from api.services import assistant, maintenance, metrics, queue, review

API_DIR = Path(__file__).resolve().parent.parent / "api"


def _route_paths(routes) -> list[str]:  # type: ignore[no-untyped-def]
    """展开 include_router 的懒加载包含路由，返回所有最终路径。"""
    out: list[str] = []
    for r in routes:
        path = getattr(r, "path", None)
        if path is not None:
            out.append(path)
            continue
        candidates = getattr(r, "effective_candidates", None)
        if callable(candidates):
            out.extend(ctx.path for ctx in candidates() if hasattr(ctx, "path"))
    return out


def test_main_is_assembly_only() -> None:
    src = (API_DIR / "main.py").read_text(encoding="utf-8")
    assert "@app." not in src
    assert "include_router" not in src  # 路由挂载统一交给 register_routes
    assert "register_routes(app)" in src
    assert len(src.splitlines()) < 150


def test_routes_split_by_domain() -> None:
    assert len(ROUTERS) >= 6
    route_keys = [
        (method, route.path)
        for router in ROUTERS
        for route in router.routes
        for method in getattr(route, "methods", ())
    ]
    all_paths = [path for _method, path in route_keys]
    # 同一 方法+路径 只注册一次（同路径不同方法如 GET/PUT/DELETE 文档接口属正常）
    assert len(route_keys) == len(set(route_keys))
    assert len(all_paths) >= 70
    for expected in (
        "/api/health",
        "/api/metrics",
        "/api/review",
        "/api/search",
        "/api/agent",
        "/api/agent/stream",
        "/api/agent/sessions",
        "/api/admin/kb/docs",
        "/api/admin/maintenance/policy",
        "/api/compose/stream",
        "/api/pipeline/stream",
        "/api/jobs/{job_id}",
        "/api/jobs/stats",
        "/api/runs/stats",
        "/api/style-profile",
    ):
        assert expected in all_paths


def test_register_routes_mounts_on_fresh_app() -> None:
    fresh = FastAPI()
    register_routes(fresh)
    paths = set(_route_paths(fresh.routes))
    assert "/api/health" in paths
    assert "/api/metrics" in paths
    assert "/api/agent/sessions" in paths


def test_deps_helpers() -> None:
    admin = deps.AuthUser(email="admin@example.com", role="admin")
    editor = deps.AuthUser(email="editor@example.com", role="editor")
    assert deps.owner_scope(admin) is None
    assert deps.owner_scope(editor) == "editor@example.com"
    rules, skipped = deps.get_engine()
    assert rules and isinstance(skipped, list)


def test_services_exports_expected_helpers() -> None:
    assert callable(review.to_findings)
    assert callable(review.run_review_file)
    assert callable(assistant.agent_context)
    assert callable(assistant.safe_sse_frames)
    assert callable(metrics.metrics_payload)
    assert callable(maintenance.backup_response)
    assert callable(queue.ensure_job_visible)
    policy = maintenance.maintenance_policy()
    assert isinstance(policy, dict) and policy
