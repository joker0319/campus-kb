"""MCP 工具风险分级与角色授权（T1.1，销毁级审批见 T1.3）。

风险三级（只升不降：写含读、破坏含写）：
- read：只读查询/校验，无副作用；
- write：生成草稿、写文件、提交/重试任务等有副作用的操作，要求显式 `confirm=true`；
- destructive：删除/覆盖等不可逆操作，要求显式 `confirm=true`，并进入人工审批流程
  （T1.3，状态机见 api/approvals.py，管理员通过后原主体带同一参数重调才会执行一次）。
未知工具按 destructive 处理（fail closed），新增工具必须显式登记风险级别。

角色授权（与 Web 端 users.role 同一套角色名）：
- viewer：只能调 read；
- editor：read + write；
- admin：read + write + destructive。

MCP 调用主体到角色的映射：
- stdio 本机受信任通道 → admin；
- HTTP API Key 主体：`CAMPUS_MCP_KEY_ROLES=claude:viewer,cursor:admin`（逗号分隔 `name:role`）；
  未列出的主体默认 editor（兼容 T1.1 之前的全部 Key）；写了非法角色按 viewer 处理；
- 技能工具的风险来自 SKILL.md frontmatter 的 `risk`，未声明默认 write，非法值按 destructive。
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from typing import Any

READ = "read"
WRITE = "write"
DESTRUCTIVE = "destructive"
RISK_LEVELS = (READ, WRITE, DESTRUCTIVE)

ROLES = ("viewer", "editor", "admin")
ROLE_RISKS: dict[str, frozenset[str]] = {
    "viewer": frozenset({READ}),
    "editor": frozenset({READ, WRITE}),
    "admin": frozenset({READ, WRITE, DESTRUCTIVE}),
}
DEFAULT_HTTP_ROLE = "editor"
STDIO_PRINCIPAL = "stdio"
STDIO_ROLE = "admin"

# 基础 MCP 工具的风险分级（与 api/mcp_server.py 的 _BASE_TOOLS 一一对应）
BASE_TOOL_RISKS: dict[str, str] = {
    "search_rules": READ,
    "search_archive": READ,
    "compare_rule_versions": READ,
    "archive_timeline": READ,
    "topic_ideas": READ,
    "review_draft": READ,
    "recommend_figures": READ,
    "list_skills": READ,
    "get_job": READ,
    "draft_article": WRITE,
    "submit_article_job": WRITE,
    "submit_skill_job": WRITE,
    "retry_job": WRITE,
    # 知识库在线运维（T1.4）：删除文档与回滚快照不可逆，走 destructive 人工审批
    "list_kb_docs": READ,
    "read_kb_doc": READ,
    "list_kb_snapshots": READ,
    "save_kb_doc": WRITE,
    "rebuild_kb_index": WRITE,
    "create_kb_snapshot": WRITE,
    "delete_kb_doc": DESTRUCTIVE,
    "rollback_kb_snapshot": DESTRUCTIVE,
}

_FALLBACK_TOOL_NAMES = {
    "campus-content-plan": "content_plan",
    "campus-news-release": "news_release",
    "campus-principal-speech": "principal_speech",
}
SKILL_DEFAULT_RISK = WRITE


def normalize_risk(value: str | None, default: str = SKILL_DEFAULT_RISK) -> str:
    """归一化风险声明：未知声明按 destructive（fail closed）。"""
    raw = (value or "").strip().lower()
    if not raw:
        return default
    return raw if raw in RISK_LEVELS else DESTRUCTIVE


def skill_tool_name(meta: Mapping[str, Any]) -> str:
    """SKILL.md 元数据 → MCP 工具名（优先 mcp_tool，其次内置映射，最后按 skill 名派生）。"""
    name = str(meta.get("mcpTool") or meta.get("mcp_tool") or "").strip()
    if not name:
        name = _FALLBACK_TOOL_NAMES.get(str(meta.get("name") or ""), "")
    if not name:
        name = "skill_" + re.sub(r"[^0-9a-zA-Z]+", "_", str(meta.get("name") or "")).strip("_")
    return name


def skill_meta_risk(meta: Mapping[str, Any]) -> str:
    return normalize_risk(str(meta.get("risk") or ""))


def risk_of(tool: str) -> str:
    """解析工具风险级别；未登记的工具按 destructive 处理。"""
    if tool in BASE_TOOL_RISKS:
        return BASE_TOOL_RISKS[tool]
    from . import skill_registry

    for meta in skill_registry.list_skills(include_disabled=True):
        if skill_tool_name(meta) == tool:
            return skill_meta_risk(meta)
    return DESTRUCTIVE


def catalog() -> list[dict[str, str]]:
    """当前可用工具清单（基础工具 + 启用中的 skill 工具），每项含 name 与 risk。"""
    items = [{"name": name, "risk": risk} for name, risk in BASE_TOOL_RISKS.items()]
    from . import skill_registry

    seen = set(BASE_TOOL_RISKS)
    for meta in skill_registry.list_skills():
        if not meta.get("handler"):
            continue
        name = skill_tool_name(meta)
        if name in seen:
            continue
        seen.add(name)
        items.append({"name": name, "risk": skill_meta_risk(meta)})
    return sorted(items, key=lambda item: item["name"])


def role_risks(role: str) -> frozenset[str]:
    return ROLE_RISKS.get(role, frozenset())


def role_allows(role: str, risk: str) -> bool:
    return risk in role_risks(role)


def allowed_tools(role: str) -> set[str]:
    """该角色可调用的工具名集合。"""
    return {item["name"] for item in catalog() if role_allows(role, item["risk"])}


def key_roles() -> dict[str, str]:
    """解析 `CAMPUS_MCP_KEY_ROLES`（逗号分隔 `name:role`）；非法角色按 viewer。"""
    out: dict[str, str] = {}
    raw = os.environ.get("CAMPUS_MCP_KEY_ROLES", "").strip()
    for part in raw.split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        name, role = part.split(":", 1)
        name = name.strip()
        role = role.strip().lower()
        if not name:
            continue
        out[name] = role if role in ROLE_RISKS else "viewer"
    return out


def principal_role(principal: str) -> str:
    """MCP 调用主体 → 角色。"""
    if principal == STDIO_PRINCIPAL:
        return STDIO_ROLE
    return key_roles().get(principal, DEFAULT_HTTP_ROLE)


def is_confirmed(arguments: Any) -> bool:
    """写/破坏级工具要求参数里显式 `confirm: true`（严格布尔真，字符串不算）。"""
    return isinstance(arguments, Mapping) and arguments.get("confirm") is True


def denial(
    code: str,
    message: str,
    *,
    tool: str = "",
    risk: str = "",
    role: str = "",
    **extra: Any,
) -> dict[str, Any]:
    """结构化拒绝载荷：`{"ok": false, "error": {"code": ..., ...}}`。"""
    error: dict[str, Any] = {"code": code, "message": message}
    if tool:
        error["tool"] = tool
    if risk:
        error["risk"] = risk
    if role:
        error["role"] = role
    error.update(extra)
    return {"ok": False, "error": error}


def authorize(tool: str, role: str, arguments: Any = None) -> dict[str, Any] | None:
    """检查角色是否可调该工具、是否需要确认；通过返回 None，拒绝返回结构化载荷。"""
    risk = risk_of(tool)
    if not role_allows(role, risk):
        allowed = sorted(r for r in ROLES if role_allows(r, risk))
        return denial(
            "forbidden",
            f"角色 {role} 无权调用 {risk} 级工具 {tool}（需要角色：{'/'.join(allowed)}）",
            tool=tool,
            risk=risk,
            role=role,
            required_roles=allowed,
        )
    if risk != READ and not is_confirmed(arguments):
        return denial(
            "confirmation_required",
            f"工具 {tool} 属于 {risk} 级操作，需在参数中显式传 confirm=true 确认后调用",
            tool=tool,
            risk=risk,
            role=role,
            confirm_required=True,
        )
    return None


def denial_result(payload: dict[str, Any]) -> dict[str, Any]:
    """把拒绝载荷包成 MCP CallToolResult 形状（文本为 JSON，isError=true）。"""
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "isError": True,
    }
