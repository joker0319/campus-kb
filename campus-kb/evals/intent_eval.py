"""意图路由评测：用标注集测 7 类意图的命中率与各类精确率 / 召回率。

为什么需要这一层：多 Agent 的入口是确定性规则 `detect_intent()`，不花模型预算、
同样的问题永远落到同一类任务。但正则边界很脆，改一条规则可能修好一类、弄坏另一类，
只靠零散单测看不出来。这里把「用户原话 → 期望意图」做成标注集，跑一份可对比的基线：

- 每条用例的期望按产品语义标注（而不是按当前正则能匹配到什么）；
- 输出整体命中率、7 类各自的 precision / recall / F1、混淆矩阵、追问子集命中率与错误明细；
- 数据集与评测都是纯离线确定性逻辑，不依赖模型与密钥，适合放进 CI 或提交前自查。

标注口径：
- rules   规范查询（标点、校名、序数、排名口径、称谓、格式等）
- archive 档案检索（档案、历史、沿革、历年、时间线、出处、记载）
- review  稿件校验（检查、校对、审校、复审已有文字或会话草稿）
- write   文章成稿与改稿（写推文/笔记/稿件、起草、润色、改写、换标题）
- plan    内容策划（策划方案、出 N 条选题清单、排期规划）
- topics  选题参谋（往年发过什么、能写什么角度、选题建议）
- chat    自由问答（寒暄、学校事实、通识、闲聊、展开解释）

用法：
    python -m evals.intent_eval
    python -m evals.intent_eval --json
    python -m evals.intent_eval --fail-under 0.85
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable

from api import multi_agent

CASES_PATH = Path(__file__).with_name("intent_cases.json")

KINDS = ("rules", "archive", "review", "write", "plan", "topics", "chat")
LABELS = {
    "rules": "规范查询",
    "archive": "档案检索",
    "review": "稿件校验",
    "write": "文章成稿",
    "plan": "内容策划",
    "topics": "选题参谋",
    "chat": "自由问答",
}


def load_cases(path: str | Path | None = None) -> list[dict[str, Any]]:
    """读取标注集；缺字段、未知意图、重复 id 直接报错，避免静默漏评或标错。"""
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
        question = case.get("question")
        if not isinstance(question, str) or not question.strip():
            raise ValueError(f"用例 {cid} 缺 question")
        expected = case.get("expected")
        if expected not in KINDS:
            raise ValueError(f"用例 {cid} 的 expected 非法：{expected!r}（应为 {'/'.join(KINDS)}）")
        history = case.get("history")
        if history is not None:
            if not isinstance(history, list) or not history:
                raise ValueError(f"用例 {cid} 的 history 必须是非空列表")
            for turn in history:
                if (
                    not isinstance(turn, dict)
                    or turn.get("role") not in ("user", "assistant")
                    or not isinstance(turn.get("content"), str)
                ):
                    raise ValueError(f"用例 {cid} 的 history 轮次非法：{turn!r}")
        draft = case.get("sessionDraft")
        if draft is not None and not isinstance(draft, dict):
            raise ValueError(f"用例 {cid} 的 sessionDraft 必须是对象")
        tags = case.get("tags")
        if tags is not None and not isinstance(tags, list):
            raise ValueError(f"用例 {cid} 的 tags 必须是列表")
    return cases


def _ratio(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def summarize_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """按行结果汇总：整体命中率、各类 P/R/F1、混淆矩阵、追问子集与错误清单。"""
    total = len(rows)
    correct = sum(1 for r in rows if r.get("correct"))

    per_kind: dict[str, dict[str, Any]] = {}
    f1s: list[float] = []
    for kind in KINDS:
        support = sum(1 for r in rows if r.get("expected") == kind)
        predicted = sum(1 for r in rows if r.get("predicted") == kind)
        tp = sum(1 for r in rows if r.get("expected") == kind and r.get("predicted") == kind)
        precision = _ratio(tp, predicted)
        recall = _ratio(tp, support)
        f1 = round(2 * precision * recall / (precision + recall), 4) if precision + recall else 0.0
        per_kind[kind] = {
            "label": LABELS[kind],
            "support": support,
            "predicted": predicted,
            "correct": tp,
            "precision": precision,
            "recall": recall,
            "f1": f1,
        }
        f1s.append(f1)

    confusion: dict[str, dict[str, int]] = {}
    for row in rows:
        expected = str(row.get("expected") or "")
        predicted = str(row.get("predicted") or "")
        bucket = confusion.setdefault(expected, {})
        bucket[predicted] = bucket.get(predicted, 0) + 1

    groups: dict[str, dict[str, Any]] = {}
    for name, predicate in (
        ("single", lambda r: not r.get("followup")),
        ("followup", lambda r: bool(r.get("followup"))),
    ):
        group = [r for r in rows if predicate(r)]
        hit = sum(1 for r in group if r.get("correct"))
        groups[name] = {"cases": len(group), "correct": hit, "accuracy": _ratio(hit, len(group))}

    errors = [
        {
            "id": r.get("id"),
            "question": r.get("question"),
            "expected": r.get("expected"),
            "predicted": r.get("predicted"),
            "review": r.get("reason", ""),
        }
        for r in rows
        if not r.get("correct")
    ]
    return {
        "cases": total,
        "correct": correct,
        "errors": len(errors),
        "accuracy": _ratio(correct, total),
        "macroF1": round(sum(f1s) / len(f1s), 4) if f1s else 0.0,
        "perKind": per_kind,
        "confusion": confusion,
        "byFollowup": groups,
    }


def evaluate(
    cases: list[dict[str, Any]],
    *,
    detector: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """逐条判定意图并打分；detector 可注入，便于单测不依赖真实规则。"""
    detect = detector or multi_agent.detect_intent
    rows: list[dict[str, Any]] = []
    for case in cases:
        kwargs: dict[str, Any] = {}
        if case.get("history"):
            kwargs["history"] = case["history"]
        if case.get("sessionDraft"):
            kwargs["session_draft"] = case["sessionDraft"]
        intent = detect(case["question"], **kwargs) or {}
        expected = str(case["expected"])
        predicted = str(intent.get("kind") or "")
        rows.append({
            "id": case["id"],
            "question": case["question"],
            "expected": expected,
            "expectedLabel": LABELS.get(expected, expected),
            "predicted": predicted,
            "predictedLabel": LABELS.get(predicted, predicted),
            "correct": expected == predicted,
            "followup": bool(intent.get("followup")),
            "usedContext": bool(case.get("history") or case.get("sessionDraft")),
            "confidence": intent.get("confidence"),
            "reason": str(intent.get("reason") or ""),
            "tags": list(case.get("tags") or []),
        })
    summary = summarize_rows(rows)
    return {
        "summary": summary,
        "rows": rows,
        "errors": [r for r in rows if not r["correct"]],
    }


def format_report(report: dict[str, Any]) -> str:
    """终端可读报告：总体命中率、分类指标表与误判明细。"""
    s = report["summary"]
    lines = [
        f"意图路由评测：命中 {s['correct']}/{s['cases']}（{s['accuracy']:.1%}）"
        f"  macro-F1={s['macroF1']:.4f}",
        f"单轮 {s['byFollowup']['single']['correct']}/{s['byFollowup']['single']['cases']}"
        f"（{s['byFollowup']['single']['accuracy']:.1%}）｜"
        f"追问 {s['byFollowup']['followup']['correct']}/{s['byFollowup']['followup']['cases']}"
        f"（{s['byFollowup']['followup']['accuracy']:.1%}）",
        "",
        f"{'意图':<10}{'支持':>4}{'预测':>4}{'命中':>4}{'精确率':>8}{'召回率':>8}{'F1':>8}",
        "-" * 52,
    ]
    for kind in KINDS:
        k = s["perKind"][kind]
        lines.append(
            f"{LABELS[kind]:<10}{k['support']:>6}{k['predicted']:>6}{k['correct']:>6}"
            f"{k['precision']:>10.2f}{k['recall']:>10.2f}{k['f1']:>10.2f}"
        )
    errors = report.get("errors") or []
    if errors:
        lines.append("")
        lines.append(f"误判 {len(errors)} 条：")
        for r in errors:
            lines.append(
                f"  [{r['id']}] {r['question']!r} → 期望 {r['expectedLabel']}，"
                f"实际 {r['predictedLabel']}（{r.get('reason', '')}）"
            )
    return "\n".join(lines)


def print_table(report: dict[str, Any]) -> None:
    """终端明细：与 format_report 一致（含误判列表）。"""
    print(format_report(report))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="多 Agent 意图路由评测")
    parser.add_argument("--cases", help="自定义标注集 JSON")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument("--report", help="把完整结果写成 JSON")
    parser.add_argument("--fail-under", type=float, help="命中率低于此值时退出码为 1")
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
    if args.fail_under is not None and report["summary"]["accuracy"] < args.fail_under:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
