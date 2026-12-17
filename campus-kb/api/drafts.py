"""按用户（登录邮箱）持久化草稿：换设备 / 清缓存 / 换浏览器都能接着改稿。

设计取舍：
- 一个用户一个 JSON 文件：`<data_dir>/drafts/<email 哈希>.json`。邮箱做 sha256
  后当文件名，路径里不出现 @ / 大小写等需要转义的字符，也避免目录穿越。
- 整份列表一次读写：每人最多 MAX_DRAFTS 篇（与前端一致，取最新 N 篇），
  每篇草稿（含成稿正文）体积不大，不做单篇拆文件。
- 写入用「临时文件 + 原子替换」，并发写不会写坏；读失败（文件损坏）按空列表处理。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .feedback import data_dir

MAX_DRAFTS = 5
DRAFT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _drafts_dir() -> Path:
    return data_dir() / "drafts"


def _user_path(email: str) -> Path:
    key = hashlib.sha256((email or "").strip().lower().encode("utf-8")).hexdigest()[:32]
    return _drafts_dir() / f"{key}.json"


def load_drafts(email: str) -> list[dict[str, Any]]:
    """读取该用户的草稿列表（按时间倒序）；文件不存在或损坏返回空列表。"""
    try:
        raw = json.loads(_user_path(email).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = raw.get("drafts", []) if isinstance(raw, dict) else []
    return [d for d in items if isinstance(d, dict) and d.get("id") and d.get("result")]


def save_drafts(email: str, drafts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """整份覆盖该用户的草稿列表（调用方传入完整列表，这里按最多 MAX_DRAFTS 截断）。

    每条草稿至少要有 id / result；非法 id 直接抛 ValueError 由接口层转 400。
    """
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
    cleaned = cleaned[:MAX_DRAFTS]
    target = _user_path(email)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"drafts": cleaned, "updatedAt": datetime.now(timezone.utc).isoformat()}
    tmp = target.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return cleaned


def delete_draft(email: str, draft_id: str) -> list[dict[str, Any]]:
    """删除一篇草稿并返回剩余列表（不存在也不报错，幂等）。"""
    if not DRAFT_ID_RE.fullmatch(draft_id or ""):
        raise ValueError("草稿 id 只能包含字母、数字、下划线和连字符（1-64 位）")
    remaining = [d for d in load_drafts(email) if d.get("id") != draft_id]
    return save_drafts(email, remaining)
