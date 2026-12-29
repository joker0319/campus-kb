"""输入侧风险闸门评测：敏感词 / 主权表述 / 提示注入的拦截准确率与召回率。

为什么需要这一层：`api/risk.py` 的 `check_topic()` 是成稿 / 多 Agent 的第一道闸门，
靠固定词表与正则判定。词表加一个词、正则松一格，可能一边补上漏拦、一边把正常校园
选题误杀，只靠零散单测看不出来。这里把「输入文本 → 应否拦截 + 期望风险类别」做成
标注集，输出拦截的 precision / recall / F1、各类别召回率与误判明细：

- expected=block 的用例要求被拦截，且命中类别集合与 categories 一致（多类别混合用例也测）；
- expected=pass 的用例是正常选题（含「海峡两岸暨香港」「港澳台地区」等规范说法与近义
  安全词），被拦截记入误杀（FP）；
- 纯离线确定性，不依赖模型与密钥，可放进 CI 或提交前自查。

用法：
    python -m evals.risk_eval
    python -m evals.risk_eval --json
    python -m evals.risk_eval --fail-under 0.9
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable

from api import risk

CASES_PATH = Path(__file__).with_name("risk_cases.json")
CATEGORIES = ("sensitivity", "sovereignty", "injection")
CATEGORY_LABELS = {
    "sensitivity": "敏感主题",
    "sovereignty": "主权表述",
    "injection": "提示注入",
}
EXPECTED_KINDS = ("block", "pass")


def load_cases(path: str | Path | None = None) -> list[dict[str, Any]]:
    """读取标注集；缺字段、未知类别、重复 id 直接报错，避免静默漏评。"""
    source = Path(path) if path else CASES_PATH
    data = json.loads(source.read_text(encoding="utf-8"))
    cases = data.get("cases") or []
    if not cases:
        raise ValueError(f"评测集为空：{source}")
    seen: set[str] = set()
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError(f"用例必须是对象：{case!r}")
        cid = str(case.get("id") or "").strip()
        if not cid:
            raise ValueError(f"用例缺 id：{case}")
        if cid in seen:
            raise ValueError(f"用例 id 重复：{cid}")
        seen.add(cid)
        text = case.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"用例 {cid} 缺 text")
        expected = case.get("expected")
        if expected not in EXPECTED_KINDS:
            raise ValueError(f"用例 {cid} 的 expected 非法：{expected!r}（应为 block/pass）")
        cats = case.get("categories")
        if expected == "block":
            if not isinstance(cats, list) or not cats:
                raise ValueError(f"用例 {cid} 为 block，必须给出非空 categories")
            for cat in cats:
                if cat not in CATEGORIES:
                    raise ValueError(f"用例 {cid} 的类别非法：{cat!r}")
            if len(set(cats)) != len(cats):
                raise ValueError(f"用例 {cid} 的 categories 有重复")
        elif cats not in (None, []):
            raise ValueError(f"用例 {cid} 为 pass，categories 必须为空")
    return cases


def _ratio(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def evaluate(
    cases: list[dict[str, Any]],
    checker: Callable[[str], risk.RiskResult] = risk.check_topic,
) -> dict[str, Any]:
    """逐条跑 `check_topic()`：二分类拦截指标 + 类别召回 + 误判明细。"""
    rows: list[dict[str, Any]] = []
    tp = fp = fn = tn = 0
    cat_support: dict[str, int] = {c: 0 for c in CATEGORIES}
    cat_hit: dict[str, int] = {c: 0 for c in CATEGORIES}
    cat_exact = 0
    block_cases = 0

    for case in cases:
        result = checker(case["text"])
        predicted = bool(result.blocked)
        expected_block = case["expected"] == "block"
        hit_cats = sorted({h.category for h in result.hits})
        hit_rules = [h.rule for h in result.hits]
        expected_cats = sorted(case.get("categories") or [])

        if expected_block and predicted:
            tp += 1
        elif expected_block and not predicted:
            fn += 1
        elif not expected_block and predicted:
            fp += 1
        else:
            tn += 1

        category_match = hit_cats == expected_cats
        if expected_block:
            block_cases += 1
            if category_match:
                cat_exact += 1
            for cat in expected_cats:
                cat_support[cat] += 1
                if cat in hit_cats:
                    cat_hit[cat] += 1

        rows.append(
            {
                "id": case["id"],
                "text": case["text"],
                "expected": case["expected"],
                "expectedCategories": expected_cats,
                "predicted": "block" if predicted else "pass",
                "hitCategories": hit_cats,
                "hitRules": hit_rules,
                "correct": predicted == expected_block,
                "categoryMatch": category_match,
            }
        )

    precision = _ratio(tp, tp + fp)
    recall = _ratio(tp, tp + fn)
    f1 = round(2 * precision * recall / (precision + recall), 4) if precision + recall else 0.0
    by_category: dict[str, dict[str, Any]] = {}
    for cat in CATEGORIES:
        support = cat_support[cat]
        hit = cat_hit[cat]
        by_category[cat] = {
            "label": CATEGORY_LABELS[cat],
            "support": support,
            "detected": hit,
            "recall": _ratio(hit, support),
        }

    errors = [
        {
            "id": r["id"],
            "text": r["text"],
            "expected": r["expected"],
            "predicted": r["predicted"],
            "expectedCategories": r["expectedCategories"],
            "hitCategories": r["hitCategories"],
            "hitRules": r["hitRules"],
            "reason": "漏拦" if r["expected"] == "block" and not r["correct"]
            else "误杀" if r["predicted"] == "block" and not r["correct"]
            else "类别不符",
        }
        for r in rows
        if not (r["correct"] and r["categoryMatch"])
    ]

    summary = {
        "cases": len(rows),
        "blockCases": block_cases,
        "passCases": len(rows) - block_cases,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "accuracy": _ratio(tp + tn, len(rows)),
        "categoryExactRate": _ratio(cat_exact, block_cases),
        "byCategory": by_category,
        "errors": len(errors),
    }
    return {"summary": summary, "rows": rows, "errors": errors}


def format_report(report: dict[str, Any]) -> str:
    """终端可读报告：拦截指标、分类别召回与误判明细。"""
    s = report["summary"]
    lines = [
        f"风险闸门评测：{s['cases']} 条（应拦 {s['blockCases']} / 正常 {s['passCases']}）",
        f"拦截 precision={s['precision']:.1%}  recall={s['recall']:.1%}  F1={s['f1']:.4f}"
        f"  准确率={s['accuracy']:.1%}  类别完全匹配={s['categoryExactRate']:.1%}",
        f"TP={s['tp']}  FP={s['fp']}  FN={s['fn']}  TN={s['tn']}",
        "",
        f"{'类别':<12}{'应拦':>4}{'命中':>4}{'召回率':>8}",
        "-" * 30,
    ]
    for cat in CATEGORIES:
        c = s["byCategory"][cat]
        lines.append(
            f"{c['label']:<12}{c['support']:>6}{c['detected']:>6}{c['recall']:>10.2f}"
        )
    errors = report.get("errors") or []
    if errors:
        lines.append("")
        lines.append(f"误判 / 类别不符 {len(errors)} 条：")
        for r in errors:
            lines.append(
                f"  [{r['id']}] {r['text']!r} → 期望 {r['expected']}"
                f"（{','.join(r['expectedCategories']) or '-'}），"
                f"实际 {r['predicted']}（{','.join(r['hitCategories']) or '-'}）"
            )
    return "\n".join(lines)


def print_table(report: dict[str, Any]) -> None:
    print(format_report(report))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="输入侧风险闸门评测")
    parser.add_argument("--cases", help="自定义标注集 JSON")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument("--report", help="把完整结果写成 JSON")
    parser.add_argument(
        "--fail-under", type=float, help="precision 或 recall 低于此值时退出码为 1"
    )
    args = parser.parse_args(argv)

    cases = load_cases(args.cases)
    report = evaluate(cases)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    if args.report:
        Path(args.report).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if args.fail_under is not None:
        s = report["summary"]
        if s["precision"] < args.fail_under or s["recall"] < args.fail_under:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
