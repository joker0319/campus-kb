"""评测总入口：一条命令跑完成稿 / 检索 / 意图 / 风险 / 回答有据性 / 评审 / A/B 评测，输出统一汇总与报告。

平台化第三步：把散落的评测脚本（compose_eval / rag_eval / judge_eval / skill_ab_eval / intent_eval /
risk_eval / answer_eval）收进统一 runner。

设计取舍：
- 只做「编排 + 汇总 + 落报告」，评测逻辑仍由各 eval 模块负责，
  避免把两套判定规则复制一份漂移。
- 检索评测在没有语料时（CI 干净检出）自动跳过；成稿/评审评测在模型未配置时跳过
  （未设密钥且 provider 不是 mock；与 compose_eval 原有行为一致）；
  意图 / 风险闸门 / 回答有据性评测纯离线确定性、始终可跑。
- 报告写到 data/eval-reports/<时间戳>.json，便于和历史对比；gitignore 已忽略 data/。
- evaluate_* 接受传进来的行结果，便于单测不调真实模型/语料。

用法：
    cd campus-kb
    python -m evals.runner                    # 一键跑 compose + rag + intent + risk + answer（judge/ab 需显式 --only）
    python -m evals.runner --only compose     # 只跑成稿
    python -m evals.runner --only rag --mode keyword
    python -m evals.runner --only intent      # 只跑意图路由（离线确定性）
    python -m evals.runner --only risk        # 只跑输入侧风险闸门（离线确定性）
    python -m evals.runner --only answer      # 只跑助手回答有据性（离线确定性）
    python -m evals.runner --only judge       # 成稿 + 评审模型打分（不依赖 compose 报告）
    python -m evals.runner --only ab          # 三个 skill 的 A/B 成对盲评 + 符号检验
    python -m evals.runner --json             # 输出机器可读
    python -m evals.runner --markdown         # 额外打印可直接贴进 README 的指标汇总表
    python -m evals.runner --fail-under 0.7   # 任一项低于阈值退出码 1
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from evals import (
    answer_eval,
    compose_eval,
    intent_eval,
    judge_eval,
    rag_eval,
    risk_eval,
    skill_ab_eval,
)

CASES = ("compose", "rag", "judge", "ab", "intent", "risk", "answer")
# 默认跑 compose + rag + intent + risk + answer：intent / risk / answer 纯离线确定性，永远可跑；
# judge / ab 会自己再成稿一遍（双倍生成成本），显式 --only 才跑
DEFAULT_SUITES = ("compose", "rag", "intent", "risk", "answer")


def reports_dir() -> Path:
    base = os.environ.get("CAMPUS_DATA_DIR")
    return (Path(base) if base else Path(__file__).resolve().parent.parent / "data") / "eval-reports"


def list_cases(suite: str) -> list[dict[str, Any]]:
    """读评测集元信息（不跑模型/检索），用于汇报与空集判断。"""
    if suite == "compose":
        return compose_eval.load_cases()
    if suite == "rag":
        return rag_eval.load_cases()
    if suite == "judge":
        return judge_eval.load_cases()
    if suite == "ab":
        return skill_ab_eval.load_cases()
    if suite == "intent":
        return intent_eval.load_cases()
    if suite == "risk":
        return risk_eval.load_cases()
    if suite == "answer":
        return answer_eval.load_cases()
    raise ValueError(f"未知评测套件：{suite}")


def summarize_compose(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """成稿评测汇总：通过率 + 常见失败项统计（失败原因归因）。"""
    total = len(rows)
    passed = sum(1 for r in rows if r.get("passed"))
    fail_reasons: dict[str, int] = {}
    for r in rows:
        for name, ok in (r.get("checks") or {}).items():
            if not ok:
                fail_reasons[name] = fail_reasons.get(name, 0) + 1
    return {
        "suite": "compose",
        "cases": total,
        "passed": passed,
        "failed": total - passed,
        "passRate": round(passed / total, 3) if total else 0.0,
        "failReasons": fail_reasons,
    }


def summarize_rag(report: dict[str, Any]) -> dict[str, Any]:
    s = report.get("summary") or {}
    return {
        "suite": "rag",
        "cases": s.get("cases", 0),
        "hits": s.get("hits", 0),
        "hit_at_k": s.get("hit_at_k", 0.0),
        "mrr": s.get("mrr", 0.0),
        "degraded": s.get("degraded", True),
        "mode": s.get("mode", ""),
    }


def _run_compose(topic: str = "") -> dict[str, Any]:
    """跑成稿评测；缺密钥返回 skipped 说明而不是失败。"""
    from api import deepseek

    settings = deepseek.get_settings()
    if not settings.configured:
        return {"suite": "compose", "status": "skipped", "reason": "未配置 DEEPSEEK_API_KEY"}
    cases = compose_eval.load_cases()
    import checker

    rules, _ = checker.load_rules()
    rows: list[dict[str, Any]] = []
    for case in cases:
        print(f"→ compose/{case['id']} …", flush=True)
        try:
            rows.append(asyncio.run(compose_eval.run_case(case, rules, settings)))
        except Exception as exc:  # 单条失败不中断整轮
            rows.append({"id": case["id"], "passed": False, "checks": {"执行": False}, "error": str(exc)})
    summary = summarize_compose(rows)
    return {"suite": "compose", "status": "ran", "summary": summary, "rows": rows}


def _run_rag(mode: str = "keyword", k: int = 5) -> dict[str, Any]:
    """跑检索评测；没有语料时跳过（CI 干净检出）。"""
    from api.search import SCOPE_PUBLIC, corpus_dir, load_corpus

    try:
        docs = load_corpus(str(corpus_dir()), SCOPE_PUBLIC)
    except Exception:
        docs = []
    if not docs:
        return {"suite": "rag", "status": "skipped", "reason": "本地无语料（CI 干净检出）"}
    cases = rag_eval.load_cases()
    rag_eval.validate_cases(cases)
    report = rag_eval.evaluate(cases, mode=mode, k=k)
    return {"suite": "rag", "status": "ran", "summary": summarize_rag(report), "rows": report.get("rows", [])}


def _run_intent() -> dict[str, Any]:
    """跑意图路由评测：纯离线规则判定，不依赖模型与语料。"""
    cases = intent_eval.load_cases()
    report = intent_eval.evaluate(cases)
    intent_eval.print_table(report)
    s = report["summary"]
    summary = {
        "suite": "intent",
        "cases": s["cases"],
        "correct": s["correct"],
        "accuracy": s["accuracy"],
        "macroF1": s["macroF1"],
        "errors": s["errors"],
    }
    return {
        "suite": "intent",
        "status": "ran",
        "summary": summary,
        "rows": report["rows"],
        "misfires": report["errors"],
    }


def _run_risk() -> dict[str, Any]:
    """跑输入侧风险闸门评测：纯离线规则判定，不依赖模型与语料。"""
    cases = risk_eval.load_cases()
    report = risk_eval.evaluate(cases)
    risk_eval.print_table(report)
    s = report["summary"]
    summary = {
        "suite": "risk",
        "cases": s["cases"],
        "precision": s["precision"],
        "recall": s["recall"],
        "f1": s["f1"],
        "accuracy": s["accuracy"],
        "falsePositives": s["fp"],
        "falseNegatives": s["fn"],
        "categoryExactRate": s["categoryExactRate"],
    }
    return {
        "suite": "risk",
        "status": "ran",
        "summary": summary,
        "rows": report["rows"],
        "errors": report["errors"],
    }


def _run_answer() -> dict[str, Any]:
    """跑助手回答有据性评测：纯离线确定性检查，不依赖模型与密钥。"""
    cases = answer_eval.load_cases()
    answer_eval.validate_cases(cases)
    report = answer_eval.evaluate(cases)
    answer_eval.print_table(report)
    s = report["summary"]
    summary = {
        "suite": "answer",
        "cases": s["cases"],
        "passed": s["passed"],
        "passRate": s["passRate"],
        "citationValidity": s["citationValidity"],
        "supportRate": s["supportRate"],
        "factCitationRate": s["factCitationRate"],
        "issuePrecision": s["issuePrecision"],
        "issueRecall": s["issueRecall"],
        "issueF1": s["issueF1"],
    }
    return {
        "suite": "answer",
        "status": "ran",
        "summary": summary,
        "rows": report["rows"],
        "errors": report["errors"],
    }


def _run_judge() -> dict[str, Any]:
    """跑成稿 + 评审：每条用例成稿一次，再由评审模型按维度打分；缺模型配置时跳过。"""
    from api import deepseek

    settings = deepseek.get_settings()
    if not settings.configured:
        return {"suite": "judge", "status": "skipped", "reason": "未配置模型（设置 CAMPUS_AI_PROVIDER=mock 可离线演示）"}
    cases = judge_eval.load_cases()
    import checker

    rules, _ = checker.load_rules()
    rows: list[dict[str, Any]] = []
    for case in cases:
        print(f"→ judge/{case['id']} …", flush=True)
        try:
            rows.append(asyncio.run(judge_eval.run_case(case, rules, settings)))
        except Exception as exc:  # 单条失败不中断整轮
            rows.append({
                "id": case["id"], "category": case.get("category", ""),
                "platform": case["platform"], "judgment": None,
                "passed": False, "error": str(exc),
            })
    judge_eval.print_table(rows)
    summary = judge_eval.summarize(rows)
    return {"suite": "judge", "status": "ran", "summary": summary, "rows": rows}


def _run_ab() -> dict[str, Any]:
    """跑三个 skill 的 A/B 成对盲评：每条同题各生成两版，盲评比胜负后做符号检验。"""
    from api import deepseek

    settings = deepseek.get_settings()
    if not settings.configured:
        return {"suite": "ab", "status": "skipped", "reason": "未配置模型（设置 CAMPUS_AI_PROVIDER=mock 可离线演示）"}
    cases = skill_ab_eval.load_cases()
    import checker

    rules, _ = checker.load_rules()
    rows: list[dict[str, Any]] = []
    for case in cases:
        print(f"→ ab/{case['id']} …", flush=True)
        try:
            rows.append(asyncio.run(skill_ab_eval.run_case(case, rules, settings)))
        except Exception as exc:  # 单条失败不中断整轮
            rows.append({
                "id": case["id"], "skill": case["skill"], "label": case.get("label", ""),
                "winner": None, "error": str(exc),
            })
    skill_ab_eval.print_table(rows)
    summary = skill_ab_eval.summarize(rows)
    return {"suite": "ab", "status": "ran", "summary": summary, "rows": rows}


def run_suite(suite: str, *, run_compose: Callable[..., dict] = _run_compose,
              run_rag: Callable[..., dict] = _run_rag,
              run_judge: Callable[..., dict] = _run_judge,
              run_ab: Callable[..., dict] = _run_ab,
              run_intent: Callable[..., dict] = _run_intent,
              run_risk: Callable[..., dict] = _run_risk,
              run_answer: Callable[..., dict] = _run_answer,
              mode: str = "keyword") -> dict[str, Any]:
    """执行一个套件；函数可注入便于单测。"""
    if suite == "compose":
        return run_compose()
    if suite == "rag":
        return run_rag(mode=mode)
    if suite == "judge":
        return run_judge()
    if suite == "ab":
        return run_ab()
    if suite == "intent":
        return run_intent()
    if suite == "risk":
        return run_risk()
    if suite == "answer":
        return run_answer()
    raise ValueError(f"未知评测套件：{suite}")


def build_report(results: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总总报告：各套件结果 + 总判定（可跑项都通过）。"""
    ran = [r for r in results if r.get("status") == "ran"]
    skipped = [r for r in results if r.get("status") == "skipped"]
    overall = {
        "ran": [r["suite"] for r in ran],
        "skipped": [r["suite"] for r in skipped],
        "composePassRate": next(
            (r["summary"]["passRate"] for r in ran if r["suite"] == "compose"), None
        ),
        "ragHitAtK": next((r["summary"]["hit_at_k"] for r in ran if r["suite"] == "rag"), None),
        "judgePassRate": next(
            (r["summary"]["passRate"] for r in ran if r["suite"] == "judge"), None
        ),
        "abBWinRate": next(
            (r["summary"]["bWinRate"] for r in ran if r["suite"] == "ab"), None
        ),
        "abPValue": next(
            (r["summary"]["pValue"] for r in ran if r["suite"] == "ab"), None
        ),
        "abSignificant": next(
            (r["summary"]["significant"] for r in ran if r["suite"] == "ab"), None
        ),
        "intentAccuracy": next(
            (r["summary"]["accuracy"] for r in ran if r["suite"] == "intent"), None
        ),
        "intentMacroF1": next(
            (r["summary"]["macroF1"] for r in ran if r["suite"] == "intent"), None
        ),
        "riskPrecision": next(
            (r["summary"].get("precision") for r in ran if r["suite"] == "risk"), None
        ),
        "riskRecall": next(
            (r["summary"].get("recall") for r in ran if r["suite"] == "risk"), None
        ),
        "riskAccuracy": next(
            (r["summary"].get("accuracy") for r in ran if r["suite"] == "risk"), None
        ),
        "answerPassRate": next(
            (r["summary"].get("passRate") for r in ran if r["suite"] == "answer"), None
        ),
        "answerCitationValidity": next(
            (r["summary"].get("citationValidity") for r in ran if r["suite"] == "answer"), None
        ),
        "answerSupportRate": next(
            (r["summary"].get("supportRate") for r in ran if r["suite"] == "answer"), None
        ),
        "answerFactCitationRate": next(
            (r["summary"].get("factCitationRate") for r in ran if r["suite"] == "answer"), None
        ),
    }
    return {
        "at": datetime.now(timezone.utc).isoformat(),
        "results": results,
        "overall": overall,
    }


