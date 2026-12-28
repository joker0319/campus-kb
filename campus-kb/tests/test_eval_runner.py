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
