"""校稿/检索域服务：规则清单、命中转换、稿件校稿、docx 报告与导出。"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import quote

# checker.py 在项目根目录（api/services/ 上三级）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import checker  # noqa: E402
from .. import docx_io  # noqa: E402
from ..schemas import (  # noqa: E402
    Counts,
    Finding,
    ReviewFileResponse,
    ReviewRequest,
    ReviewResponse,
    RuleOut,
    RulesResponse,
)


def source_by_id() -> dict[str, str]:
    """规则 id → 所属规范文件名与章节（rules/*.json 的顶层 source）。"""
    out: dict[str, str] = {}
    for p in sorted(checker.RULES_DIR.glob("*.json")):
        data = json.loads(p.read_text(encoding="utf-8"))
        for r in data.get("rules", []):
            out[r["id"]] = data.get("source", p.stem)
    return out


def list_rules_payload(engine: tuple[list[dict], list[str]]) -> RulesResponse:
    rules, skipped = engine
    sources = source_by_id()
    out = [
        RuleOut(
            id=r["id"],
            category=r["category"],
            severity=r["severity"],
            type=r["type"],
            desc=r["desc"],
            suggestion=r.get("suggestion", ""),
            source=sources.get(r["id"], ""),
            file=sources.get(r["id"], "").split("｜")[0],
        )
        for r in rules
    ]
    return RulesResponse(total=len(out), skipped=skipped, rules=out)


def to_findings(findings: list[dict]) -> tuple[list[Finding], Counts]:
    """引擎 finding → API Finding + 计数；稳定 key 的规则集中在一处。"""
    seen: Counter = Counter()
    out: list[Finding] = []
    for f in findings:
        seen[(f["rule_id"], f["line"])] += 1
        n = seen[(f["rule_id"], f["line"])]
        # 同规则同线多次命中（如一段里错多个词）追加 -2/-3
        key = f"{f['rule_id']}@{f['line']}" if n == 1 else f"{f['rule_id']}@{f['line']}-{n}"
        out.append(
            Finding(
                key=key,
                ruleId=f["rule_id"],
                severity=f["severity"],
                line=f["line"],
                message=f["message"],
                excerpt=f["excerpt"],
                suggestion=f.get("suggestion", ""),
                hit=f.get("hit", ""),
            )
        )
    sev = Counter(f["severity"] for f in findings)
    return out, Counts(
        total=len(findings),
        error=sev["error"],
        warn=sev["warn"],
        info=sev["info"],
    )


def run_review(req: ReviewRequest, engine: tuple[list[dict], list[str]]) -> ReviewResponse:
    rules, _skipped = engine
    findings = checker.run(req.content, rules, mode=req.mode)
    applied = sum(1 for r in rules if not r.get("context") or req.mode == "submission")
    out, counts = to_findings(findings)
    return ReviewResponse(findings=out, counts=counts, ruleCount=applied)


def run_review_file(
    filename: str, data: bytes, engine: tuple[list[dict], list[str]]
) -> ReviewFileResponse:
    """docx 字节 → 纯文本 → 发前检查 → 命中与 Markdown 报告；文件不合规抛 ValueError。"""
    if not filename.lower().endswith(".docx"):
        raise ValueError("仅支持 .docx 文件")
    if len(data) > 20 * 1024 * 1024:
        raise ValueError("文件超过 20MB 限制")
    text = docx_io.extract_text(data)
    rules = engine[0]
    findings = checker.run(text, rules, mode="submission")
    applied = len(rules)  # submission 模式全量规则生效
    out, counts = to_findings(findings)
    report = docx_io.build_report(filename, findings, applied)
    return ReviewFileResponse(
        filename=filename,
        text=text,
        findings=out,
        counts=counts,
        ruleCount=applied,
        report=report,
    )


def export_docx_file(content: str, title: str) -> tuple[bytes, str]:
    """生成 .docx 字节流与下载文件名（UTF-8 编码交给路由拼响应头）。"""
    data = docx_io.build_docx(content, title)
    name = (title.strip() or "稿件")[:60] + ".docx"
    return data, quote(name)
