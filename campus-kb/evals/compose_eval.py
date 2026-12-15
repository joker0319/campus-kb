"""成稿质量评测：三类选题跑真实成稿，按可自动判定的指标打分。

为什么需要这一层：检索有 rag_eval 锁定基线，但成稿质量一直靠人肉看一篇稿子判断
「好像好点了」。这无法回答「改动是全局变好还是这边好那边坏」。本集把「能不能直接发」
拆成可计算的项目：规范错误、通稿动词、段落/字数区间、引用覆盖率、无据的硬事实。

用法：
    cd campus-kb
    python -m evals.compose_eval                 # 跑全部用例
    python -m evals.compose_eval --case openday-xhs
    python -m evals.compose_eval --report /tmp/compose_baseline.json
    python -m evals.compose_eval --fail-under 0.7   # 通过率低于阈值退出码 1

注意：每条用例都会真实调用模型，默认串行；耗时为每条 20–60 秒。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any

import checker

from api import compose, deepseek, xhs_account

CASES_PATH = Path(__file__).with_name("compose_cases.json")

# 通稿动词：小红书要求归零，公众号允许少量（报道体裁本身需要）
PRESS_VERBS = ("举行", "召开", "举办", "隆重", "圆满", "出席", "致辞")

_SENT_SPLIT = re.compile(r"[。！？!?\n]")
_HAN = re.compile(r"[\u4e00-\u9fff]")
# 硬事实不只有阿拉伯数字：中文稿里「五万人次」「四十一位学者」极常见，
# 只认 \d 会漏掉一半需要核实的数字。但「第一次」「首届」这类序数/虚指不是
# 具体数量，必须排除，否则开场白会被误判成无据硬事实。
_CN_QUANTITY = "二三四五六七八九十百千万亿两"
_HAS_DIGIT = re.compile(
    rf"\d|[{_CN_QUANTITY}]+(?:万|千|百|亿|个|位|名|人|年|月|日|次|场|项|所|家|篇|张|门|届|岁)"
    rf"|一(?:十|百|千|万)[{_CN_QUANTITY}]*"
)


def load_cases(path: str | Path | None = None) -> list[dict[str, Any]]:
    """读取评测集；缺字段直接报错，避免静默漏评。"""
    source = Path(path) if path else CASES_PATH
    data = json.loads(source.read_text(encoding="utf-8"))
    cases = data.get("cases") or []
    if not cases:
        raise ValueError(f"评测集为空：{source}")
    for case in cases:
        for key in ("id", "topic", "platform", "expect"):
            if not case.get(key):
                raise ValueError(f"用例缺 {key}：{case}")
    return cases


def evaluate(case: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """把一次成稿折算成指标与通过判定。"""
    article = result.get("article") or {}
    paragraphs = [
        p for sec in article.get("sections") or [] for p in sec.get("paragraphs") or []
    ]
    body = "".join(p.get("text") or "" for p in paragraphs)
    plain = (result.get("plain") or "") + (result.get("markdown") or "")

    chars = len(_HAN.findall(body))
    press = sum(body.count(w) for w in PRESS_VERBS)
    sentences = [s for s in _SENT_SPLIT.split(body) if len(s.strip()) > 3]
    avg_sentence = round(sum(len(s) for s in sentences) / len(sentences), 1) if sentences else 0

    cited = sum(1 for p in paragraphs if p.get("cites"))
    coverage = round(cited / len(paragraphs), 2) if paragraphs else 0.0

    # 含数字却没有引用的段落 = 可能编造的硬事实，最容易在发布时出事
    unsupported = [
        (p.get("text") or "")[:40]
        for p in paragraphs
        if _HAS_DIGIT.search(p.get("text") or "") and not p.get("cites")
    ]

    banned_hits = [w for w in xhs_account.load()["banned"] if w and w in plain]

    # 信息点：每条 keyFacts 允许用 | 给多个写法，任一命中即算。
    # 只测字数不测信息，会放过「字数够但关键事实没写」的薄稿。
    key_facts = [k for k in case.get("keyFacts") or [] if k]
    key_hit = [k for k in key_facts if any(alt and alt in body for alt in k.split("|"))]
    key_rate = round(len(key_hit) / len(key_facts), 2) if key_facts else 1.0
    key_missed = [k for k in key_facts if k not in key_hit]

    # 有据段落占比：不只看「引用覆盖率」，还要看 mode。
    # 公众号要求逐段有据（grounded）；小红书允许通识段，但要有事实支撑。
    # 只认 mode 太粗（一段无据即 general），所以按有据段落比例判。
    grounded = sum(1 for p in paragraphs if p.get("cites"))
    grounded_rate = round(grounded / len(paragraphs), 2) if paragraphs else 0.0
    mode = (result.get("citations") or {}).get("mode", "")

    review = result.get("review") or {}
    errors = review.get("counts", {}).get("error", 0)
    findings = [
        f"[{f.get('ruleId')}] {f.get('message')}"
        for f in review.get("findings") or []
        if f.get("severity") == "error"
    ][:3]
    # mustMention 与 keyFacts 同规则：用 | 写同义写法时任一命中即算，
    # 否则「宠物|萌宠|羊驼」整串永远匹配不上，会把合格稿误杀
    missing = [
        w for w in case.get("mustMention") or []
        if not any(alt and alt in body for alt in w.split("|"))
    ]

    expect = case["expect"]
    lo_p, hi_p = expect["paragraphs"]
    lo_c, hi_c = expect["chars"]
    checks = {
        "段数": lo_p <= len(paragraphs) <= hi_p,
        "字数": lo_c <= chars <= hi_c,
        "通稿动词": press <= expect["maxPressVerbs"],
        "规范错误": errors <= expect["maxErrors"],
        "禁用词": len(banned_hits) <= expect["maxBanned"],
        "引用覆盖": coverage >= expect["minCitationCoverage"],
        "信息点": key_rate >= expect.get("minKeyFacts", 1.0),
        "无据硬事实": len(unsupported) <= expect.get("maxUnsupportedFacts", 0),
        "必要信息": not missing,
        "有据比例": grounded_rate >= expect.get("minGroundedRate", 1.0),
    }

    return {
        "id": case["id"],
        "category": case.get("category", ""),
        "platform": case["platform"],
        "paragraphs": len(paragraphs),
        "chars": chars,
        "pressVerbs": press,
        "avgSentence": avg_sentence,
        "coverage": coverage,
        "groundedRate": grounded_rate,
        "mode": mode,
        "keyRate": key_rate,
        "keyMissed": key_missed,
        "unsupportedFacts": unsupported,
        "bannedHits": banned_hits,
        "errors": errors,
        "errorsDetail": findings,
        "missing": missing,
        "checks": checks,
        "passed": all(checks.values()),
        "style": (result.get("style") or {}).get("name", ""),
        "mode": (result.get("citations") or {}).get("mode", ""),
    }


async def run_case(case: dict[str, Any], rules: list[dict], settings: Any) -> dict[str, Any]:
    result = await compose.compose_article(
        case["topic"], rules, settings=settings,
        style=case.get("style", "auto"), platform=case["platform"],
    )
    return evaluate(case, result)


def _print_table(rows: list[dict[str, Any]]) -> None:
    head = f"{'用例':<18}{'平台':<7}{'段':>3}{'字':>5}{'通稿':>4}{'句长':>5}{'覆盖':>6}{'有据':>6}{'信息':>6}{'错':>3}  结果"
    print(head)
    print("-" * len(head))
    for r in rows:
        mark = "PASS" if r["passed"] else "FAIL"
        failed = "、".join(k for k, ok in r["checks"].items() if not ok)
        print(
            f"{r['id']:<18}{r['platform']:<7}{r['paragraphs']:>3}{r['chars']:>5}"
            f"{r['pressVerbs']:>4}{r['avgSentence']:>5}{r['coverage']:>6}"
            f"{r.get('groundedRate', 1):>6}{r.get('keyRate', 1):>6}{r['errors']:>3}  {mark}"
            + (f"  ({failed})" if failed else "")
        )
        if r["unsupportedFacts"]:
            print(f"    无据硬事实 {len(r['unsupportedFacts'])} 段：{r['unsupportedFacts'][0]}…")
        if r.get("errorsDetail"):
            print(f"    规范错误：{r['errorsDetail'][0]}")
        if r.get("keyMissed"):
            print(f"    信息点缺失：{'、'.join(r['keyMissed'])}")
        if r["bannedHits"]:
            print(f"    禁用词命中：{'、'.join(r['bannedHits'])}")


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(rows)
    passed = sum(1 for r in rows if r["passed"])
    return {
        "cases": total,
        "passed": passed,
        "passRate": round(passed / total, 3) if total else 0.0,
        "avgSentence": round(sum(r["avgSentence"] for r in rows) / total, 1) if total else 0,
        "totalUnsupportedFacts": sum(len(r["unsupportedFacts"]) for r in rows),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="成稿质量评测")
    parser.add_argument("--cases", help="自定义评测集 JSON")
    parser.add_argument("--case", action="append", help="只跑指定 id，可重复")
    parser.add_argument("--report", help="把完整结果写成 JSON")
    parser.add_argument("--fail-under", type=float, help="通过率低于此值时退出码 1")
    args = parser.parse_args(argv)

    cases = load_cases(args.cases)
    if args.case:
        wanted = set(args.case)
        cases = [c for c in cases if c["id"] in wanted]
        if not cases:
            print(f"没有匹配的用例：{', '.join(args.case)}", file=sys.stderr)
            return 2

    settings = deepseek.get_settings()
    if not settings.configured:
        print("未配置 DEEPSEEK_API_KEY，无法评测成稿质量", file=sys.stderr)
        return 2
    rules, _ = checker.load_rules()

    rows: list[dict[str, Any]] = []
    for case in cases:
        print(f"→ {case['id']} …", flush=True)
        try:
            rows.append(asyncio.run(run_case(case, rules, settings)))
        except Exception as exc:  # 单条失败不中断整轮评测
            rows.append({
                "id": case["id"], "category": case.get("category", ""),
                "platform": case["platform"], "paragraphs": 0, "chars": 0,
                "pressVerbs": 0, "avgSentence": 0, "coverage": 0,
                "unsupportedFacts": [], "bannedHits": [], "errors": 0,
                "missing": [], "checks": {"执行": False}, "passed": False,
                "groundedRate": 0.0, "mode": "",
                "error": str(exc),
            })

    print()
    _print_table(rows)
    summary = summarize(rows)
    print(
        f"\n通过 {summary['passed']}/{summary['cases']}"
        f"（{summary['passRate']:.0%}）｜平均句长 {summary['avgSentence']}"
        f"｜无据硬事实 {summary['totalUnsupportedFacts']} 段"
    )

    if args.report:
        Path(args.report).write_text(
            json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"报告已写入 {args.report}")

    if args.fail_under is not None and summary["passRate"] < args.fail_under:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
