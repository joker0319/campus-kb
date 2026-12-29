"""用户与角色存储（`users` 表）。

角色三档：`admin`（管理接口）/ `editor`（默认，可创作）/ `viewer`（只读预留）。
- 首次登录自动建用户；`CAMPUS_ADMIN_EMAILS`（逗号分隔）里的邮箱登录时授予 admin。
- 角色以数据库为准：token 里的 role 只是签发时的声明，`require_role` 每次都查当前角色，
  所以管理员改角色后立即生效，不必等用户重新登录。
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select

from . import db
from .models import User

ROLES: tuple[str, ...] = ("admin", "editor", "viewer")
DEFAULT_ROLE = "editor"
ADMIN_EMAILS_ENV = "CAMPUS_ADMIN_EMAILS"


def normalize(email: str) -> str:
    return (email or "").strip().lower()


def is_valid_role(role: str) -> bool:
    return role in ROLES


def bootstrap_admin_emails() -> set[str]:
    raw = os.environ.get(ADMIN_EMAILS_ENV, "")
    return {normalize(item) for item in raw.split(",") if item.strip()}


def _to_dict(user: User) -> dict[str, Any]:
    return {
        "email": user.email,
        "role": user.role,
        "createdAt": user.created_at.isoformat() if user.created_at else "",
        "lastLoginAt": user.last_login_at.isoformat() if user.last_login_at else None,
    }


def record_login(email: str, *, url: str | None = None) -> str:
    """登录成功后建/更新用户并返回当前角色。

    `CAMPUS_ADMIN_EMAILS` 命中的邮箱每次登录都会确保是 admin；要撤销需同时移出该变量
    或用管理接口降级（下次登录仍会按环境变量恢复，文档里已说明）。
    """
    addr = normalize(email)
    now = datetime.now(timezone.utc)
    is_bootstrap_admin = addr in bootstrap_admin_emails()
    with db.session_scope(url) as session:
        user = session.get(User, addr)
        if user is None:
            role = "admin" if is_bootstrap_admin else DEFAULT_ROLE
            user = User(email=addr, role=role, created_at=now, last_login_at=now)
            session.add(user)
            return role
        user.last_login_at = now
        if is_bootstrap_admin and user.role != "admin":
            user.role = "admin"
        return user.role


def get_role(email: str, *, url: str | None = None) -> str:
    """返回用户当前角色；历史 token 用户不在表里时按默认角色补建。"""
    addr = normalize(email)
    with db.session_scope(url) as session:
        user = session.get(User, addr)
        if user is not None:
            return user.role
        session.add(User(email=addr, role=DEFAULT_ROLE))
        return DEFAULT_ROLE


def list_users(*, url: str | None = None) -> list[dict[str, Any]]:
    with db.session_scope(url) as session:
        rows = session.scalars(select(User).order_by(User.created_at, User.email)).all()
        return [_to_dict(user) for user in rows]


def set_role(
    email: str,
    role: str,
    *,
    url: str | None = None,
    create: bool = False,
) -> dict[str, Any]:
    """修改角色并返回用户记录。

    - 非法角色抛 `ValueError`；用户不存在且 `create=False` 抛 `LookupError`；
    - 不允许把最后一名 admin 降级（抛 `ValueError`）；
    - `create=True` 供运维脚本初始化/补建用户（如首个管理员）。
    """
    if not is_valid_role(role):
        raise ValueError("role 只能是 admin / editor / viewer")
    addr = normalize(email)
    now = datetime.now(timezone.utc)
    with db.session_scope(url) as session:
        user = session.get(User, addr)
        if user is None:
            if not create:
                raise LookupError("用户不存在")
            user = User(email=addr, role=role, created_at=now)
            session.add(user)
            session.flush()
            return _to_dict(user)
        if user.role == "admin" and role != "admin":
            admins = session.scalar(
                select(func.count()).select_from(User).where(User.role == "admin")
            )
            if (admins or 0) <= 1:
                raise ValueError("不能降级最后一名管理员")
        user.role = role
        session.flush()
        return _to_dict(user)
