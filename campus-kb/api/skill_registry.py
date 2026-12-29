"""动态 Skill 注册表：扫描 SKILL.md 元数据，按名称分发到 skill 执行器。

为什么需要：之前三个 skill 写死在 main.py 的三个路由里，新增/停用一个 skill
要改代码、重启服务。现在把「有哪些 skill、各自说明、是否启用」交给 SKILL.md
的 frontmatter，运行时扫描并按 mtime/size 热加载：

- 元数据：SKILL.md 开头 `--- ... ---` 里的 key: value
  （name / description / handler / version / enabled / mcp_tool / risk），不用 yaml 依赖；
  risk 为工具风险级别（read / write / destructive），未声明默认 write，非法值按 destructive；
- 执行指令：SKILL.md 正文里的 `## 执行指令` 一节就是模型系统提示词，运行时由
  `instructions()` 读出交给 skill 执行器（缺省时回退到代码里的内置提示词）；
- 目录来源（按顺序合并，同名先找到的优先）：
  1. CAMPUS_SKILLS_DIR（可用 os.pathsep 配多个目录）
  2. <KB>/skills
  3. <仓库根>/.workbuddy/skills
- 分发：frontmatter 的 handler 对应 api.skills 里的协程函数名；
  未写 handler 时回退到内置映射（campus-content-plan → plan_content 等）；
- 热加载：每次查询先算签名（文件路径 + mtime_ns + size），变了才重读；
- 执行：只透传 handler 签名接受的参数，缺必填参数或已停用直接报错，不兜底。
"""

from __future__ import annotations

import inspect
import os
import re
from pathlib import Path
from typing import Any

KB = Path(__file__).resolve().parent.parent
_FRONT = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.S)
_SECTION = re.compile(r"^##\s*执行指令\s*$(.*?)(?=^##\s+(?![0-9])|\Z)", re.M | re.S)

# 未在 frontmatter 写 handler 时的兜底映射
_DEFAULT_HANDLERS = {
    "campus-content-plan": "plan_content",
    "campus-news-release": "write_news",
    "campus-principal-speech": "write_speech",
}

_cache: dict[str, Any] = {"sig": None, "skills": {}, "instructions": {}}


def skill_roots() -> list[Path]:
    roots: list[Path] = []
    env = os.environ.get("CAMPUS_SKILLS_DIR", "")
    for part in env.split(os.pathsep):
        part = part.strip()
        if part:
            roots.append(Path(part).expanduser())
    roots.append(KB / "skills")
    roots.append(KB.parent / ".workbuddy" / "skills")
    return roots


def parse_frontmatter(text: str) -> dict[str, str]:
    """解析 SKILL.md 开头的简单 key: value frontmatter；无 frontmatter 返回空。"""
    match = _FRONT.match(text or "")
    if not match:
        return {}
    out: dict[str, str] = {}
    for line in match.group(1).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            out[key] = value
    return out


def parse_instructions(text: str) -> str:
    """从 SKILL.md 正文取 `## 执行指令` 一节（去掉 frontmatter 与 HTML 注释）。"""
    body = _FRONT.sub("", text or "")
    body = re.sub(r"<!--.*?-->", "", body, flags=re.S)
    match = _SECTION.search(body)
    return match.group(1).strip() if match else ""


def _discover() -> tuple[
    tuple[tuple[str, int, int], ...],
    dict[str, dict[str, Any]],
    dict[str, str],
]:
    skills: dict[str, dict[str, Any]] = {}
    instructions: dict[str, str] = {}
    signature: list[tuple[str, int, int]] = []
    seen_roots: set[Path] = set()
    for root in skill_roots():
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if resolved in seen_roots or not resolved.is_dir():
            continue
        seen_roots.add(resolved)
        for md in sorted(resolved.glob("*/SKILL.md")):
            try:
                stat = md.stat()
                text = md.read_text(encoding="utf-8")
            except OSError:
                continue
            signature.append((str(md), stat.st_mtime_ns, stat.st_size))
            meta = parse_frontmatter(text)
            name = (meta.get("name") or md.parent.name).strip()
            if not name or name in skills:
                continue
            handler = (meta.get("handler") or _DEFAULT_HANDLERS.get(name, "")).strip()
            enabled_raw = (meta.get("enabled") or "true").strip().lower()
            risk = (meta.get("risk") or "write").strip().lower()
            if risk not in ("read", "write", "destructive"):
                risk = "destructive"
            body_instr = parse_instructions(text)
            if body_instr:
                instructions[name] = body_instr
            skills[name] = {
                "name": name,
                "description": meta.get("description", "").strip(),
                "version": meta.get("version", "").strip() or "1",
                "handler": handler,
                "enabled": enabled_raw not in ("false", "0", "no", "off"),
                "risk": risk,
                "mcpTool": (meta.get("mcp_tool") or "").strip(),
                "hasInstructions": bool(body_instr),
                "source": str(md),
                "chars": len(text),
            }
    return tuple(signature), skills, instructions


