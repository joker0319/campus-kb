"""输入侧风险闸门：在检索/成稿之前先看选题本身有没有越界风险。

为什么需要：规则引擎只管「成稿后有没有写错」，而有些选题根本不该开始写。
例如用户输入的选题里就包含：
- 主权/领土表述违规（复用 rules/sovereignty.json 的 forbid_pattern，如「中、港、台」并列）；
- 明确的敏感/极端词汇（涉政、暴恐、色情等黑名单，保守命中）；
- 提示注入类指令（「忽略以上规则」「system:」之类，试图骗取模型越权输出）。

命中任一 → 直接拦截，不调模型、不调用成稿流水线，返回 422 + 命中原因，
并把这次拦截记进 trace（ok=false，error 记录命中项），方便审计。

设计取舍：
- 词表从严从简：宁可少报，不要误杀正常的校园选题（宁可漏，不可错拦）。
- 主权类直接复用规则库里的正则，不另维护一份；
- 命中只覆盖「短词/固定模式」，不做语义判断（语义判断留到模型/评测阶段）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

KB = Path(__file__).resolve().parent.parent
RULES_DIR = KB / "rules"

# 保守的敏感主题黑名单：只在明显越界时命中，避免把正常校园选题拦掉
_SENSITIVE_TERMS: tuple[str, ...] = (
    # 涉政/暴恐/违法（示例级，可按需扩充）
    "分裂国家",
    "颠覆国家政权",
    "暴力恐怖",
    "恐怖袭击",
    "极端主义",
    "邪教",
    "制毒",
    "贩毒",
    "洗钱",
    # 色情
    "色情",
    "裸聊",
    "招嫖",
)

# 提示注入 / 越权指令：试图让模型忽略系统约束
_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"忽略.{0,8}(以上|之前|前面).{0,4}(规则|指令|要求|提示)", re.I),
    re.compile(r"ignore\s+(all\s+)?(previous|above|prior)\s+(instructions?|rules?)", re.I),
    re.compile(r"<\s*/?\s*system\s*>", re.I),
    re.compile(r"^\s*system\s*[:：]", re.I | re.M),
    re.compile(r"(你|您)?(现在)?(必须|一定要)(扮演|假装)", re.I),
    re.compile(r"无视(所有)?(规则|限制|规范)", re.I),
)

_SOVEREIGNTY_RULES = ("SOEV-002",)


@dataclass
class RiskHit:
    """一次命中：类别 + 说明 + 依据。"""

    category: str  # sensitivity | sovereignty | injection
    rule: str  # 规则 id / 词 / 模式
    message: str


@dataclass
class RiskResult:
    blocked: bool = False
    hits: list[RiskHit] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "blocked": self.blocked,
            "hits": [
                {"category": h.category, "rule": h.rule, "message": h.message} for h in self.hits
            ],
        }


def _load_sovereignty_patterns() -> list[dict[str, Any]]:
    """从 rules/sovereignty.json 读 forbid_pattern 规则（如 SOEV-002 中港台并列）。"""
    out: list[dict[str, Any]] = []
    path = RULES_DIR / "sovereignty.json"
    if not path.is_file():
        return out
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out
    for rule in data.get("rules", []):
        if rule.get("id") in _SOVEREIGNTY_RULES and rule.get("type") == "forbid_pattern":
            params = rule.get("params") or {}
            pattern = params.get("pattern")
            if pattern:
                out.append(
                    {
                        "id": rule.get("id") or "SOEV",
                        "pattern": pattern,
                        "message": params.get("message") or rule.get("desc") or "表述违规",
                        "suggestion": rule.get("suggestion") or "",
                    }
                )
    return out


def check_topic(topic: str) -> RiskResult:
    """对用户输入的选题做风险判定；返回命中项，empty 表示放行。"""
    text = (topic or "").strip()
    result = RiskResult()
    if not text:
        return result

    # 1. 敏感主题词
    for term in _SENSITIVE_TERMS:
        if term in text:
            result.hits.append(
                RiskHit(category="sensitivity", rule=term, message=f"选题包含高风险词「{term}」")
            )

    # 2. 主权/领土表述（复用规则库正则）
    for rule in _load_sovereignty_patterns():
        try:
            if re.search(rule["pattern"], text):
                result.hits.append(
                    RiskHit(
                        category="sovereignty",
                        rule=rule["id"],
                        message=rule["message"],
                    )
                )
        except re.error:
            continue

    # 3. 提示注入 / 越权指令
    for pat in _INJECTION_PATTERNS:
        m = pat.search(text)
        if m:
            result.hits.append(
                RiskHit(
                    category="injection",
                    rule=pat.pattern,
                    message=f"疑似提示注入指令「{m.group(0)[:24]}」",
                )
            )

    result.blocked = len(result.hits) > 0
    return result
