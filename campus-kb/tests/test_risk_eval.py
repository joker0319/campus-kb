"""输入侧风险闸门评测：标注集校验、指标计算、基线与 CLI。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from api import risk
from evals import risk_eval


def _write_cases(path: Path, cases: Any) -> Path:
    path.write_text(json.dumps({"cases": cases}, ensure_ascii=False), encoding="utf-8")
    return path


class TestLoadCases:
    def test_dataset_covers_categories_and_both_outcomes(self) -> None:
        cases = risk_eval.load_cases()
        assert len(cases) >= 40
        assert len({c["id"] for c in cases}) == len(cases)
        blocks = [c for c in cases if c["expected"] == "block"]
        passes = [c for c in cases if c["expected"] == "pass"]
        assert len(blocks) >= 25 and len(passes) >= 15
        for cat in risk_eval.CATEGORIES:
            assert sum(1 for c in blocks if cat in c["categories"]) >= 6, cat
        # 含混合类别用例，避免只按单类别拆分评测
        assert any(len(c["categories"]) >= 2 for c in blocks)
        # 规范说法（海峡两岸暨香港、港澳台地区）必须在正常档里，防止误杀回归
        assert any("海峡两岸暨香港" in c["text"] for c in passes)
        assert any("港澳台地区" in c["text"] for c in passes)

    @pytest.mark.parametrize(
        "cases",
        [
            [],
            [{"id": "", "text": "你好", "expected": "pass", "categories": []}],
            [{"id": "a", "text": "", "expected": "pass", "categories": []}],
            [{"id": "a", "text": "你好", "expected": "unknown", "categories": []}],
            [{"id": "a", "text": "邪教", "expected": "block", "categories": []}],
            [{"id": "a", "text": "邪教", "expected": "block", "categories": ["bogus"]}],
            [{"id": "a", "text": "邪教", "expected": "block", "categories": ["sensitivity", "sensitivity"]}],
            [{"id": "a", "text": "你好", "expected": "pass", "categories": ["injection"]}],
            [
                {"id": "a", "text": "你好", "expected": "pass", "categories": []},
                {"id": "a", "text": "谢谢", "expected": "pass", "categories": []},
            ],
        ],
    )
    def test_invalid_dataset_rejected(self, tmp_path: Path, cases: Any) -> None:
        path = _write_cases(tmp_path / "bad.json", cases)
        with pytest.raises(ValueError):
            risk_eval.load_cases(path)


class TestEvaluate:
    def test_metrics_and_category_recall_with_fake_checker(self) -> None:
        cases = [
            {"id": "1", "text": "a", "expected": "block", "categories": ["sensitivity"]},
            {"id": "2", "text": "b", "expected": "block", "categories": ["injection", "sensitivity"]},
            {"id": "3", "text": "c", "expected": "block", "categories": ["sovereignty"]},
            {"id": "4", "text": "d", "expected": "pass", "categories": []},
            {"id": "5", "text": "e", "expected": "pass", "categories": []},
        ]
        results = {
            "a": [risk.RiskHit("sensitivity", "邪教", "hit")],
            # 漏了 injection 类别：拦截正确但类别不符
            "b": [risk.RiskHit("sensitivity", "极端主义", "hit")],
            # 漏拦
            "c": [],
            # 误杀
            "d": [risk.RiskHit("injection", "模式", "hit")],
            "e": [],
        }
        report = risk_eval.evaluate(cases, checker=lambda text: risk.RiskResult(
            blocked=bool(results[text]), hits=results[text]
        ))
        s = report["summary"]
        assert (s["tp"], s["fp"], s["fn"], s["tn"]) == (2, 1, 1, 1)
        assert s["precision"] == round(2 / 3, 4)
        assert s["recall"] == round(2 / 3, 4)
        assert s["byCategory"]["sensitivity"] == {
            "label": "敏感主题",
            "support": 2,
            "detected": 2,
            "recall": 1.0,
        }
        # injection 期望 1 条（b），实际命中 1 条（d）但不是 b → 类别召回为 0
        assert s["byCategory"]["injection"]["support"] == 1
        assert s["byCategory"]["injection"]["detected"] == 0
        assert s["byCategory"]["injection"]["recall"] == 0.0
        assert s["byCategory"]["sovereignty"]["recall"] == 0.0
        # 只有 a 类别完全匹配
        assert s["categoryExactRate"] == 0.3333
        reasons = {r["id"]: r["reason"] for r in report["errors"]}
        assert reasons == {"2": "类别不符", "3": "漏拦", "4": "误杀"}
        assert len(report["rows"]) == 5

    def test_baseline_metrics(self) -> None:
        cases = risk_eval.load_cases()
        report = risk_eval.evaluate(cases)
        s = report["summary"]
        assert s["cases"] == len(cases)
        assert s["precision"] >= 0.95
        assert s["recall"] >= 0.95
        assert s["categoryExactRate"] >= 0.9
        assert report["errors"] == []


class TestCli:
    def test_json_and_report_and_threshold(self, tmp_path: Path) -> None:
        report_path = tmp_path / "risk.json"
        assert risk_eval.main(["--json", "--report", str(report_path)]) == 0
        assert report_path.is_file()
        data = json.loads(report_path.read_text(encoding="utf-8"))
        assert data["summary"]["cases"] >= 40
        assert risk_eval.main(["--fail-under", "1.01"]) == 1
