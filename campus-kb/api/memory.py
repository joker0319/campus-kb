"""对话记忆持久化：按 sessionId 把 user/assistant 轮次写入关系库 `sessions` 表。

前端刷新后仍能接着聊，后端在 Agent 请求时自动加载、回答后自动追加，
避免每次都把完整历史塞在请求体里来回传。

- 存储：`sessions` 表（owner / turns JSON / brief / updated_at），迁移自旧
  `data/sessions/<sessionId>.json`；`sessionId` 只允许 [A-Za-z0-9_-]{1,64}
- 事务：append 在单个事务里「读-改-写」并 `with_for_update()` 锁行，
  并发写同一会话不会丢轮次；异常整体回滚
- 限长：最多 MAX_TURNS 轮，超出丢弃最早的轮次并压成 brief（上限 MAX_BRIEF_CHARS 字）
- 只存问答文本，不存工具轨迹；前端 UI 状态由浏览器自行恢复
- 跨轮续稿草稿单独存 `session_drafts` 表（旧 `data/drafts/<sessionId>.json`）：
  下一轮说「接着改第二段」时，revise_draft / recommend_figures / export_article
  能把它读回来。只存最近一份草稿，会话清理时一并删除。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from . import db, models

MAX_TURNS = 12
KEEP_RECENT_TURNS = 6
MAX_BRIEF_CHARS = 600
TITLE_MAX_CHARS = 80
AUTO_TITLE_CHARS = 30
DEFAULT_TITLE = "未命名会话"
SEARCH_TEXT_MAX_CHARS = 8000
_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CITATION = re.compile(r"\[A\d+\]")


def _validate_session_id(session_id: str) -> str:
    if not _SESSION_ID.fullmatch(session_id or ""):
        raise ValueError("sessionId 只能包含字母、数字、下划线和连字符（1-64 位）")
    return session_id


def _clean_turns(turns: Any) -> list[dict[str, str]]:
    if not isinstance(turns, list):
        return []
    return [
        {"role": t["role"], "content": t["content"]}
        for t in turns
        if isinstance(t, dict)
        and t.get("role") in ("user", "assistant")
        and isinstance(t.get("content"), str)
    ]


def derive_title(text: str) -> str:
    """从首句提问生成默认标题：去掉 markdown 记号/引用与换行，超长截断。"""
    clean = _CITATION.sub("", text or "")
    clean = re.sub(r"^[#>*\-\s]+", "", clean, flags=re.M)
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        return ""
    if len(clean) > AUTO_TITLE_CHARS:
        clean = clean[:AUTO_TITLE_CHARS].rstrip("，、；：,;: ") + "…"
    return clean


def _first_user_text(turns: list[dict[str, str]]) -> str:
    for turn in turns:
        if turn.get("role") == "user" and turn.get("content"):
            return turn["content"]
    return ""


def _title_of(row: models.ChatSession) -> str:
    title = (row.title or "").strip()
    if title:
        return title
    return derive_title(_first_user_text(_clean_turns(row.turns))) or DEFAULT_TITLE


def _preview_of(turns: list[dict[str, str]]) -> str:
    """列表摘要：优先最后一条助手回答，没有则用最后一条内容。"""
    for turn in reversed(turns):
        if turn.get("role") == "assistant" and turn.get("content"):
            text = re.sub(r"\s+", " ", _CITATION.sub("", turn["content"])).strip()
            return text if len(text) <= 80 else text[:79].rstrip() + "…"
    text = re.sub(r"\s+", " ", turns[-1]["content"]).strip() if turns else ""
    return text if len(text) <= 80 else text[:79].rstrip() + "…"


def _summary(row: models.ChatSession) -> dict[str, Any]:
    turns = _clean_turns(row.turns)
    return {
        "id": row.id,
        "title": _title_of(row),
        "owner": row.owner,
        "turns": sum(1 for t in turns if t.get("role") == "user"),
        "preview": _preview_of(turns),
        "updatedAt": db.iso_utc(row.updated_at),
    }


def _detail(row: models.ChatSession) -> dict[str, Any]:
    return {
        "id": row.id,
        "title": _title_of(row),
        "owner": row.owner,
        "turns": _clean_turns(row.turns),
        "brief": row.brief if isinstance(row.brief, str) else "",
        "updatedAt": db.iso_utc(row.updated_at),
    }


def _build_search_text(turns: list[dict[str, str]], brief: str) -> str:
    """会话检索文本：轮次正文 + 摘要 brief，截断到上限（查询时在 SQL 层 LIKE）。"""
    parts = [t["content"] for t in turns if t.get("content")]
    if brief:
        parts.append(brief)
    return "\n".join(parts)[:SEARCH_TEXT_MAX_CHARS]


def _like_pattern(query: str) -> str:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def list_sessions(
    *, owner: str | None = None, query: str = "", limit: int = 50, offset: int = 0
) -> dict[str, Any]:
    """会话列表（按更新时间倒序）。

    `owner` 为登录邮箱时只返回本人与无主历史会话；`None`（admin）看全部。
    `query` 在 SQL 层按 id / title / brief / turns 文本模糊匹配（过滤下推，不拉全表）。
    """
    owner_norm = db.normalize_owner(owner) if owner is not None else None
    conds: list[Any] = []
    if owner is not None:
        conds.append(
            or_(models.ChatSession.owner == owner_norm, models.ChatSession.owner.is_(None))
        )
    text = (query or "").strip()
    if text:
        like = _like_pattern(text)
        conds.append(
            or_(
                models.ChatSession.id.ilike(like, escape="\\"),
                models.ChatSession.title.ilike(like, escape="\\"),
                models.ChatSession.brief.ilike(like, escape="\\"),
                models.ChatSession.search_text.ilike(like, escape="\\"),
            )
        )
    take = max(1, min(int(limit), 200))
    skip = max(0, int(offset))
    with db.session_scope() as session:
        count_stmt = select(func.count()).select_from(models.ChatSession)
        if conds:
            count_stmt = count_stmt.where(*conds)
        total = int(session.scalar(count_stmt) or 0)
        stmt = select(models.ChatSession)
        if conds:
            stmt = stmt.where(*conds)
        stmt = (
            stmt.order_by(models.ChatSession.updated_at.desc(), models.ChatSession.id)
            .limit(take)
            .offset(skip)
        )
        rows = session.scalars(stmt).all()
        return {"total": total, "items": [_summary(row) for row in rows]}


def get_session(session_id: str) -> dict[str, Any] | None:
    """会话详情（含最近窗口内的完整问答与摘要 brief）；不存在/非法 id 返回 None。"""
    if not _SESSION_ID.fullmatch(session_id or ""):
        return None
    with db.session_scope() as session:
        row = session.get(models.ChatSession, session_id)
        return _detail(row) if row is not None else None


def rename_session(session_id: str, title: str) -> dict[str, Any] | None:
    """修改会话标题（去掉首尾空白与多余空格，最多 TITLE_MAX_CHARS 字）；不存在返回 None。"""
    sid = _validate_session_id(session_id)
    clean = re.sub(r"\s+", " ", (title or "").strip())
    if not clean:
        raise ValueError("会话标题不能为空")
    if len(clean) > TITLE_MAX_CHARS:
        raise ValueError(f"会话标题最多 {TITLE_MAX_CHARS} 个字")
    with db.session_scope() as session:
        row = session.get(models.ChatSession, sid, with_for_update=True)
        if row is None:
            return None
        row.title = clean
        session.flush()
        return _detail(row)


def _load_raw(session_id: str) -> dict[str, Any]:
    """读原始结构：{turns, brief, owner}；非法 id 或不存在时返回空结构，不阻断问答。"""
    empty: dict[str, Any] = {"turns": [], "brief": "", "owner": None}
    if not _SESSION_ID.fullmatch(session_id or ""):
        return empty
    with db.session_scope() as session:
        row = session.get(models.ChatSession, session_id)
        if row is None:
            return empty
        return {
            "turns": _clean_turns(row.turns),
            "brief": row.brief if isinstance(row.brief, str) else "",
            "owner": row.owner,
        }


def owner_of(session_id: str) -> str | None:
    """会话归属邮箱；无记录/非法 id 均返回 None（历史无主会话）。"""
    return _load_raw(session_id)["owner"]


def load(session_id: str) -> list[dict[str, str]]:
    """读取会话历史；不存在或非法 id 时返回空，不阻断问答。"""
    return _load_raw(session_id)["turns"][-MAX_TURNS * 2:]


def _key_sentence(text: str, limit: int) -> str:
    """抽取式摘要：去掉引用标与排版噪声，取第一句，截断到 limit 字。"""
    text = _CITATION.sub("", text or "")
    text = re.sub(r"^[#>*\-\s]+", "", text, flags=re.M)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""
    for mark in ("。", "！", "？", "!", "?", "\n"):
        idx = text.find(mark)
        if 0 <= idx < limit:
            text = text[: idx + 1]
            break
    if len(text) > limit:
        text = text[: limit - 1].rstrip("，、；：,;: ") + "…"
    return text


def _summarize_turns(turns: list[dict[str, str]]) -> list[str]:
    """把成对轮次压成短行：问：…｜答：…；单独一轮也保留。"""
    lines: list[str] = []
    i = 0
    while i < len(turns):
        cur = turns[i]
        nxt = turns[i + 1] if i + 1 < len(turns) else None
        if cur["role"] == "user" and nxt is not None and nxt["role"] == "assistant":
            q = _key_sentence(cur["content"], 40)
            a = _key_sentence(nxt["content"], 60)
            if q or a:
                lines.append(f"- 问：{q}｜答：{a}")
            i += 2
            continue
        content = _key_sentence(cur["content"], 60)
        if content:
            who = "用户" if cur["role"] == "user" else "助手"
            lines.append(f"- {who}：{content}")
        i += 1
    return lines


def merge_brief(
    previous: str,
    turns: list[dict[str, str]],
    *,
    budget: int | None = None,
) -> str:
    """把 turns 摘要并入旧 brief，并从最早的行开始丢弃，总字数不超过 budget。

    保留最近的信息优先：预算不够时先丢老摘要里更早的行，再丢新摘要里更早的行。
    """
    limit = MAX_BRIEF_CHARS if budget is None else max(0, budget)
    if limit == 0:
        return ""
    lines = [line.strip() for line in (previous or "").splitlines() if line.strip()]
    lines.extend(_summarize_turns(turns))
    while len(lines) > 1 and sum(len(line) + 1 for line in lines) > limit:
        lines.pop(0)
    out = "\n".join(lines)
    if len(out) > limit:
        out = out[-limit:]
        # 截断后尽量从完整行开始，避免半行
        if "\n" in out:
            out = out.split("\n", 1)[1]
    return out


def context(session_id: str) -> dict[str, Any]:
    """给 Agent 的受限上下文：早前摘要 brief + 最近 KEEP_RECENT_TURNS 轮原文。

    落库窗口（MAX_TURNS 轮）里比最近窗口更早的轮次，在这里临时压进 brief，
    所以每轮 prompt 永远只有「一份受限 brief + 最近几轮原文」。
    """
    raw = _load_raw(session_id)
    turns = raw["turns"]
    brief = raw["brief"]
    keep = KEEP_RECENT_TURNS * 2
    if len(turns) > keep:
        brief = merge_brief(brief, turns[:-keep])
        turns = turns[-keep:]
    return {"brief": brief, "turns": turns}


def append(session_id: str, question: str, answer: str, *, owner: str | None = None) -> None:
    """追加一轮问答（单事务）；超出窗口的旧轮次压进 brief。

    `owner` 是登录邮箱：新会话首次写入时记下归属；已有归属的会话保留原 owner，
    不会因为 admin 代管或其他调用被改掉。不传 owner 时保持旧行为（历史/内部调用）。
    """
    if not answer.strip():
        return
    sid = _validate_session_id(session_id)
    owner_norm = db.normalize_owner(owner)
    now = datetime.now(timezone.utc)
    for attempt in range(2):
        try:
            with db.session_scope() as session:
                row = session.get(models.ChatSession, sid, with_for_update=True)
                if row is None:
                    turns: list[dict[str, str]] = []
                    brief = ""
                    existing_owner: str | None = None
                else:
                    turns = _clean_turns(row.turns)
                    brief = row.brief if isinstance(row.brief, str) else ""
                    existing_owner = row.owner
                turns = turns + [
                    {"role": "user", "content": question},
                    {"role": "assistant", "content": answer},
                ]
                limit = MAX_TURNS * 2
                while len(turns) > limit:
                    brief = merge_brief(brief, turns[:2])
                    turns = turns[2:]
                session_owner = existing_owner or owner_norm
                auto_title = derive_title(_first_user_text(turns)) or DEFAULT_TITLE
                search_text = _build_search_text(turns, brief)
                if row is None:
                    row = models.ChatSession(
                        id=sid,
                        owner=session_owner,
                        title=auto_title,
                        search_text=search_text,
                        turns=turns,
                        brief=brief,
                        updated_at=now,
                    )
                    session.add(row)
                else:
                    if not (row.title or "").strip():
                        row.title = auto_title
                    row.turns = turns
                    row.brief = brief
                    row.search_text = search_text
                    row.owner = session_owner
                    row.updated_at = now
                if session_owner:
                    draft = session.get(models.SessionDraft, sid)
                    if draft is not None and draft.owner is None:
                        draft.owner = session_owner
            return
        except IntegrityError:
            # 两个请求同时首次写入同一会话：后到者重试一次，改为更新已有行
            if attempt == 1:
                raise


def clear(session_id: str) -> None:
    """清空会话（含跨轮草稿）；非法 id 直接忽略，不让清理操作把接口打挂。"""
    if not _SESSION_ID.fullmatch(session_id or ""):
        return
    with db.session_scope() as session:
        row = session.get(models.ChatSession, session_id)
        if row is not None:
            session.delete(row)
        draft = session.get(models.SessionDraft, session_id)
        if draft is not None:
            session.delete(draft)


# ---------- 跨轮续稿草稿持久化（`session_drafts` 表） ----------
# 与对话历史分开存：历史只承担上下文，草稿承担「可继续编辑的成稿」。
# 大小上限：一篇文章 + 24 条素材通常 20-60KB，留足余量。
_DRAFT_MAX_BYTES = 512 * 1024


def load_draft(session_id: str) -> dict[str, Any] | None:
    """读取会话最近一份草稿；不存在、非法 id 或缺成稿文章时返回 None。"""
    if not _SESSION_ID.fullmatch(session_id or ""):
        return None
    with db.session_scope() as session:
        row = session.get(models.SessionDraft, session_id)
        if row is None:
            return None
        result = row.result
        if not isinstance(result, dict):
            return None
        # 至少要有一篇成型的 article 才算草稿，避免半截数据被当草稿用
        if not isinstance(result.get("article"), dict) or not result["article"].get("title"):
            return None
        return {
            "topic": str(row.topic or ""),
            "style": str(row.style or "auto"),
            "platform": str(row.platform or "wechat"),
            "result": result,
            "savedAt": db.iso_utc(row.saved_at),
        }


def save_draft(session_id: str, topic: str, style: str, platform: str, result: dict[str, Any]) -> None:
    """保存会话最近一份草稿（单事务）。非法 session id 直接抛 ValueError，
    与 append 保持一致；超限或数据库写入失败降级忽略。"""
    sid = _validate_session_id(session_id)  # id 校验在写库之前
    now = datetime.now(timezone.utc)
    blob = json.dumps(
        {
            "topic": topic,
            "style": style,
            "platform": platform,
            "result": result,
            "savedAt": now.isoformat(),
        },
        ensure_ascii=False,
    )
    if len(blob.encode("utf-8")) > _DRAFT_MAX_BYTES:
        return
    try:
        with db.session_scope() as session:
            chat = session.get(models.ChatSession, sid)
            row = session.get(models.SessionDraft, sid)
            if row is None:
                row = models.SessionDraft(session_id=sid, result=result)
                session.add(row)
            row.topic = topic
            row.style = style
            row.platform = platform
            row.result = result
            row.saved_at = now
            row.updated_at = now
            if row.owner is None and chat is not None:
                row.owner = chat.owner
    except SQLAlchemyError:
        return


def clear_draft(session_id: str) -> None:
    """清理会话草稿；非法 id 忽略。"""
    if not _SESSION_ID.fullmatch(session_id or ""):
        return
    with db.session_scope() as session:
        row = session.get(models.SessionDraft, session_id)
        if row is not None:
            session.delete(row)