def _loaded() -> dict[str, dict[str, Any]]:
    sig, skills, instructions = _discover()
    if _cache["sig"] != sig:
        _cache["sig"] = sig
        _cache["skills"] = skills
        _cache["instructions"] = instructions
    return _cache["skills"]


def instructions(name: str) -> str:
    """取该 skill 在 SKILL.md `## 执行指令` 里声明的系统提示词；没有则返回空串。"""
    _loaded()
    return str(_cache["instructions"].get(name) or "")


def reset_cache() -> None:
    """清空缓存，下一次查询强制重扫（测试用）。"""
    _cache["sig"] = None
    _cache["skills"] = {}
    _cache["instructions"] = {}


def list_skills(*, include_disabled: bool = False) -> list[dict[str, Any]]:
    """列出已发现的 skill 元数据（不含文件正文）。"""
    skills = _loaded()
    return [
        dict(meta)
        for meta in sorted(skills.values(), key=lambda m: m["name"])
        if include_disabled or meta["enabled"]
    ]


def get_skill(name: str) -> dict[str, Any] | None:
    meta = _loaded().get(name)
    return dict(meta) if meta else None


def _resolve_handler(meta: dict[str, Any]):
    from . import skills as skills_mod

    name = meta.get("handler") or ""
    if not name:
        raise ValueError(f"skill {meta['name']} 未配置 handler")
    fn = getattr(skills_mod, name, None)
    if fn is None or not callable(fn):
        raise ValueError(f"skill {meta['name']} 的 handler 不存在：{name}")
    return fn


_RESERVED_PARAMS = ("rules", "settings", "client")


def _prepare(name: str, params: dict[str, Any] | None) -> tuple[Any, dict[str, Any], set[str], dict[str, Any]]:
    """校验 skill 可用性与必填参数，返回 (handler, 透传参数, 签名参数集, 元数据)。"""
    meta = get_skill(name)
    if meta is None:
        raise ValueError(f"未注册的 skill：{name}")
    if not meta["enabled"]:
        raise ValueError(f"skill 已停用：{name}")
    fn = _resolve_handler(meta)
    sig = inspect.signature(fn)
    accepted = set(sig.parameters)
    given = {
        k: v
        for k, v in (params or {}).items()
        if k in accepted and k not in _RESERVED_PARAMS
    }
    for key, parameter in sig.parameters.items():
        if key in _RESERVED_PARAMS:
            continue
        if parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if parameter.default is inspect.Parameter.empty and key not in given:
            raise ValueError(f"skill {name} 缺少必填参数：{key}")
    return fn, given, accepted, meta


def validate_call(name: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """只做校验与参数清洗（不执行 handler），返回将被执行的参数。

    用于异步任务入队前校验：skill 不存在/停用/缺必填参数在提交时就报错，
    不要等后台任务跑起来才失败。
    """
    _fn, given, _accepted, _meta = _prepare(name, params)
    return given


async def run_skill(
    name: str,
    params: dict[str, Any] | None = None,
    *,
    rules: list[dict[str, Any]] | None = None,
    settings: Any = None,
    client: Any = None,
) -> dict[str, Any]:
    """按注册名执行 skill：校验启用状态与必填参数，只透传 handler 接受的参数。"""
    fn, given, accepted, _meta = _prepare(name, params)
    if "rules" in accepted:
        given["rules"] = rules or []
    if "settings" in accepted:
        given["settings"] = settings
    if "client" in accepted:
        given["client"] = client
    return await fn(**given)
