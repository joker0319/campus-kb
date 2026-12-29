"""成稿反馈与「最终版」固化。

两条闭环都需要「编辑对机器稿的真实判断」，这是前面所有评测指标的补充：

- feedback：对某篇成稿给👍/👎。落盘为 jsonl（追加写，永不覆盖，便于统计），
  同时记下稿子的元信息（标题、平台、文体、模式、规范命中数），这样
  「哪类稿子更容易被否」可以直接算出来。
- final：把某一版保存为「最终版」。最终版与草稿不同——草稿是过程中的
  可编辑状态，最终版是编辑认可、可直接拿去发布的那一版。

存储位置：默认 CAMPUS_DATA_DIR 或 <KB>/data，
  feedback.jsonl（全量反馈）、finals/<id>.json（最终版）。
安全：所有标识符（feedback id / final id / sessionId）只允许 [A-Za-z0-9_-]，
  杜绝路径穿越；非法 id 直接拒绝。
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

KB = Path(__file__).resolve().parent.parent

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RATING_VALUES = {"up", "down"}


def data_dir() -> Path:
    override = os.environ.get("CAMPUS_DATA_DIR")
    return Path(override) if override else KB / "data"


def _feedback_file():
    return data_dir() / "feedback.jsonl"


def _finals_dir():
    return data_dir() / "finals"


def _final_path(final_id: str):
    return _finals_dir() / f"{final_id}.json"


def _check_id(value: str, field: str) -> str:
    if not ID_RE.fullmatch(value or ""):
        raise ValueError(f"{field} 只能包含字母、数字、下划线和连字符（1-64 位）")
    return value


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
    """追加一条成稿反馈。rating 只能是 up / down。返回落盘的那条记录。

    `owner` 为提交者邮箱（登录用户），写进记录用于按归属过滤与统计。
    """
    if rating not in RATING_VALUES:
        raise ValueError("rating 只能是 up 或 down")
    if session_id:
        _check_id(session_id, "sessionId")
    entry = {
        "id": f"fb-{uuid.uuid4().hex[:12]}",
        "at": datetime.now(timezone.utc).isoformat(),
        "rating": rating,
        "title": title[:200],
        "platform": platform[:20],
        "style": style[:40],
        "mode": mode[:20],
        "sessionId": session_id[:64],
        "instruction": instruction[:200],
        "note": note[:500],
    }
    if owner:
        entry["owner"] = owner
    target = _feedback_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with target.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        # 磁盘写失败不阻断用户操作；反馈只用于统计
        pass
    return entry


def load_feedback(owner: str | None = None) -> list[dict[str, Any]]:
    """读反馈；文件缺失/损坏行跳过，不阻断接口。

    `owner` 非空时只返回该用户的反馈与无主历史反馈（admin 传 None 看全部）。
    """
    path = _feedback_file()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("rating") not in RATING_VALUES:
            continue
        if owner is not None and entry.get("owner") not in (None, owner):
            continue
        out.append(entry)
    return out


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
    """把一版稿子保存为最终版。返回带 id 的记录；payload 至少含 article/sources。

    最终版只存「可发布内容 + 来源」，不存对话轨迹；id 由调用方给或自动生成。
    `owner` 为保存者邮箱，写进记录用于归属过滤。
    """
    final_id = str(payload.get("id") or f"fin-{uuid.uuid4().hex[:12]}")
    _check_id(final_id, "finalId")
    article = payload.get("article")
    if not isinstance(article, dict) or not article.get("title"):
        raise ValueError("最终版必须包含 article 且带 title")
    record = {
        "id": final_id,
        "at": datetime.now(timezone.utc).isoformat(),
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
    if owner:
        record["owner"] = owner
    target = _final_path(final_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(target)
    finally:
        if tmp.exists():
            tmp.unlink()
    return record


def list_finals(owner: str | None = None) -> list[dict[str, Any]]:
    """列出最终版（按保存时间倒序）；只返回摘要，正文按需读取。

    `owner` 非空时只返回该用户保存的与无主历史最终版（admin 传 None 看全部）。
    """
    root = _finals_dir()
    if not root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not data.get("id"):
            continue
        if owner is not None and data.get("owner") not in (None, owner):
            continue
        items.append({
            "id": data["id"], "at": data.get("at", ""), "topic": data.get("topic", ""),
            "title": data.get("title", ""), "platform": data.get("platform", ""),
            "style": data.get("style", ""), "mode": data.get("mode", ""),
        })
    items.sort(key=lambda x: x.get("at", ""), reverse=True)
    return items


def get_final(final_id: str, owner: str | None = None) -> dict[str, Any] | None:
    """读取最终版全文；非法 id、不存在或不属于 `owner` 返回 None（接口层转 404）。"""
    if not ID_RE.fullmatch(final_id or ""):
        return None
    try:
        data = json.loads(_final_path(final_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if owner is not None and data.get("owner") not in (None, owner):
        return None
    return data