def print_summary(report: dict[str, Any]) -> None:
    print("\n=== 评测汇总 ===")
    for r in report["results"]:
        if r.get("status") == "skipped":
            print(f"- {r['suite']}: 跳过（{r.get('reason', '')}）")
            continue
        s = r.get("summary") or {}
        if r["suite"] == "compose":
            print(
                f"- compose: 通过 {s.get('passed')}/{s.get('cases')}"
                f"（{s.get('passRate', 0):.0%}）"
                + (f"｜失败项 {s['failReasons']}" if s.get("failReasons") else "")
            )
        elif r["suite"] == "rag":
            print(
                f"- rag: hit@k={s.get('hit_at_k', 0):.1%} MRR={s.get('mrr', 0):.4f}"
                f"（{s.get('hits')}/{s.get('cases')}，模式 {s.get('mode')}）"
            )
        elif r["suite"] == "ab":
            parts = [
                f"- ab: B 胜 {s.get('bWins')} / A 胜 {s.get('aWins')} / 平 {s.get('ties')}"
                f"（有效 {s.get('decided')} 对，B 胜率 {s.get('bWinRate', 0):.0%}）"
                f"｜符号检验 p={s.get('pValue')} {'显著' if s.get('significant') else '不显著'}"
            ]
            for skill in skill_ab_eval.SKILLS:
                t = (s.get("bySkill") or {}).get(skill) or {}
                parts.append(
                    f"    · {skill_ab_eval.SKILL_NAMES[skill]}：B {t.get('bWins')} / A {t.get('aWins')}"
                    f" / 平 {t.get('ties')}，p={t.get('pValue')}"
                )
            if s.get("errors"):
                parts.append(f"    · 执行失败 {s['errors']} 条")
            print("\n".join(parts))
        elif r["suite"] == "intent":
            print(
                f"- intent: 命中 {s.get('correct')}/{s.get('cases')}"
                f"（{s.get('accuracy', 0):.1%}）macro-F1={s.get('macroF1', 0):.4f}"
                + (f"｜误判 {s['errors']} 条" if s.get("errors") else "")
            )
        elif r["suite"] == "risk":
            print(
                f"- risk: precision={s.get('precision', 0):.1%}"
                f" recall={s.get('recall', 0):.1%} F1={s.get('f1', 0):.4f}"
                f"（{s.get('cases')} 条，误杀 {s.get('falsePositives')} / 漏拦 {s.get('falseNegatives')}）"
            )
        elif r["suite"] == "answer":
            print(
                f"- answer: 案例通过 {s.get('passed')}/{s.get('cases')}"
                f"（{s.get('passRate', 0):.0%}）引用有效率 {s.get('citationValidity', 0):.1%}"
                f" 有据率 {s.get('supportRate', 0):.1%}"
                f" 硬事实引用率 {s.get('factCitationRate', 0):.1%}"
            )
        else:
            dims = " ".join(
                f"{judge_eval.DIMENSION_LABELS[d]} {s.get('meanScores', {}).get(d, 0):.2f}"
                for d in judge_eval.DIMENSIONS
            )
            print(
                f"- judge: 通过 {s.get('passed')}/{s.get('cases')}"
                f"（{s.get('passRate', 0):.0%}）均分 {s.get('meanOverall', 0):.2f}｜{dims}"
                + (f"｜标签 {s['failureTags']}" if s.get("failureTags") else "")
            )


