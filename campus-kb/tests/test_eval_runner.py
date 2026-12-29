"""评测总入口 runner：汇总、阈值判定、报告落盘、空集/跳过语义。"""

from __future__ import annotations

from pathlib import Path

import pytest

from evals import runner


def test_summarize_compose_counts_fail_reasons() -> None:
    rows = [
        {"id": "a", "passed": True, "checks": {"段数": True, "字数": True}},
        {"id": "b", "passed": False, "checks": {"段数": False, "字数": True}},
        {"id": "c", "passed": False, "checks": {"段数": False, "字数": False}},
    ]
    s = runner.summarize_compose(rows)
    assert s["cases"] == 3 and s["passed"] == 1 and s["failed"] == 2
    assert s["passRate"] == 0.333
    assert s["failReasons"] == {"段数": 2, "字数": 1}


def test_summarize_rag() -> None:
    s = runner.summarize_rag(
        {"summary": {"cases": 24, "hits": 23, "hit_at_k": 0.958, "mrr": 0.84, "degraded": True, "mode": "keyword"}}
    )
    assert s == {
        "suite": "rag",
        "cases": 24,
        "hits": 23,
        "hit_at_k": 0.958,
        "mrr": 0.84,
        "degraded": True,
        "mode": "keyword",
    }


def test_build_report_and_threshold() -> None:
    results = [
        {"suite": "compose", "status": "ran", "summary": {"passRate": 0.9}},
        {"suite": "rag", "status": "ran", "summary": {"hit_at_k": 0.8}},
    ]
    report = runner.build_report(results)
    assert report["overall"]["composePassRate"] == 0.9
    assert report["overall"]["ragHitAtK"] == 0.8
    assert runner.below_threshold(report, None) is False
    assert runner.below_threshold(report, 0.8) is False  # 都 ≥ 0.8
    assert runner.below_threshold(report, 0.95) is True  # compose 0.9 < 0.95
    # 只有成稿低于阈值也判失败
    report2 = runner.build_report([{"suite": "compose", "status": "ran", "summary": {"passRate": 0.5}}])
    assert runner.below_threshold(report2, 0.7) is True


def test_build_report_handles_skipped() -> None:
    results = [
        {"suite": "compose", "status": "skipped", "reason": "未配置 DEEPSEEK_API_KEY"},
        {"suite": "rag", "status": "ran", "summary": {"hit_at_k": 0.9}},
    ]
    report = runner.build_report(results)
    assert report["overall"]["ran"] == ["rag"]
    assert report["overall"]["skipped"] == ["compose"]
    assert report["overall"]["composePassRate"] is None
    assert runner.below_threshold(report, 0.8) is False


def test_write_report_uses_env_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path))
    report = runner.build_report([{"suite": "rag", "status": "ran", "summary": {"hit_at_k": 1.0}}])
    path = runner.write_report(report)
    assert path.parent == tmp_path / "eval-reports"
    assert path.exists() and path.suffix == ".json"


def test_run_suite_dispatch_injected() -> None:
    """run_suite 只做分发，具体执行可注入（单测不调真实模型/语料）。"""
    calls: list[str] = []

    def fake_compose() -> dict:
        calls.append("compose")
        return {"suite": "compose", "status": "ran", "summary": {"passRate": 1.0}}

    def fake_rag(mode: str = "keyword") -> dict:
        calls.append(f"rag:{mode}")
        return {"suite": "rag", "status": "ran", "summary": {"hit_at_k": 1.0}}

    r1 = runner.run_suite("compose", run_compose=fake_compose, run_rag=fake_rag)
    r2 = runner.run_suite("rag", run_compose=fake_compose, run_rag=fake_rag, mode="hybrid")
    assert calls == ["compose", "rag:hybrid"]
    assert r1["suite"] == "compose" and r2["suite"] == "rag"
    with pytest.raises(ValueError):
        runner.run_suite("unknown", run_compose=fake_compose, run_rag=fake_rag)


def test_list_cases_reads_both_suites() -> None:
    compose_cases = runner.list_cases("compose")
    rag_cases = runner.list_cases("rag")
    assert len(compose_cases) >= 1 and all(c.get("id") for c in compose_cases)
    assert len(rag_cases) >= 1 and all(c.get("id") for c in rag_cases)


