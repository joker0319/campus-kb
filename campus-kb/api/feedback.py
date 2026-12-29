"""成稿反馈与「最终版」固化（关系库 `feedback` / `finals` 表）。

- feedback：对某篇成稿给👍/👎。一行一条反馈（`id` 主键），记下稿子元信息
  （标题、平台、文体、模式、规范命中数）与归属 `owner` 列，按归属过滤统计。
- final：把某一版保存为「最终版」。一行一个最终版，`payload` 存完整可发布内容
  （article/markdown/plain/sources 与元信息），摘要列建索引供列表查询。

安全：所有标识符（feedback id / final id / sessionId）只允许 [A-Za-z0-9_-]，
  非法 id 直接拒绝；非法 rating 抛 ValueError。
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError

from . import db, models
from .db import data_dir  # 兼容旧导入路径：feedback.data_dir

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RATING_VALUES = {"up", "down"}


def _check_id(value: str, field: str) -> str:
    if not ID_RE.fullmatch(value or ""):
        raise ValueError(f"{field} 只能包含字母、数字、下划线和连字符（1-64 位）")
    return value


def _feedback_to_dict(row: models.Feedback) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": row.id,
        "at": db.iso_utc(row.created_at),
        "rating": row.rating,
        "title": row.title,
        "platform": row.platform,
        "style": row.style,
        "mode": row.mode,
        "sessionId": row.session_id,
        "instruction": row.instruction,
        "note": row.note,
    }
    if row.owner:
        entry["owner"] = row.owner
    return entry


def record_feedback(
    rating: str,
    *,
    title: str = "",
    platform: str = "",
    style: str = "",
    mode: str = "",
    session_id: str = "",
    instruction: str = "",
    note: str = "",
    owner: str = "",
) -> dict[str, Any]:
    """写入一条成稿反馈（单事务）。rating 只能是 up / down。返回落库的那条记录。

    `owner` 为提交者邮箱（登录用户），归一化后写入 `owner` 列用于归属过滤与统计。
    """
    if rating not in RATING_VALUES:
        raise ValueError("rating 只能是 up 或 down")
    if session_id:
        _check_id(session_id, "sessionId")
    now = datetime.now(timezone.utc)
    owner_norm = db.normalize_owner(owner)
    entry: dict[str, Any] = {
        "id": f"fb-{uuid.uuid4().hex[:12]}",
        "at": now.isoformat(),
        "rating": rating,
        "title": title[:200],
        "platform": platform[:20],
        "style": style[:40],
        "mode": mode[:20],
        "sessionId": session_id[:64],
        "instruction": instruction[:200],
        "note": note[:500],
    }
    if owner_norm:
        entry["owner"] = owner_norm
    try:
        with db.session_scope() as session:
            session.add(
                models.Feedback(
                    id=entry["id"],
                    created_at=now,
                    rating=rating,
                    title=entry["title"],
                    platform=entry["platform"],
                    style=entry["style"],
                    mode=entry["mode"],
                    session_id=entry["sessionId"],
                    instruction=entry["instruction"],
                    note=entry["note"],
                    owner=owner_norm,
                )
            )
    except SQLAlchemyError:
        # 落库失败不阻断用户操作；反馈只用于统计
        pass
    return entry


def load_feedback(owner: str | None = None) -> list[dict[str, Any]]:
    """读反馈（按写入顺序）；`owner` 非空时只返回该用户的反馈与无主历史反馈。

    admin 传 None 看全部；rating 非法的脏数据跳过，不阻断接口。
    """
    stmt = select(models.Feedback).where(models.Feedback.rating.in_(tuple(RATING_VALUES)))
    if owner is not None:
        norm = owner.strip().lower()
        stmt = stmt.where(or_(models.Feedback.owner.is_(None), models.Feedback.owner == norm))
    stmt = stmt.order_by(models.Feedback.created_at, models.Feedback.id)
    with db.session_scope() as session:
        rows = session.scalars(stmt).all()
        return [_feedback_to_dict(row) for row in rows]


def summary(owner: str | None = None) -> dict[str, Any]:
    """反馈汇总：总条数、好评率、按平台/模式的拆分，供 README 或看板使用。"""
    rows = load_feedback(owner=owner)
    total = len(rows)
    up = sum(1 for r in rows if r["rating"] == "up")
    down = total - up

    def by(key: str) -> dict[str, dict[str, int]]:
        stats: dict[str, dict[str, int]] = {}
        for r in rows:
            k = str(r.get(key) or "未知")
            bucket = stats.setdefault(k, {"up": 0, "down": 0, "total": 0})
            bucket[r["rating"]] += 1
            bucket["total"] += 1
        return stats

    return {
        "total": total,
        "up": up,
        "down": down,
        "upRate": round(up / total, 3) if total else 0.0,
        "byPlatform": by("platform"),
        "byMode": by("mode"),
    }


# ---------- 最终版 ----------

def save_final(payload: dict[str, Any], *, owner: str = "") -> dict[str, Any]:
    """把一版稿子保存为最终版（事务 upsert）。返回带 id 的记录；payload 至少含 article/sources。

    最终版只存「可发布内容 + 来源」，不存对话轨迹；id 由调用方给或自动生成。
    `owner` 为保存者邮箱，归一化后写进记录与 `owner` 列。
    """
    final_id = str(payload.get("id") or f"fin-{uuid.uuid4().hex[:12]}")
    _check_id(final_id, "finalId")
    article = payload.get("article")
    if not isinstance(article, dict) or not article.get("title"):
        raise ValueError("最终版必须包含 article 且带 title")
    now = datetime.now(timezone.utc)
    owner_norm = db.normalize_owner(owner)
    record: dict[str, Any] = {
        "id": final_id,
        "at": now.isoformat(),
        "topic": str(payload.get("topic") or ""),
        "title": str(article.get("title") or ""),
        "platform": str(payload.get("platform") or "wechat"),
        "style": str(payload.get("style") or "auto"),
        "mode": str(payload.get("mode") or ""),
        "article": article,
        "markdown": str(payload.get("markdown") or ""),
        "plain": str(payload.get("plain") or ""),
        "sources": payload.get("sources") or [],
    }
    if owner_norm:
        record["owner"] = owner_norm
    with db.session_scope() as session:
        row = session.get(models.Final, final_id)
        if row is None:
            row = models.Final(id=final_id)
            session.add(row)
        row.created_at = now
        row.topic = record["topic"]
        row.title = record["title"]
        row.platform = record["platform"]
        row.style = record["style"]
        row.mode = record["mode"]
        row.owner = owner_norm
        row.payload = record
    return record


def list_finals(owner: str | None = None) -> list[dict[str, Any]]:
    """列出最终版（按保存时间倒序）；只返回摘要，正文按需读取。

    `owner` 非空时只返回该用户保存的与无主历史最终版（admin 传 None 看全部）。
    """
    stmt = select(models.Final)
    if owner is not None:
        norm = owner.strip().lower()
        stmt = stmt.where(or_(models.Final.owner.is_(None), models.Final.owner == norm))
    stmt = stmt.order_by(models.Final.created_at.desc())
    with db.session_scope() as session:
        rows = session.scalars(stmt).all()
        items: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row.payload, dict):
                continue  # 脏数据跳过，不影响其它最终版列表
            payload = row.payload
            items.append(
                {
                    "id": row.id,
                    "at": str(payload.get("at") or db.iso_utc(row.created_at)),
                    "topic": row.topic,
                    "title": row.title,
                    "platform": row.platform,
                    "style": row.style,
                    "mode": row.mode,
                }
            )
        return items


def get_final(final_id: str, owner: str | None = None) -> dict[str, Any] | None:
    """读取最终版全文；非法 id、不存在或不属于 `owner` 返回 None（接口层转 404）。"""
    if not ID_RE.fullmatch(final_id or ""):
        return None
    with db.session_scope() as session:
        row = session.get(models.Final, final_id)
        if row is None or not isinstance(row.payload, dict):
            return None
        if owner is not None:
            norm = owner.strip().lower()
            if row.owner not in (None, norm):
                return None
        data = dict(row.payload)
        if row.owner:
            data["owner"] = row.owner
        return data
