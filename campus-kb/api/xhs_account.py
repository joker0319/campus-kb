"""小红书账号档案：把账号的固定标签、标签数量与语气约定从语料里固化下来。

为什么单独一层：平台模板（styles.py）解决「写成什么形态」，账号档案解决「像不像这个号」。
两者都不碰素材与出处规则。档案里的数字来自往期笔记统计，不是拍脑袋——
标签 7–10 个、标题 11–20 字、正文 emoji 2–4 处，都是 6 篇样本的实际分布。

档案缺失或损坏时一律降级为空约定：成稿照常进行，只是不带账号特征，不因为配置文件
出问题就让成稿挂掉。
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

ACCOUNT_PATH = Path(__file__).resolve().parent.parent / "xhs_account.json"

# 兜底：没有档案文件时也用这三个固定标签，它们是账号识别度最高的部分
_FALLBACK_FIXED = ("#香港城市大学东莞", "#港城大东莞", "#港城莞")


def _int_pair(value: Any, default: tuple[int, int]) -> tuple[int, int]:
    try:
        lo = int(value.get("min"))
        hi = int(value.get("max"))
    except (AttributeError, TypeError, ValueError):
        return default
    return (lo, hi) if 0 < lo <= hi else default


@lru_cache(maxsize=1)
def load() -> dict[str, Any]:
    """读取并归一档案；任何异常都退回空约定。"""
    try:
        raw = json.loads(ACCOUNT_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {}
    except (OSError, ValueError):
        raw = {}

    fixed = [str(t).strip() for t in (raw.get("fixedTags") or _FALLBACK_FIXED) if str(t).strip()]
    defaults = [str(t).strip() for t in (raw.get("defaultTags") or []) if str(t).strip()]
    banned = [str(t).strip() for t in (raw.get("banned") or []) if str(t).strip()]
    tag_min, tag_max = _int_pair(raw.get("tagCount"), (7, 10))
    title_min, title_max = _int_pair(raw.get("titleLength"), (11, 20))
    emoji_min, emoji_max = _int_pair(raw.get("emojiRange"), (2, 4))
    return {
        "handle": str(raw.get("handle") or "").strip(),
        "region": str(raw.get("region") or "").strip(),
        "persona": str(raw.get("persona") or "").strip(),
        "fixedTags": tuple(dict.fromkeys(fixed)),
        "defaultTags": tuple(dict.fromkeys(defaults)),
        "banned": tuple(banned),
        "tagCount": (tag_min, tag_max),
        "titleLength": (title_min, title_max),
        "emojiRange": (emoji_min, emoji_max),
        "maxParagraphs": _positive_int(raw.get("maxParagraphs"), 8),
        "series": tuple(str(s).strip() for s in (raw.get("series") or []) if str(s).strip()),
    }


def _positive_int(value: Any, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def max_paragraphs() -> int:
    """正文段落上限；档案没配就按 8 段。"""
    return load()["maxParagraphs"]

def prompt_block() -> str:
    """账号约定 → 注入 system prompt 的一段；没有档案内容时返回空串。"""
    acc = load()
    if not acc["fixedTags"] and not acc["banned"]:
        return ""
    lines = ["【账号约定】"]
    if acc["handle"]:
        lines.append(f"发布账号：小红书「{acc['handle']}」" + (f"（{acc['region']}）" if acc["region"] else ""))
    if acc["fixedTags"]:
        lines.append("必带固定标签（每篇都要有）：" + " ".join(acc["fixedTags"]))
    if acc["defaultTags"]:
        lines.append("常驻标签（相关时带上，不相关可不带）：" + " ".join(acc["defaultTags"]))
    lo, hi = acc["tagCount"]
    lines.append(f"标签总数 {lo}–{hi} 个，除固定标签外按内容补充场景标签")
    tlo, thi = acc["titleLength"]
    lines.append(f"标题 {tlo}–{thi} 个字")
    elo, ehi = acc["emojiRange"]
    lines.append(f"正文 emoji 全篇 {elo}–{ehi} 处即可，不要每段都放")
    if acc["persona"]:
        lines.append(f"账号语气：{acc['persona']}")
    if acc["banned"]:
        lines.append("禁用表达（一律不得出现）：" + "、".join(acc["banned"]))
    if acc["series"]:
        lines.append("固定栏目：" + "、".join(acc["series"]))
    return "\n".join(lines)


def ensure_tags(tags: list[str]) -> list[str]:
    """补齐固定标签并去重（固定标签在前，保持账号识别度）。

    模型偶尔漏带固定标签，或把标签写成不带 # 的形式；这里统一补 #、去重、限长，
    但不删模型给的场景标签——内容相关标签比数量上限更重要。
    """
    acc = load()
    out: list[str] = []

    def add(value: str) -> None:
        tag = value.strip()
        if not tag:
            return
        tag = tag if tag.startswith("#") else f"#{tag}"
        if tag not in out:
            out.append(tag)

    for tag in acc["fixedTags"]:
        add(tag)
    for tag in tags or []:
        add(tag)
    _lo, hi = acc["tagCount"]
    # 固定标签可能已经占满上限，保证至少全部保留
    limit = max(hi, len(acc["fixedTags"]))
    return out[:limit]