def test_rag_runner_can_run_or_skip() -> None:
    """真实数据路径：本地有大语料时能跑出结果；没有时跳过（不抛异常）。"""
    res = runner.run_suite("rag", run_rag=runner._run_rag, mode="keyword")
    assert res["suite"] == "rag"
    assert res["status"] in ("ran", "skipped")
    if res["status"] == "ran":
        assert res["summary"]["cases"] >= 1


def test_intent_runner_dispatch_and_overall_metrics(capsys: pytest.CaptureFixture[str]) -> None:
    """意图套件默认包含、离线可跑，并进入总报告与阈值判定。"""
    assert "intent" in runner.CASES and "intent" in runner.DEFAULT_SUITES
    assert len(runner.list_cases("intent")) >= 150

    def fake_intent() -> dict:
        return {"suite": "intent", "status": "ran", "summary": {"accuracy": 1.0, "macroF1": 1.0}}

    assert runner.run_suite("intent", run_intent=fake_intent)["summary"]["accuracy"] == 1.0

    res = runner.run_suite("intent", run_intent=runner._run_intent)
    assert res["suite"] == "intent" and res["status"] == "ran"
    assert res["summary"]["accuracy"] >= 0.75
    assert len(res["rows"]) == res["summary"]["cases"]
    assert len(res["misfires"]) == res["summary"]["errors"]

    report = runner.build_report([res])
    assert report["overall"]["intentAccuracy"] == res["summary"]["accuracy"]
    assert report["overall"]["intentMacroF1"] == res["summary"]["macroF1"]
    runner.print_summary(report)
    assert "intent:" in capsys.readouterr().out

    low = runner.build_report(
        [{"suite": "intent", "status": "ran", "summary": {"accuracy": 0.5, "macroF1": 0.5}}]
    )
    assert runner.below_threshold(low, 0.7) is True
    assert runner.below_threshold(low, 0.5) is False


def test_risk_and_answer_suites_default_and_dispatch() -> None:
    """风险闸门与回答有据性套件默认包含、离线可跑，并进入总报告与阈值判定。"""
    assert "risk" in runner.CASES and "risk" in runner.DEFAULT_SUITES
    assert "answer" in runner.CASES and "answer" in runner.DEFAULT_SUITES
    assert len(runner.list_cases("risk")) >= 40
    assert len(runner.list_cases("answer")) >= 12

    fake_risk = lambda: {"suite": "risk", "status": "ran", "summary": {"precision": 1.0, "recall": 1.0}}
    fake_answer = lambda: {"suite": "answer", "status": "ran", "summary": {"passRate": 1.0}}
    assert runner.run_suite("risk", run_risk=fake_risk)["suite"] == "risk"
    assert runner.run_suite("answer", run_answer=fake_answer)["suite"] == "answer"

    risk_res = runner.run_suite("risk", run_risk=runner._run_risk)
    assert risk_res["status"] == "ran"
    assert risk_res["summary"]["precision"] >= 0.95
    assert risk_res["summary"]["recall"] >= 0.95
    answer_res = runner.run_suite("answer", run_answer=runner._run_answer)
    assert answer_res["status"] == "ran"
    assert answer_res["summary"]["passRate"] >= 0.9
    assert answer_res["summary"]["citationValidity"] >= 0.9

    report = runner.build_report([risk_res, answer_res])
    overall = report["overall"]
    assert overall["riskPrecision"] == risk_res["summary"]["precision"]
    assert overall["riskRecall"] == risk_res["summary"]["recall"]
    assert overall["riskAccuracy"] == risk_res["summary"]["accuracy"]
    assert overall["answerPassRate"] == answer_res["summary"]["passRate"]
    assert overall["answerCitationValidity"] == answer_res["summary"]["citationValidity"]
    assert overall["answerSupportRate"] == answer_res["summary"]["supportRate"]

    low = runner.build_report(
        [
            {"suite": "risk", "status": "ran", "summary": {"precision": 0.5, "recall": 1.0, "accuracy": 0.75}},
            {"suite": "answer", "status": "ran", "summary": {"passRate": 0.6}},
        ]
    )
    assert runner.below_threshold(low, 0.9) is True
    low_answer = runner.build_report(
        [{"suite": "answer", "status": "ran", "summary": {"passRate": 0.6}}]
    )
    assert runner.below_threshold(low_answer, 0.9) is True

    md = runner.markdown_summary(report)
    assert "| risk |" in md and "| answer |" in md


