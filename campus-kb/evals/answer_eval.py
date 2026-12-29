"""助手回答有据性评测：引用是否存在于素材、结论是否被素材支持。

为什么需要这一层：多 Agent 的自由问答会带 `[S1]` 引用与「参考来源」列表，
但「有引用编号」不等于「有据」。模型可能编一个不存在的编号、张冠李戴引用错素材、
或者写出带数字的结论却完全不标来源。这里把这三类问题做成确定性检查：

- `fabricated_citation`：正文或参考来源里的 `[S#]` 不在给定素材中（或来源列表的文件 /
  行号与素材对不上）；
- `unsupported_claim`：句子带了引用，但句中的数字 / 中文数量等硬事实在引用素材里找不到，
  或句子与引用素材几乎没有用词重合（引用素材并不支撑该句）；
- `uncited_claim`：句子含硬事实（数字、数量、职务等）却没有标任何引用。

评测集每条给出「素材 + 带引用回答 + 期望判定的问题类型」，输出案例通过率、
引用有效率（引用是否存在于素材）、有据率（带引用句子被素材支撑的比例）、
硬事实标注率（含硬事实的句子带引用的比例）以及问题检出的 precision / recall。

用例素材摘自语料库真实推文片段，`validate_cases()` 在本地有语料时核对片段仍存在于
对应文件，防止评测集与语料脱节；纯离线确定性，不调用模型。

用法：
    python -m evals.answer_eval
    python -m evals.answer_eval --json
    python -m evals.answer_eval --fail-under 0.9
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from api.search import corpus_dir

CASES_PATH = Path(__file__).with_name("answer_cases.json")

ISSUE_CODES = ("fabricated_citation", "unsupported_claim", "uncited_claim")
ISSUE_LABELS = {
    "fabricated_citation": "引用不存在",
    "unsupported_claim": "素材不支持",
    "uncited_claim": "硬事实无引用",
}

_CITE_RE = re.compile(r"\[S(\d+)\]")
# 与 api/compose.py 的 _HARD_FACT_RE 口径一致：数字、中文数量词与规范职务
_HARD_FACT_RE = re.compile(
    r"\d|[一二三四五六七八九十百千万亿两]+"
    r"(?:万|千|百|亿|个|位|名|人|年|月|日|次|场|项|所|家|篇|张|门|届|岁)"
    r"|教授|校长|院长|主任|博士|先生|女士|总监|副总裁"
)
_DIGIT_FACT_RE = re.compile(r"\d+(?:\.\d+)?")
_CN_FACT_RE = re.compile(
    r"(?<![\d.])[一二三四五六七八九十百千万亿两]+"
    r"(?:万|千|百|亿|个|位|名|人|年|月|日|次|场|项|所|家|篇|张|门|届|岁)"
)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_REF_LINE_RE = re.compile(r"[-*]?\s*\[S(\d+)\]\s*(.*)")
_REF_LINE_NO_RE = re.compile(r"第\s*(\d+)\s*行")


def load_cases(path: str | Path | None = None) -> list[dict[str, Any]]:
    """读取评测集；缺字段、重复 id、未知问题类型直接报错。"""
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
        answer = case.get("answer")
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError(f"用例 {cid} 缺 answer")
        sources = case.get("sources")
        if not isinstance(sources, list) or not sources:
            raise ValueError(f"用例 {cid} 的 sources 必须是非空列表")
        source_ids: set[str] = set()
        for src in sources:
            if not isinstance(src, dict):
                raise ValueError(f"用例 {cid} 的 source 必须是对象：{src!r}")
            sid = str(src.get("id") or "")
            if not re.fullmatch(r"S\d+", sid):
                raise ValueError(f"用例 {cid} 的 source id 非法：{sid!r}（应为 S1/S2…）")
            if sid in source_ids:
                raise ValueError(f"用例 {cid} 的 source id 重复：{sid}")
            source_ids.add(sid)
            if not isinstance(src.get("text"), str) or not src["text"].strip():
                raise ValueError(f"用例 {cid} 的 source {sid} 缺 text")
            if "file" in src and not isinstance(src["file"], str):
                raise ValueError(f"用例 {cid} 的 source {sid} 的 file 必须是字符串")
            if "line" in src and not isinstance(src["line"], int):
                raise ValueError(f"用例 {cid} 的 source {sid} 的 line 必须是整数")
        issues = case.get("issues", [])
        if not isinstance(issues, list):
            raise ValueError(f"用例 {cid} 的 issues 必须是列表")
        for issue in issues:
            if issue not in ISSUE_CODES:
                raise ValueError(f"用例 {cid} 的 issue 非法：{issue!r}")
        if len(set(issues)) != len(issues):
            raise ValueError(f"用例 {cid} 的 issues 有重复")
    return cases


def validate_cases(cases: list[dict[str, Any]], root: str | Path | None = None) -> None:
    """本地有语料时核对每条 source 片段仍存在于对应文件，防止评测集与语料脱节。"""
    base = Path(root) if root else corpus_dir()
    if not base.is_dir() or not any(base.glob("*.txt")):
        return
    missing: list[str] = []
    for case in cases:
        for src in case["sources"]:
            filename = src.get("file")
            if not filename:
                continue
            path = base / filename
            if not path.is_file():
                missing.append(f"{case['id']}/{src['id']}: 文件不存在 {filename}")
                continue
            content = re.sub(r"\s+", "", path.read_text(encoding="utf-8"))
            snippet = re.sub(r"\s+", "", src["text"])
            if snippet not in content:
                missing.append(f"{case['id']}/{src['id']}: 片段不在 {filename} 中")
    if missing:
        raise ValueError("评测集素材与语料不匹配：\n" + "\n".join(missing))


def split_answer(answer: str) -> tuple[str, str]:
    """拆出回答正文与末尾的「参考来源」列表。"""
    m = re.search(r"\n\s*参考来源[:：]\s*\n?", answer)
    if m:
        return answer[: m.start()].strip(), answer[m.end() :].strip()
    return answer.strip(), ""


def split_sentences(body: str) -> list[str]:
    """按句末标点切句；紧跟在句号后的 `[S#]` 挪回句末，避免引用被切到下一句。"""
    normalized = re.sub(r"([。！？!?])\s*((?:\[S\d+\])+)", r"\2\1", body)
    pieces = re.split(r"[。！？!?]\s*|\n+", normalized)
    out: list[str] = []
    for piece in pieces:
        piece = piece.strip()
        if not piece:
            continue
        if out and re.fullmatch(r"(?:\[S\d+\])+", piece.replace(" ", "")):
            out[-1] = out[-1] + piece
            continue
        out.append(piece)
    return out


def _content_terms(text: str) -> set[str]:
    terms: set[str] = set()
    for run in _CJK_RUN_RE.findall(text):
        terms.update(run[i : i + 2] for i in range(len(run) - 1))
    for word in _LATIN_WORD_RE.findall(text):
        terms.add(word.lower())
    return terms


def _compact(text: str) -> str:
    return re.sub(r"[\s,，]", "", text)


def _support(sentence: str, source_texts: list[str]) -> tuple[bool, list[str]]:
    """判断句子是否被引用素材支撑：硬事实都能找到 + 用词有实质重合。"""
    joined = "\n".join(source_texts)
    compact_source = _compact(joined)
    missing: list[str] = []
    for token in _DIGIT_FACT_RE.findall(sentence):
        pattern = rf"(?<![\d.]){re.escape(token)}(?![\d.])"
        if not re.search(pattern, compact_source):
            missing.append(token)
    for token in _CN_FACT_RE.findall(sentence):
        if token not in compact_source:
            missing.append(token)
    if missing:
        return False, [f"素材中找不到事实：{'、'.join(missing)}"]
    overlap = _content_terms(sentence) & _content_terms(joined)
    if len(overlap) < 2:
        return False, ["引用素材与句子用词几乎无重合"]
    return True, []


def check_answer(answer: str, sources: list[dict[str, Any]]) -> dict[str, Any]:
    """检查一条带引用回答：引用存在性 + 引用素材支撑 + 硬事实是否标引用。"""
    source_map = {str(src["id"]): src for src in sources}
    body, tail = split_answer(answer)
    issues: set[str] = set()
    details: list[dict[str, Any]] = []

    markers = 0
    valid_markers = 0
    cited_sentences = 0
    support_checked = 0
    supported = 0
    fact_sentences = 0
    cited_fact_sentences = 0
    sentence_rows: list[dict[str, Any]] = []

    for raw in split_sentences(body):
        ids = [f"S{n}" for n in _CITE_RE.findall(raw)]
        text = _CITE_RE.sub("", raw).strip()
        if not text:
            markers += len(ids)
            valid_markers += sum(1 for i in ids if i in source_map)
            continue
        markers += len(ids)
        invalid_ids = [i for i in ids if i not in source_map]
        valid_ids = [i for i in ids if i in source_map]
        valid_markers += len(valid_ids)
        if invalid_ids:
            issues.add("fabricated_citation")
            details.append(
                {"issue": "fabricated_citation", "sentence": text, "citations": invalid_ids}
            )
        has_fact = bool(_HARD_FACT_RE.search(text))
        if has_fact:
            fact_sentences += 1
        if ids:
            cited_sentences += 1
            if has_fact:
                cited_fact_sentences += 1
        elif has_fact:
            issues.add("uncited_claim")
            details.append({"issue": "uncited_claim", "sentence": text})

        status = "none"
        if valid_ids:
            support_checked += 1
            ok, reasons = _support(text, [str(source_map[i]["text"]) for i in valid_ids])
            if ok:
                supported += 1
                status = "supported"
            else:
                status = "unsupported"
                if not invalid_ids:
                    issues.add("unsupported_claim")
                    details.append(
                        {
                            "issue": "unsupported_claim",
                            "sentence": text,
                            "citations": valid_ids,
                            "reason": "；".join(reasons),
                        }
                    )
        elif invalid_ids:
            status = "invalid"
        sentence_rows.append(
            {
                "text": text,
                "citations": ids,
                "hasFact": has_fact,
                "status": status,
            }
        )

    # 参考来源列表：编号存在 + 文件 / 行号与素材一致
    if tail:
        for line in tail.splitlines():
            line = line.strip()
            if not line:
                continue
            m = _REF_LINE_RE.match(line)
            if not m:
                continue
            ref_id = f"S{m.group(1)}"
            rest = m.group(2).strip()
            markers += 1
            src = source_map.get(ref_id)
            if src is None:
                issues.add("fabricated_citation")
                details.append({"issue": "fabricated_citation", "reference": line})
                continue
            mismatch = False
            filename = str(src.get("file") or "")
            if filename and filename not in rest:
                mismatch = True
            line_no = src.get("line")
            num = _REF_LINE_NO_RE.search(rest)
            if isinstance(line_no, int) and num and int(num.group(1)) != line_no:
                mismatch = True
            if mismatch:
                issues.add("fabricated_citation")
                details.append(
                    {
                        "issue": "fabricated_citation",
                        "reference": line,
                        "expectedFile": filename,
                        "expectedLine": line_no,
                    }
                )
            else:
                valid_markers += 1

    return {
        "issues": sorted(issues),
        "details": details,
        "markers": markers,
        "validMarkers": valid_markers,
        "citedSentences": cited_sentences,
        "supportChecked": support_checked,
        "supportedSentences": supported,
        "factSentences": fact_sentences,
        "citedFactSentences": cited_fact_sentences,
        "sentences": sentence_rows,
    }


def _ratio(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def evaluate(cases: list[dict[str, Any]]) -> dict[str, Any]:
    """逐条检查并汇总：案例通过率、引用有效率、有据率、硬事实引用率与问题检出指标。"""
    rows: list[dict[str, Any]] = []
    markers = valid_markers = 0
    support_checked = supported = 0
    fact_sentences = cited_fact_sentences = 0
    tp = fp = fn = 0
    expected_counts = {code: 0 for code in ISSUE_CODES}
    detected_counts = {code: 0 for code in ISSUE_CODES}
    hit_counts = {code: 0 for code in ISSUE_CODES}

    for case in cases:
        result = check_answer(case["answer"], case["sources"])
        expected = sorted(set(case.get("issues") or []))
        detected = result["issues"]
        passed = expected == detected
        for code in expected:
            expected_counts[code] += 1
        for code in detected:
            detected_counts[code] += 1
        for code in set(expected) & set(detected):
            hit_counts[code] += 1
            tp += 1
        fp += len(set(detected) - set(expected))
        fn += len(set(expected) - set(detected))

        markers += result["markers"]
        valid_markers += result["validMarkers"]
        support_checked += result["supportChecked"]
        supported += result["supportedSentences"]
        fact_sentences += result["factSentences"]
        cited_fact_sentences += result["citedFactSentences"]

        rows.append(
            {
                "id": case["id"],
                "question": case.get("question", ""),
                "expected": expected,
                "detected": detected,
                "passed": passed,
                "details": result["details"],
                "sentences": result["sentences"],
            }
        )

    precision = _ratio(tp, tp + fp)
    recall = _ratio(tp, tp + fn)
    f1 = round(2 * precision * recall / (precision + recall), 4) if precision + recall else 0.0
    passed_cases = sum(1 for r in rows if r["passed"])
    summary = {
        "cases": len(rows),
        "passed": passed_cases,
        "passRate": _ratio(passed_cases, len(rows)),
        "markers": markers,
        "validMarkers": valid_markers,
        "citationValidity": _ratio(valid_markers, markers),
        "citedSentences": sum(1 for r in rows for s in r["sentences"] if s["citations"]),
        "supportChecked": support_checked,
        "supportedSentences": supported,
        "supportRate": _ratio(supported, support_checked),
        "factSentences": fact_sentences,
        "citedFactSentences": cited_fact_sentences,
        "factCitationRate": _ratio(cited_fact_sentences, fact_sentences),
        "issueTp": tp,
        "issueFp": fp,
        "issueFn": fn,
        "issuePrecision": precision,
        "issueRecall": recall,
        "issueF1": f1,
        "byIssue": {
            code: {
                "label": ISSUE_LABELS[code],
                "expected": expected_counts[code],
                "detected": detected_counts[code],
                "hit": hit_counts[code],
            }
            for code in ISSUE_CODES
        },
        "errors": len(rows) - passed_cases,
    }
    errors = [
        {
            "id": r["id"],
            "question": r["question"],
            "expected": r["expected"],
            "detected": r["detected"],
            "details": r["details"],
        }
        for r in rows
        if not r["passed"]
    ]
    return {"summary": summary, "rows": rows, "errors": errors}


def format_report(report: dict[str, Any]) -> str:
    """终端可读报告：通过率、引用有效率、有据率与问题明细。"""
    s = report["summary"]
    lines = [
        f"助手回答有据性评测：案例通过 {s['passed']}/{s['cases']}（{s['passRate']:.1%}）",
        f"引用有效率 {s['citationValidity']:.1%}（{s['validMarkers']}/{s['markers']}）"
        f"  有据率 {s['supportRate']:.1%}（{s['supportedSentences']}/{s['supportChecked']}）"
        f"  硬事实引用率 {s['factCitationRate']:.1%}"
        f"（{s['citedFactSentences']}/{s['factSentences']}）",
        f"问题检出 precision={s['issuePrecision']:.1%}  recall={s['issueRecall']:.1%}"
        f"  F1={s['issueF1']:.4f}（TP={s['issueTp']} FP={s['issueFp']} FN={s['issueFn']}）",
        "",
        f"{'问题类型':<14}{'期望':>4}{'检出':>4}{'命中':>4}",
        "-" * 30,
    ]
    for code in ISSUE_CODES:
        c = s["byIssue"][code]
        lines.append(f"{c['label']:<14}{c['expected']:>6}{c['detected']:>6}{c['hit']:>6}")
    errors = report.get("errors") or []
    if errors:
        lines.append("")
        lines.append(f"未通过用例 {len(errors)} 条：")
        for r in errors:
            lines.append(
                f"  [{r['id']}] {r['question']} → 期望 {r['expected']}，实际 {r['detected']}"
            )
            for detail in r.get("details") or []:
                extra = detail.get("reason") or detail.get("sentence") or detail.get("reference")
                lines.append(f"      - {detail.get('issue')}: {extra}")
    return "\n".join(lines)


def print_table(report: dict[str, Any]) -> None:
    print(format_report(report))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="助手回答有据性评测")
    parser.add_argument("--cases", help="自定义评测集 JSON")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument("--report", help="把完整结果写成 JSON")
    parser.add_argument(
        "--fail-under", type=float, help="通过率或问题检出 recall 低于此值时退出码为 1"
    )
    args = parser.parse_args(argv)

    cases = load_cases(args.cases)
    validate_cases(cases)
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
        if s["passRate"] < args.fail_under or s["issueRecall"] < args.fail_under:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
