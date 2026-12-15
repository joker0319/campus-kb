"""对话记忆持久化：按 sessionId 把 user/assistant 轮次落盘。

前端刷新后仍能接着聊，后端在 Agent 请求时自动加载、回答后自动追加，
避免每次都把完整历史塞在请求体里来回传。

- 存储位置：CAMPUS_SESSION_DIR，默认 <KB>/data/sessions（Docker 里挂卷持久化）
- 安全：sessionId 只允许 [A-Za-z0-9_-]{1,64}，杜绝路径穿越
- 限长：最多 MAX_TURNS 轮，超出丢弃最早的轮次，控制 token 与磁盘占用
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
_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def session_dir() -> Path:
    override = os.environ.get("CAMPUS_SESSION_DIR")
    return Path(override) if override else KB / "data" / "sessions"


def _path(session_id: str) -> Path:
    if not _SESSION_ID.fullmatch(session_id or ""):
        raise ValueError("sessionId 只能包含字母、数字、下划线和连字符（1-64 位）")
    return session_dir() / f"{session_id}.json"


def load(session_id: str) -> list[dict[str, str]]:
    """读取会话历史；文件损坏或非法 id 时返回空，不阻断问答。"""
    try:
        raw = json.loads(_path(session_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    turns = raw.get("turns", []) if isinstance(raw, dict) else []
    return [
        {"role": t["role"], "content": t["content"]}
        for t in turns
        if isinstance(t, dict)
        and t.get("role") in ("user", "assistant")
        and isinstance(t.get("content"), str)
    ][-MAX_TURNS * 2:]


def append(session_id: str, question: str, answer: str) -> None:
    """追加一轮问答；写入用临时文件 + 原子替换，避免并发写坏文件。"""
    if not answer.strip():
        return
    turns = load(session_id) + [
        {"role": "user", "content": question},
        {"role": "assistant", "content": answer},
    ]
    turns = turns[-MAX_TURNS * 2:]
    target = _path(session_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "turns": turns,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
    }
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