def test_print_summary_and_cli_for_new_suites(capsys: pytest.CaptureFixture[str]) -> None:
    report = runner.build_report(
        [
            {"suite": "risk", "status": "ran", "summary": {
                "cases": 52, "precision": 1.0, "recall": 1.0, "f1": 1.0,
                "falsePositives": 0, "falseNegatives": 0,
            }},
            {"suite": "answer", "status": "ran", "summary": {
                "cases": 12, "passed": 12, "passRate": 1.0,
                "citationValidity": 0.933, "supportRate": 0.733, "factCitationRate": 0.833,
            }},
        ]
    )
    runner.print_summary(report)
    out = capsys.readouterr().out
    assert "- risk:" in out and "- answer:" in out

    assert runner.main(["--only", "risk", "--no-report"]) == 0
    assert "风险闸门评测" in capsys.readouterr().out
    assert runner.main(["--only", "answer", "--no-report", "--markdown"]) == 0
    out2 = capsys.readouterr().out
    assert "助手回答有据性评测" in out2 and "| answer |" in out2


def test_risk_and_answer_suites_default_and_dispatch() -> None:
    """风险闸门与回答有据性套件默认包含、离线可跑，并进入总报告与阈值判定。"""
    assert "risk" in runner.CASES and "risk" in runner.DEFAULT_SUITES
    assert "answer" in runner.CASES and "answer" in runner.DEFAULT_SUITES
    assert len(runner.list_cases("risk")) >= 40
    assert len(runner.list_cases("answer")) >= 12

    fake_risk = lambda: {"suite": "risk", "status": "ran", "summary": {"precision": 1.0, "recall": 1.0}}
    fake_answer = lambda: {"suite": "answer", "status": "ran", "summary": {"passRate": 1.0}}
    assert runner.run_suite("risk", run_risk=fake_risk)["suite"] == "risk"
    assert runner.run_suite("answer", run_answer=fake_answer)["suite"] == "answer"

    risk_res = runner.run_suite("risk", run_risk=runner._run_risk)
    assert risk_res["status"] == "ran"
    assert risk_res["summary"]["precision"] >= 0.95
    assert risk_res["summary"]["recall"] >= 0.95
    answer_res = runner.run_suite("answer", run_answer=runner._run_answer)
    assert answer_res["status"] == "ran"
    assert answer_res["summary"]["passRate"] >= 0.9
    assert answer_res["summary"]["citationValidity"] >= 0.9

    report = runner.build_report([risk_res, answer_res])
    overall = report["overall"]
    assert overall["riskPrecision"] == risk_res["summary"]["precision"]
    assert overall["riskRecall"] == risk_res["summary"]["recall"]
    assert overall["riskAccuracy"] == risk_res["summary"]["accuracy"]
    assert overall["answerPassRate"] == answer_res["summary"]["passRate"]
    assert overall["answerCitationValidity"] == answer_res["summary"]["citationValidity"]
    assert overall["answerSupportRate"] == answer_res["summary"]["supportRate"]

    low = runner.build_report(
        [
            {"suite": "risk", "status": "ran", "summary": {"precision": 0.5, "recall": 1.0, "accuracy": 0.75}},
            {"suite": "answer", "status": "ran", "summary": {"passRate": 0.6}},
        ]
    )
    assert runner.below_threshold(low, 0.9) is True
    low_answer = runner.build_report(
        [{"suite": "answer", "status": "ran", "summary": {"passRate": 0.6}}]
    )
    assert runner.below_threshold(low_answer, 0.9) is True

    md = runner.markdown_summary(report)
    assert "| risk |" in md and "| answer |" in md


def test_print_summary_and_cli_for_new_suites(capsys: pytest.CaptureFixture[str]) -> None:
    report = runner.build_report(
        [
            {"suite": "risk", "status": "ran", "summary": {
                "cases": 52, "precision": 1.0, "recall": 1.0, "f1": 1.0,
                "falsePositives": 0, "falseNegatives": 0,
            }},
            {"suite": "answer", "status": "ran", "summary": {
                "cases": 12, "passed": 12, "passRate": 1.0,
                "citationValidity": 0.933, "supportRate": 0.733, "factCitationRate": 0.833,
            }},
        ]
    )
    runner.print_summary(report)
    out = capsys.readouterr().out
    assert "- risk:" in out and "- answer:" in out

    assert runner.main(["--only", "risk", "--no-report"]) == 0
    assert "风险闸门评测" in capsys.readouterr().out
    assert runner.main(["--only", "answer", "--no-report", "--markdown"]) == 0
    out2 = capsys.readouterr().out
    assert "助手回答有据性评测" in out2 and "| answer |" in out2
