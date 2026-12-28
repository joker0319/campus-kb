"""意图路由评测：标注集校验、指标计算、基线与 CLI。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from api import multi_agent
from evals import intent_eval


def _write_cases(path: Path, cases: Any) -> Path:
    path.write_text(json.dumps({"cases": cases}, ensure_ascii=False), encoding="utf-8")
    return path


class TestLoadCases:
    def test_dataset_covers_all_seven_kinds(self) -> None:
        cases = intent_eval.load_cases()
        assert len(cases) >= 150
        support = {kind: 0 for kind in intent_eval.KINDS}
        for case in cases:
            support[case["expected"]] += 1
        # 每类至少 20 条，避免某一类样本过少导致指标失真
        assert all(n >= 20 for n in support.values()), support
        assert sum(support.values()) == len(cases)
        # 标注集覆盖追问与短指令承接
        assert any(c.get("history") for c in cases)
        assert any(c.get("sessionDraft") for c in cases)
        assert len({c["id"] for c in cases}) == len(cases)

    @pytest.mark.parametrize(
        "cases",
        [
            [],
            [{"id": "", "question": "你好", "expected": "chat"}],
            [{"id": "a", "question": "", "expected": "chat"}],
            [{"id": "a", "question": "你好", "expected": "unknown"}],
            [
                {"id": "a", "question": "你好", "expected": "chat"},
                {"id": "a", "question": "谢谢", "expected": "chat"},
            ],
            [{"id": "a", "question": "你好", "expected": "chat", "history": "bad"}],
            [{"id": "a", "question": "你好", "expected": "chat", "history": [{"role": "bot", "content": "x"}]}],
            [{"id": "a", "question": "你好", "expected": "chat", "sessionDraft": "bad"}],
            [{"id": "a", "question": "你好", "expected": "chat", "tags": "bad"}],
        ],
    )
    def test_invalid_dataset_rejected(self, tmp_path: Path, cases: Any) -> None:
        path = _write_cases(tmp_path / "bad.json", cases)
        with pytest.raises(ValueError):
            intent_eval.load_cases(path)


class TestEvaluate:
    def test_metrics_and_confusion_with_fake_detector(self) -> None:
        cases = [
            {"id": "1", "question": "q1", "expected": "rules"},
            {"id": "2", "question": "q2", "expected": "rules"},
            {"id": "3", "question": "q3", "expected": "chat"},
            {
                "id": "4",
                "question": "q4",
                "expected": "write",
                "history": [{"role": "user", "content": "写一篇"}],
            },
        ]
        predictions = {"q1": "rules", "q2": "chat", "q3": "chat", "q4": "rules"}

        def fake(question: str, **kwargs: Any) -> dict[str, Any]:
            return {
                "kind": predictions[question],
                "reason": "fake",
                "confidence": 1.0,
                "followup": bool(kwargs.get("history")),
            }

        report = intent_eval.evaluate(cases, detector=fake)
        s = report["summary"]
        assert s["cases"] == 4 and s["correct"] == 2 and s["errors"] == 2
        assert s["accuracy"] == 0.5

        rules = s["perKind"]["rules"]
        assert rules["support"] == 2 and rules["predicted"] == 2 and rules["correct"] == 1
        assert rules["precision"] == 0.5 and rules["recall"] == 0.5 and rules["f1"] == 0.5

        chat = s["perKind"]["chat"]
        assert chat["support"] == 1 and chat["predicted"] == 2 and chat["correct"] == 1
        assert chat["precision"] == 0.5 and chat["recall"] == 1.0 and chat["f1"] == 0.6667

        write = s["perKind"]["write"]
        assert write["support"] == 1 and write["predicted"] == 0
        assert write["precision"] == 0.0 and write["recall"] == 0.0 and write["f1"] == 0.0

        assert s["macroF1"] == 0.1667
        assert s["confusion"]["rules"] == {"rules": 1, "chat": 1}
        assert s["confusion"]["chat"] == {"chat": 1}
        assert s["confusion"]["write"] == {"rules": 1}

        groups = s["byFollowup"]
        assert groups["single"] == {"cases": 3, "correct": 2, "accuracy": 0.6667}
        assert groups["followup"] == {"cases": 1, "correct": 0, "accuracy": 0.0}

        errors = report["errors"]
        assert [e["id"] for e in errors] == ["2", "4"]
        assert errors[0]["expected"] == "rules" and errors[0]["predicted"] == "chat"

    def test_perfect_detector_scores_one(self) -> None:
        cases = intent_eval.load_cases()
        expected = {c["question"]: c["expected"] for c in cases}
        report = intent_eval.evaluate(
            cases, detector=lambda q, **kw: {"kind": expected[q]}
        )
        s = report["summary"]
        assert s["accuracy"] == 1.0 and s["errors"] == 0
        assert s["macroF1"] == 1.0
        assert all(k["precision"] == 1.0 and k["recall"] == 1.0 for k in s["perKind"].values())
        assert report["errors"] == []

    def test_session_draft_and_history_are_forwarded(self) -> None:
        seen: list[dict[str, Any]] = []

        def fake(question: str, **kwargs: Any) -> dict[str, Any]:
            seen.append(kwargs)
            return {"kind": "review"}

        cases = intent_eval.load_cases()
        sample = [c for c in cases if c["id"] in ("followup-07", "followup-06")]
        intent_eval.evaluate(sample, detector=fake)
        assert seen[0].get("history")
        assert seen[1].get("session_draft", {}).get("result", {}).get("markdown")


class TestBaseline:
    def test_baseline_is_stable_and_reported(self) -> None:
        report = intent_eval.evaluate(intent_eval.load_cases())
        s = report["summary"]
        # 158 条标注集已用于补规则调优，当前 100% 是拟合结果而非泛化指标；
        # 这里把下限抬到 0.95 防回归，真正的泛化评估需要另建未参与调优的盲测集
        assert s["accuracy"] >= 0.95, s
        assert s["macroF1"] >= 0.95, s
        assert s["errors"] == len(report["errors"])
        assert set(s["perKind"]) == set(intent_eval.KINDS)
        assert sum(s["perKind"][k]["support"] for k in intent_eval.KINDS) == s["cases"]
        text = intent_eval.format_report(report)
        assert "意图路由评测" in text
        assert "文章成稿" in text and "自由问答" in text
        if report["errors"]:
            assert "误判" in text


class TestOverTriggerGuard:
    """扩规则时容易误伤的日常问法：必须仍落到 chat（或各自正确类别）。"""

    @pytest.mark.parametrize(
        ("question", "expected"),
        [
            ("帮我改一下明天的日程", "chat"),
            ("东莞有什么热门景点", "chat"),
            ("明天能不能请假", "chat"),
            ("怎么安排学习时间", "chat"),
            ("帮我总结这段话", "chat"),
            ("视频多长合适", "chat"),
            ("学校有哪些专业", "chat"),
            ("帮我查一下校历", "chat"),
            ("标题多长比较好", "chat"),
            ("介绍一下学校的历史沿革", "archive"),
            ("这学期发过哪些推文", "topics"),
            ("帮我把这段总结改一下", "write"),
            ("引用出处怎么标注", "rules"),
        ],
    )
    def test_daily_questions_are_not_hijacked(self, question: str, expected: str) -> None:
        assert multi_agent.detect_intent(question)["kind"] == expected


class TestCLI:
    def test_cli_json_and_threshold(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert intent_eval.main(["--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["summary"]["accuracy"] >= 0.75

        assert intent_eval.main(["--fail-under", "0.0"]) == 0
        assert intent_eval.main(["--fail-under", "1.1"]) == 1

    def test_cli_writes_report(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        out = tmp_path / "intent-report.json"
        assert intent_eval.main(["--json", "--report", str(out)]) == 0
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["summary"]["cases"] >= 150 and data["rows"]
