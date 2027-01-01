"""FastAPI 共享依赖（T2.5 分层：原 `api/main.py` 顶部依赖集中在此）。

- 规则引擎依赖：`get_engine` / `EngineDep`
- 登录与角色：`require_user` / `UserDep` / `AuthUser` / `AuthUserDep` /
  `require_role` / `AdminDep` / `EditorDep`
- 指标端点鉴权：`require_metrics`
- 归属范围与会话归属校验：`owner_scope` / `session_guard`
- 接口级限流：`enforce_rate_limit`（按 IP）、`enforce_user_quota`（按登录用户配额）
"""

from __future__ import annotations

import hmac
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request

# checker.py 与 api/ 同级：保证单独导入本模块（不经 main）也能找到 checker
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import checker  # noqa: E402
from . import auth, memory, ratelimit, users as users_store  # noqa: E402


def get_engine() -> tuple[list[dict[str, Any]], list[str]]:
    """规则集启动后不变；FastAPI 依赖默认按调用缓存（lru_cache 语义）。"""
    return checker.load_rules()


EngineDep = Annotated[tuple[list[dict[str, Any]], list[str]], Depends(get_engine)]


def _bearer(request: Request) -> str | None:
    """从 Authorization: Bearer <token> 取 token；缺失或格式不对返回 None。"""
    raw = request.headers.get("authorization", "")
    prefix = "bearer "
    if raw[: len(prefix)].lower() != prefix:
        return None
    return raw[len(prefix) :].strip() or None


def require_user(request: Request) -> str:
    """成稿/Agent 接口的登录校验：返回登录邮箱，未登录 401。"""
    email = auth.token_email(_bearer(request) or "")
    if not email:
        raise HTTPException(status_code=401, detail="请先登录后再使用")
    return email


UserDep = Annotated[str, Depends(require_user)]


@dataclass(frozen=True)
class AuthUser:
    """已登录用户 + 当前角色（角色以 users 表为准，不信任 token 里的旧声明）。"""

    email: str
    role: str


def current_user(request: Request) -> AuthUser:
    email = require_user(request)
    return AuthUser(email=email, role=users_store.get_role(email))


AuthUserDep = Annotated[AuthUser, Depends(current_user)]


def require_role(*allowed: str) -> Callable[[Request], AuthUser]:
    """角色依赖工厂：未登录 401；已登录但角色不在允许集合返回 403。"""
    allowed_set = frozenset(allowed)

    def dependency(request: Request) -> AuthUser:
        user = current_user(request)
        if user.role not in allowed_set:
            raise HTTPException(status_code=403, detail="当前角色无权访问该接口")
        return user

    return dependency


AdminDep = Annotated[AuthUser, Depends(require_role("admin"))]
EditorDep = Annotated[AuthUser, Depends(require_role("admin", "editor"))]


def require_metrics(request: Request) -> None:
    """指标端点鉴权：配置 CAMPUS_METRICS_TOKEN 时只认令牌；未配置时要求 admin 登录。"""
    token = os.environ.get("CAMPUS_METRICS_TOKEN", "").strip()
    if token:
        provided = request.headers.get("x-metrics-token", "").strip()
        auth_header = request.headers.get("authorization", "")
        if not provided and auth_header[:7].lower() == "bearer ":
            provided = auth_header[7:].strip()
        if provided and hmac.compare_digest(provided.encode("utf-8"), token.encode("utf-8")):
            return
        raise HTTPException(status_code=401, detail="指标访问令牌无效")
    user = current_user(request)
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="当前角色无权访问该接口")


def owner_scope(user: AuthUser) -> str | None:
    """归属过滤范围：admin 看全部（None）；其余用户只看自己与无主历史记录。"""
    return None if user.role == "admin" else user.email


def session_guard(session_id: str, user: AuthUser) -> None:
    """会话归属校验：属于他人返回 403；无主历史会话允许访问（写入时认领）。"""
    if user.role == "admin":
        return
    owner = memory.owner_of(session_id)
    if owner is not None and owner != user.email:
        raise HTTPException(status_code=403, detail="无权访问该会话")


def enforce_rate_limit(request: Request, bucket: str) -> None:
    """接口级滑动窗口限流（按客户端 IP）；超限抛 429 并带 Retry-After。"""
    retry_after = ratelimit.hit(bucket, ratelimit.client_ip(request))
    if retry_after is not None:
        seconds = int(retry_after)
        raise HTTPException(
            status_code=429,
            detail=f"请求过于频繁，请 {seconds} 秒后再试",
            headers={"Retry-After": str(seconds)},
        )


def enforce_user_quota(user: AuthUser, bucket: str) -> None:
    """按登录用户的配额限流（T3.2）；配额用尽抛 429 并带 Retry-After。

    bucket 取 `ratelimit._QUOTA_RULES` 的键：`compose` / `agent` / `jobs`。
    """
    retry_after = ratelimit.hit_user_quota(bucket, user.email)
    if retry_after is not None:
        seconds = int(retry_after)
        raise HTTPException(
            status_code=429,
            detail=f"调用配额已用尽，请 {seconds} 秒后再试",
            headers={"Retry-After": str(seconds)},
        )
