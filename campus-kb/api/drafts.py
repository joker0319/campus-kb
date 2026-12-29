"""按用户（登录邮箱）持久化草稿箱：换设备 / 清缓存 / 换浏览器都能接着改稿。

设计取舍：
- 关系库 `drafts` 表：主键 `(owner_key, id)`，`owner_key` 是邮箱 sha256 前 32 位
  （兼容旧数据、路径无关），`owner` 列存归一化邮箱便于审计与归属查询。
- 沿用「整份列表一次读写」语义：save_drafts 在一个事务里删除旧行、按顺序写入新行
  （`position` 列保留前端列表顺序），每人最多 MAX_DRAFTS 篇。
- 任一条草稿非法直接抛 ValueError（接口转 400），事务不会改动已有数据。
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, select

from . import db, models

MAX_DRAFTS = 5
DRAFT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def owner_key(email: str) -> str:
    return hashlib.sha256((email or "").strip().lower().encode("utf-8")).hexdigest()[:32]


def _clean_items(drafts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for d in drafts:
        if not isinstance(d, dict):
            raise ValueError("草稿格式不正确")
        draft_id = str(d.get("id") or "")
        if not DRAFT_ID_RE.fullmatch(draft_id):
            raise ValueError("草稿 id 只能包含字母、数字、下划线和连字符（1-64 位）")
        if not isinstance(d.get("result"), dict) or not d["result"]:
            raise ValueError("草稿缺少成稿内容")
        cleaned.append(
            {
                "id": draft_id,
                "at": int(d.get("at") or 0),
                "topic": str(d.get("topic") or ""),
                "result": d["result"],
            }
        )
    return cleaned[:MAX_DRAFTS]


def _read_items(session: Any, key: str) -> list[dict[str, Any]]:
    # 按列查询（不把旧行加载进 identity map），以便同一事务内删旧插新同主键
    rows = session.execute(
        select(models.Draft.id, models.Draft.at, models.Draft.topic, models.Draft.result)
        .where(models.Draft.owner_key == key)
        .order_by(models.Draft.position, models.Draft.at.desc(), models.Draft.id)
    ).all()
    return [
        {"id": row.id, "at": int(row.at or 0), "topic": str(row.topic or ""), "result": row.result}
        for row in rows
    ]


def _insert_items(
    session: Any,
    email: str,
    key: str,
    items: list[dict[str, Any]],
    now: datetime,
) -> None:
    owner = db.normalize_owner(email)
    for position, item in enumerate(items):
        session.add(
            models.Draft(
                owner_key=key,
                id=item["id"],
                position=position,
                at=item["at"],
                topic=item["topic"],
                result=item["result"],
                owner=owner,
                updated_at=now,
            )
        )


def load_drafts(email: str) -> list[dict[str, Any]]:
    """读取该用户的草稿列表（按保存顺序，最新在前）；无记录返回空列表。"""
    key = owner_key(email)
    with db.session_scope() as session:
        return _read_items(session, key)


def save_drafts(email: str, drafts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """整份覆盖该用户的草稿列表（单事务删除+重建，最多 MAX_DRAFTS 篇）。

    每条草稿至少要有 id / result；非法 id 直接抛 ValueError 由接口层转 400。
    """
    cleaned = _clean_items(drafts)
    key = owner_key(email)
    now = datetime.now(timezone.utc)
    with db.session_scope() as session:
        session.execute(delete(models.Draft).where(models.Draft.owner_key == key))
        _insert_items(session, email, key, cleaned, now)
    return cleaned


def delete_draft(email: str, draft_id: str) -> list[dict[str, Any]]:
    """删除一篇草稿并返回剩余列表（不存在也不报错，幂等）；单事务完成。"""
    if not DRAFT_ID_RE.fullmatch(draft_id or ""):
        raise ValueError("草稿 id 只能包含字母、数字、下划线和连字符（1-64 位）")
    key = owner_key(email)
    now = datetime.now(timezone.utc)
    with db.session_scope() as session:
        remaining = [d for d in _read_items(session, key) if d["id"] != draft_id]
        session.execute(delete(models.Draft).where(models.Draft.owner_key == key))
        _insert_items(session, email, key, remaining, now)
    return remaining