def markdown_summary(report: dict[str, Any]) -> str:
    """把总报告压成一张 Markdown 指标表，便于贴进 README 基线。"""
    lines = ["| 评测套件 | 关键指标 | 结果 |", "|---|---|---|"]
    for r in report.get("results") or []:
        suite = r.get("suite", "")
        if r.get("status") == "skipped":
            lines.append(f"| {suite} | — | 跳过：{r.get('reason', '')} |")
            continue
        s = r.get("summary") or {}
        if suite == "compose":
            lines.append(
                f"| compose | 通过率 | {s.get('passed')}/{s.get('cases')}（{s.get('passRate', 0):.0%}） |"
            )
        elif suite == "rag":
            lines.append(
                f"| rag | hit@k / MRR | {s.get('hit_at_k', 0):.1%} / {s.get('mrr', 0):.4f}（{s.get('mode', '')}） |"
            )
        elif suite == "intent":
            lines.append(
                f"| intent | 命中率 / macro-F1 | {s.get('accuracy', 0):.1%} / {s.get('macroF1', 0):.4f} |"
            )
        elif suite == "risk":
            lines.append(
                f"| risk | precision / recall / F1 | {s.get('precision', 0):.1%} / {s.get('recall', 0):.1%} / {s.get('f1', 0):.4f} |"
            )
        elif suite == "answer":
            lines.append(
                f"| answer | 案例通过率 | {s.get('passed')}/{s.get('cases')}（{s.get('passRate', 0):.0%}） |"
            )
            lines.append(
                f"| answer | 引用有效率 / 有据率 / 硬事实引用率 | {s.get('citationValidity', 0):.1%} / {s.get('supportRate', 0):.1%} / {s.get('factCitationRate', 0):.1%} |"
            )
        elif suite == "judge":
            lines.append(
                f"| judge | 通过率 | {s.get('passed')}/{s.get('cases')}（{s.get('passRate', 0):.0%}） |"
            )
        elif suite == "ab":
            lines.append(
                f"| ab | B 胜率 / p 值 | {s.get('bWinRate', 0):.0%} / {s.get('pValue')} |"
            )
    return "\n".join(lines)


