"""账号风格画像：把「这个号长什么样」固化成提示词块，按平台注入 system prompt。

与 `xhs_account.py` 的关系：
- `xhs_account.py` 是小红书的人工账号档案（固定标签/禁用词/persona），先于本模块存在；
- 本模块是统一的「账号层」：`style_profiles.json` 按平台存 profile，其中
  xhs 分区是从 `xhs_account.json` 迁移来的；
- `prompt_block(platform)` 仍然先取 xhs_account（兼容既有测试与行为），再叠加
  `style_profiles.json` 里该平台的统计约定（篇幅、标题偏好、句长、来源署名、文风）。

为什么用统计结果而不是一次性写死：
- 往期推文就是最好的样本：篇幅分布、标题是否爱带「！」、句长、来源署名比例
  都是从 119 篇 `_WX` 文本算出来的（`tools/derive_style_profile.py`），语料更新后重跑即可。
- persona（模型总结的文风）默认 status=pending，**人工确认后**才进提示词——
  避免模型把「举行/召开」这类反面词写成正面习惯。

降级：文件缺失/损坏/没有该平台 → 返回空串，成稿照常，只是不带账号特征。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import xhs_account

PROFILES_PATH = Path(__file__).resolve().parent.parent / "style_profiles.json"

# 这些平台沿用旧的 xhs_account 人工档案（固定标签/禁用词），其余从 style_profiles 取
_LEGACY_ACCOUNT_PLATFORMS = ("xhs",)

# persona 里若出现校名简称，模型可能把它当成「账号习惯」照抄进正文，直接踩 NAME-001。
# 生成时由 tools 层校验，确认时这里再兜一道底：命中就拒绝生效。
_BAD_NAME_PATTERNS = ("港城大（东莞）", "港城大(东莞)", "港城莞", "港城大", "CityU")


def persona_violations(persona: str) -> list[str]:
    """检查 persona 是否带校名简称等会把模型带偏的写法；返回命中项。"""
    text = persona or ""
    return [w for w in _BAD_NAME_PATTERNS if w in text]


def _read_file() -> dict[str, Any]:
    try:
        raw = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def load(platform: str | None = None) -> dict[str, Any]:
    """读取档案；platform 为 None 时返回整份（含 platforms 字典）。"""
    data = _read_file()
    if platform is None:
        return data
    raw_platforms = data.get("platforms")
    platforms: dict[str, Any] = raw_platforms if isinstance(raw_platforms, dict) else {}
    profile = platforms.get(platform)
    return profile if isinstance(profile, dict) else {}


def status(platform: str) -> str:
    """active（生效）/ pending（待人工确认）/ 空串（无档案）。"""
    return str(load(platform).get("status") or "")


def active_persona(platform: str) -> str:
    """只有 active 的 persona 才进提示词；pending 的需要人工确认后生效。"""
    profile = load(platform)
    return str(profile.get("persona") or "") if profile.get("status") == "active" else ""


def _stats_block(profile: dict[str, Any]) -> list[str]:
    stats = profile.get("stats") or {}
    if not isinstance(stats, dict) or not stats:
        return []
    lines: list[str] = []
    chars = stats.get("chars") or {}
    if chars.get("median"):
        lines.append(
            f"往期篇幅：正文汉字中位 {chars.get('median')} 字（P25 {chars.get('p25')} – P75 {chars.get('p75')}），"
            f"按这个量级控制详略。"
        )
    title = stats.get("title") or {}
    if title.get("withExclamation") is not None:
        parts = [f"标题中位 {title.get('length', {}).get('median', '')} 字"]
        if title.get("withExclamation", 0) >= 0.3:
            parts.append("常带「！」")
        if title.get("withVerticalBar", 0) >= 0.1:
            parts.append("常用「丨」分隔主题与副题")
        if title.get("withNumber", 0) >= 0.3:
            parts.append("常带数字")
        lines.append("标题偏好：" + "，".join(p for p in parts if p) + "。")
    sentences = stats.get("sentences") or {}
    if sentences.get("avgLength"):
        lines.append(
            f"句长：平均句长约 {sentences['avgLength']} 字，"
            f"长句（>40 字）占比 {sentences.get('longRatio', 0):.0%}、短句（≤20 字）占比 {sentences.get('shortRatio', 0):.0%}。"
        )
    if (stats.get("sourceLineRate") or 0) >= 0.8:
        lines.append("文末常附一行「来源：…」署名。")
    # 规范命中率是给内部看的体检指标，不进提示词——写进去模型可能反过来模仿

    return lines


def _persona_block(profile: dict[str, Any]) -> list[str]:
    persona = active_persona(str(profile.get("platform") or ""))
    return [f"账号语气：{persona}"] if persona else []


def _banned_block(profile: dict[str, Any]) -> list[str]:
    if profile.get("platform") in _LEGACY_ACCOUNT_PLATFORMS:
        # 小红书禁用词已由 xhs_account.prompt_block() 输出，避免重复
        return []
    banned = [str(b).strip() for b in (profile.get("banned") or []) if str(b).strip()]
    return ["禁用表达（一律不得出现）：" + "、".join(banned)] if banned else []


def prompt_block(platform: str) -> str:
    """账号约定 → 追加到 system prompt 的一段；无档案或未激活内容时返回空串。"""
    profile = load(platform)
    if not profile:
        return ""
    lines: list[str] = []
    legacy = xhs_account.prompt_block() if platform in _LEGACY_ACCOUNT_PLATFORMS else ""
    if legacy:
        # 有更准的人工账号档案（小红书）时，不再叠统计块：
        # 统计描述（如「平均句长 72 字、长句占 76%」）会和人工约定（「短句 15–25 字」）互相打架，
        # 实测会让小红书成稿质量下降。统计块只给没有人工 persona 的平台（公众号）用。
        lines.append(legacy)
    else:
        lines.extend(_stats_block(profile))
        lines.extend(_persona_block(profile))
        lines.extend(_banned_block(profile))
    if not lines:
        return ""
    if not lines[0].startswith("【账号约定】"):
        lines.insert(0, "【账号约定】")
    return "\n".join(lines)


# ---------------------------------------------------------------- 人工确认


def approve(platform: str) -> dict[str, Any]:
    """人工确认待审的 persona：status=pending → active，写回文件。"""
    data = _read_file()
    raw_platforms = data.get("platforms")
    platforms: dict[str, Any] = raw_platforms if isinstance(raw_platforms, dict) else {}
    profile = platforms.get(platform)
    if not isinstance(profile, dict):
        raise ValueError(f"没有该平台的档案：{platform}")
    persona = str(profile.get("persona") or "").strip()
    if not persona:
        raise ValueError("persona 为空，先运行 python -m tools.derive_style_profile --ai")
    hits = persona_violations(persona)
    if hits:
        raise ValueError(
            "persona 含校名简称（" + "、".join(hits) + "），确认后会被模型当成账号习惯照抄进正文；请重跑 --ai 或改写 persona"
        )
    if profile.get("status") == "active":
        return profile
    profile["status"] = "active"
    profile["approvedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    platforms[platform] = profile
    data["platforms"] = platforms
    data["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    PROFILES_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return profile


def reject(platform: str, *, clear: bool = True) -> dict[str, Any]:
    """驳回待审 persona：可选清空 persona，回到无文风状态。"""
    data = _read_file()
    raw_platforms = data.get("platforms")
    platforms: dict[str, Any] = raw_platforms if isinstance(raw_platforms, dict) else {}
    profile = platforms.get(platform)
    if not isinstance(profile, dict):
        raise ValueError(f"没有该平台的档案：{platform}")
    if clear:
        profile["persona"] = ""
        profile["status"] = "active"
    else:
        profile["status"] = "pending"
    platforms[platform] = profile
    data["platforms"] = platforms
    data["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    PROFILES_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return profile


def meta(platform: str) -> dict[str, Any]:
    """给接口/前端看的摘要（不含提示词内部结构）。"""
    profile = load(platform)
    if not profile:
        return {"platform": platform, "exists": False}
    return {
        "platform": platform,
        "exists": True,
        "label": profile.get("label", ""),
        "status": profile.get("status", ""),
        "persona": profile.get("persona", ""),
        "statsAt": profile.get("statsAt", ""),
        "updated": profile.get("updated", ""),
        "stats": profile.get("stats", {}),
    }
