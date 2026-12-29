"""对话记忆持久化：按 sessionId 把 user/assistant 轮次落盘。

前端刷新后仍能接着聊，后端在 Agent 请求时自动加载、回答后自动追加，
避免每次都把完整历史塞在请求体里来回传。

- 存储位置：CAMPUS_SESSION_DIR，默认 <KB>/data/sessions（Docker 里挂卷持久化）
- 安全：sessionId 只允许 [A-Za-z0-9_-]{1,64}，杜绝路径穿越
- 限长：最多 MAX_TURNS 轮，超出丢弃最早的轮次，控制 token 与磁盘占用
- 上下文压缩：被移出窗口的旧轮次压成受限期摘要（brief，上限 MAX_BRIEF_CHARS 字），
  与最近 KEEP_RECENT_TURNS 轮原文一起构成 Agent 的 modelHistory；
  旧轮次不再整段进入 prompt，但关键问答应仍在摘要里可追溯
- 只存问答文本，不存工具轨迹；前端 UI 状态由浏览器自行恢复
- 草稿状态单独存 `drafts/<sessionId>.json`，供「跨轮续稿」：

  上一轮 draft_article 生成的草稿（article / sources / rules / 元信息）落盘后，
  下一轮说「接着改第二段」时，Agent 的 revise_draft / recommend_figures /
  export_article 能把它读回来。只存最近一份草稿，session 被清理时一并删除。

  草稿不进对话历史（turns），只在工具执行时读取——否则整篇文章会被塞进
  每轮 prompt，token 爆炸。
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

KB = Path(__file__).resolve().parent.parent
MAX_TURNS = 12
KEEP_RECENT_TURNS = 6
MAX_BRIEF_CHARS = 600
_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CITATION = re.compile(r"\[A\d+\]")


def session_dir() -> Path:
    override = os.environ.get("CAMPUS_SESSION_DIR")
    return Path(override) if override else KB / "data" / "sessions"


def _path(session_id: str) -> Path:
    if not _SESSION_ID.fullmatch(session_id or ""):
        raise ValueError("sessionId 只能包含字母、数字、下划线和连字符（1-64 位）")
    return session_dir() / f"{session_id}.json"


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


def _load_raw(session_id: str) -> dict[str, Any]:
    """读原始落盘结构：{turns, brief, owner}；文件损坏/非法 id 时返回空结构，不阻断问答。"""
    empty: dict[str, Any] = {"turns": [], "brief": "", "owner": None}
    try:
        raw = json.loads(_path(session_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(raw, dict):
        return empty
    brief = raw.get("brief")
    owner = raw.get("owner")
    return {
        "turns": _clean_turns(raw.get("turns", [])),
        "brief": brief if isinstance(brief, str) else "",
        "owner": owner if isinstance(owner, str) and owner else None,
    }


def owner_of(session_id: str) -> str | None:
    """会话归属邮箱；无记录/损坏/非法 id 均返回 None（历史无主会话）。"""
    try:
        return _load_raw(session_id)["owner"]
    except ValueError:
        return None


def load(session_id: str) -> list[dict[str, str]]:
    """读取会话历史；文件损坏或非法 id 时返回空，不阻断问答。"""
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

    落盘窗口（MAX_TURNS 轮）里比最近窗口更早的轮次，在这里临时压进 brief，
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
    """追加一轮问答；超出窗口的旧轮次压进 brief；临时文件 + 原子替换写盘。

    `owner` 是登录邮箱：新会话首次写入时记下归属；已有归属的会话保留原 owner，
    不会因为 admin 代管或其他调用被改掉。不传 owner 时保持旧行为（历史/内部调用）。
    """
    if not answer.strip():
        return
    raw = _load_raw(session_id)
    turns = raw["turns"] + [
        {"role": "user", "content": question},
        {"role": "assistant", "content": answer},
    ]
    brief = raw["brief"]
    limit = MAX_TURNS * 2
    while len(turns) > limit:
        brief = merge_brief(brief, turns[:2])
        turns = turns[2:]
    target = _path(session_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "turns": turns,
        "brief": brief,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
    }
    session_owner = raw.get("owner") or owner
    if session_owner:
        payload["owner"] = session_owner
    tmp = target.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(target)
    finally:
        if tmp.exists():
            tmp.unlink()


def clear(session_id: str) -> None:
    """清空会话（含草稿）；非法 id 直接忽略，不让清理操作把接口打挂。"""
    try:
        _path(session_id).unlink(missing_ok=True)
    except (OSError, ValueError):
        return
    clear_draft(session_id)


# ---------- 草稿持久化（跨轮续稿） ----------
# 与对话历史分开存：历史只承担上下文，草稿承担「可继续编辑的成稿」。
# 大小上限：一篇文章 + 24 条素材通常 20-60KB，留足余量。
_DRAFT_MAX_BYTES = 512 * 1024


def _draft_path(session_id: str) -> Path:
    if not _SESSION_ID.fullmatch(session_id or ""):
        raise ValueError("sessionId 只能包含字母、数字、下划线和连字符（1-64 位）")
    return session_dir().parent / "drafts" / f"{session_id}.json"


def load_draft(session_id: str) -> dict[str, Any] | None:
    """读取会话最近一份草稿；文件缺失、损坏或非法 id 时返回 None。"""
    try:
        raw = json.loads(_draft_path(session_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("result"), dict):
        return None
    result = raw["result"]
    # 至少要有一篇成型的 article 才算草稿，避免半截数据被当草稿用
    if not isinstance(result.get("article"), dict) or not result["article"].get("title"):
        return None
    return {
        "topic": str(raw.get("topic") or ""),
        "style": str(raw.get("style") or "auto"),
        "platform": str(raw.get("platform") or "wechat"),
        "result": result,
        "savedAt": str(raw.get("savedAt") or ""),
    }


def save_draft(session_id: str, topic: str, style: str, platform: str, result: dict[str, Any]) -> None:
    """保存会话最近一份草稿（原子写）。非法 session id 直接抛 ValueError，
    与 append 保持一致——杜绝路径穿越落盘；磁盘写入失败才降级忽略。"""
    target = _draft_path(session_id)  # id 校验在写盘之前
    blob = json.dumps(
        {"topic": topic, "style": style, "platform": platform,
         "result": result, "savedAt": datetime.now(timezone.utc).isoformat()},
        ensure_ascii=False,
    )
    if len(blob.encode("utf-8")) > _DRAFT_MAX_BYTES:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(blob, encoding="utf-8")
        tmp.replace(target)
    except OSError:
        return
    finally:
        if tmp.exists():
            tmp.unlink()


def clear_draft(session_id: str) -> None:
    """清理会话草稿；非法 id 忽略。"""
    try:
        _draft_path(session_id).unlink(missing_ok=True)
    except (OSError, ValueError):
        return