def write_report(report: dict[str, Any], at: datetime | None = None) -> Path:
    d = reports_dir()
    d.mkdir(parents=True, exist_ok=True)
    stamp = (at or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%S")
    path = d / f"{stamp}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def below_threshold(report: dict[str, Any], fail_under: float | None) -> bool:
    if fail_under is None:
        return False
    o = report.get("overall") or {}
    if o.get("composePassRate") is not None and o["composePassRate"] < fail_under:
        return True
    if o.get("ragHitAtK") is not None and o["ragHitAtK"] < fail_under:
        return True
    if o.get("judgePassRate") is not None and o["judgePassRate"] < fail_under:
        return True
    if o.get("intentAccuracy") is not None and o["intentAccuracy"] < fail_under:
        return True
    if o.get("riskPrecision") is not None and o["riskPrecision"] < fail_under:
        return True
    if o.get("riskRecall") is not None and o["riskRecall"] < fail_under:
        return True
    if o.get("answerPassRate") is not None and o["answerPassRate"] < fail_under:
        return True
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="评测总入口（compose + rag + judge）")
    parser.add_argument("--only", choices=CASES, help="只跑某一套件")
    parser.add_argument("--mode", default="keyword", choices=["hybrid", "keyword", "semantic"])
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument("--markdown", action="store_true", help="额外打印 Markdown 指标汇总表")
    parser.add_argument("--fail-under", type=float, help="任一套件指标低于此值时退出码 1")
    parser.add_argument("--no-report", action="store_true", help="不写报告文件")
    args = parser.parse_args(argv)

    suites = [args.only] if args.only else list(DEFAULT_SUITES)
    results: list[dict[str, Any]] = []
    for suite in suites:
        print(f"\n### {suite} ###", flush=True)
        results.append(run_suite(suite, mode=args.mode))

    report = build_report(results)
    if not args.json:
        print_summary(report)
        if args.markdown:
            print("\n=== 指标汇总（Markdown） ===")
            print(markdown_summary(report))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    if not args.no_report:
        path = write_report(report)
        if not args.json:
            print(f"报告已写入 {path}")
    if below_threshold(report, args.fail_under):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
