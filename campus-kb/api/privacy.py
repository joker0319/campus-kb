"""隐私脱敏（PII）：在落盘日志与注入模型的历史/摘要前把个人信息打码。

脱敏面（保守、确定性，不依赖模型）：
- 身份证号（18 位，含出生日期合法性校验）→ `[身份证已脱敏]`；
- 手机号（内地 11 位，1[3-9] 开头）→ 保留前 3 后 4，如 `138****5678`；
- 邮箱 → 保留首字符与域名，如 `a***@example.com`；
- 银行卡号（16–19 位连续数字）→ 保留前 4 后 4，如 `6222********1234`。

使用范围：
- `runlog` 落盘前对整条记录递归脱敏（问题原文、事件消息、收尾汇总）；
- 多 Agent 闲聊/追问把历史消息与早前摘要注入模型前脱敏；
- **不改**用户当前问题与最终回答——脱敏是为了不把 PII 带进日志与二次模型上下文，
  不是替用户改写内容。

开关：环境变量 `CAMPUS_PRIVACY_SANITIZE`，默认开启；设为 `0/false/off/no` 可关闭。
"""

from __future__ import annotations

import os
import re
from typing import Any

# 身份证：18 位，地区码非 0 开头 + 合法出生日期 + 顺序码 + 校验位（数字或 X）
_ID_RE = re.compile(
    r"(?<![0-9A-Za-z])"
    r"[1-9]\d{5}"
    r"(?:19|20)\d{2}"
    r"(?:0[1-9]|1[0-2])"
    r"(?:0[1-9]|[12]\d|3[01])"
    r"\d{3}[\dXx]"
    r"(?![0-9A-Za-z])"
)
# 手机号：11 位，前后不能紧邻数字或字母（避免误伤长数字/单号）
_PHONE_RE = re.compile(r"(?<![0-9A-Za-z])(1[3-9]\d)\d{4}(\d{4})(?![0-9A-Za-z])")
# 邮箱：保留首字符与域名
_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
# 银行卡：16–19 位连续数字，保留前 4 后 4
_BANK_RE = re.compile(r"(?<!\d)(\d{4})\d{8,11}(\d{4})(?!\d)")

_OFF_VALUES = {"0", "false", "off", "no"}


def enabled() -> bool:
    """脱敏开关：默认开启，CAMPUS_PRIVACY_SANITIZE 设为 0/false/off/no 时关闭。"""
    raw = os.environ.get("CAMPUS_PRIVACY_SANITIZE", "1").strip().lower()
    return raw not in _OFF_VALUES


def sanitize_text(text: str) -> str:
    """把一段文本里的身份证、手机号、邮箱、银行卡打码；非字符串原样返回。"""
    if not isinstance(text, str) or not text:
        return text
    if not enabled():
        return text
    out = _ID_RE.sub("[身份证已脱敏]", text)
    out = _PHONE_RE.sub(r"\1****\2", out)
    out = _EMAIL_RE.sub(r"\1***@\2", out)
    out = _BANK_RE.sub(r"\1********\2", out)
    return out


def sanitize_obj(value: Any) -> Any:
    """递归脱敏 dict / list / 字符串；其它类型原样返回（用于 JSONL 落盘前清洗）。"""
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, list):
        return [sanitize_obj(item) for item in value]
    if isinstance(value, dict):
        return {key: sanitize_obj(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(sanitize_obj(item) for item in value)
    return value


def has_pii(text: str) -> bool:
    """文本是否命中任一 PII 模式（审计/测试用）。"""
    if not isinstance(text, str) or not text:
        return False
    return bool(
        _ID_RE.search(text)
        or _PHONE_RE.search(text)
        or _EMAIL_RE.search(text)
        or _BANK_RE.search(text)
    )


__all__ = ["enabled", "has_pii", "sanitize_obj", "sanitize_text"]
