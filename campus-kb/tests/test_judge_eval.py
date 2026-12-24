"""成稿评审（LLM-as-Judge）：解析严格性、评审模型配置、汇总与 runner 接入。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from api import compose, deepseek
from evals import judge_eval, runner


def _settings(**kwargs: Any) -> deepseek.Settings:
    defaults: dict[str, Any] = {"deepseek_api_key": "", "deepseek_model": "deepseek-chat"}
    defaults.update(kwargs)
    return deepseek.Settings(**defaults)


def _judgment(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "scores": {d: 4 for d in judge_eval.DIMENSIONS},
        "criticalFailure": False,
        "failureTags": [],
        "reason": "整体合格",
    }
    base.update(overrides)
    return base


class TestParseJudgment:
    def test_valid_scores_compute_weighted_overall(self) -> None:
        out = judge_eval.parse_judgment(json.dumps({
            "scores": {"grounded": 5, "compliance": 4, "structure": 3, "readability": 4, "tone": 3},
            "criticalFailure": False,
            "failureTags": ["通稿腔"],
            "reason": "事实扎实，句式略平",
        }, ensure_ascii=False))
        # 5*.30 + 4*.25 + 3*.15 + 4*.15 + 3*.15 = 1.5+1+0.45+0.6+0.45 = 4.0
        assert out["overall"] == 4.0
        assert out["passed"] is True
        assert out["failureTags"] == ["通稿腔"]
        assert out["reason"] == "事实扎实，句式略平"

    def test_low_overall_fails(self) -> None:
        out = judge_eval.parse_judgment(json.dumps({
            "scores": {"grounded": 3, "compliance": 3, "structure": 3, "readability": 3, "tone": 3},
            "criticalFailure": False, "failureTags": [], "reason": "",
        }))
        assert out["overall"] == 3.0 and out["passed"] is False

    def test_critical_failure_fails_even_with_high_scores(self) -> None:
        out = judge_eval.parse_judgment(json.dumps({
            "scores": {d: 5 for d in judge_eval.DIMENSIONS},
            "criticalFailure": True, "failureTags": ["无据事实"], "reason": "编造了日期",
        }))
        assert out["overall"] == 5.0
        assert out["passed"] is False

    def test_any_dimension_below_critical_floor_fails(self) -> None:
        out = judge_eval.parse_judgment(json.dumps({
            "scores": {"grounded": 1, "compliance": 5, "structure": 5, "readability": 5, "tone": 5},
            "criticalFailure": False, "failureTags": [], "reason": "",
        }))
        assert out["overall"] >= judge_eval.PASS_SCORE
        assert out["passed"] is False  # 单维度 1 分直接否决

    def test_missing_dimension_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="缺少维度"):
            judge_eval.parse_judgment(json.dumps({
                "scores": {"grounded": 4, "compliance": 4},
                "criticalFailure": False, "failureTags": [], "reason": "",
            }))

    def test_out_of_range_score_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="越界"):
            judge_eval.parse_judgment(json.dumps(_judgment(scores={**{d: 4 for d in judge_eval.DIMENSIONS}, "tone": 6})))
        with pytest.raises(ValueError, match="越界"):
            judge_eval.parse_judgment(json.dumps(_judgment(scores={**{d: 4 for d in judge_eval.DIMENSIONS}, "tone": 0})))

    def test_non_numeric_or_bool_score_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="不是数字"):
            judge_eval.parse_judgment(json.dumps(_judgment(scores={**{d: 4 for d in judge_eval.DIMENSIONS}, "tone": "好"})))
        with pytest.raises(ValueError, match="不是数字"):
            judge_eval.parse_judgment(json.dumps(_judgment(scores={**{d: 4 for d in judge_eval.DIMENSIONS}, "tone": True})))

    def test_code_fence_and_surrounding_text_tolerated(self) -> None:
        raw = "评审如下：\n```json\n" + json.dumps(_judgment()) + "\n```\n"
        assert judge_eval.parse_judgment(raw)["passed"] is True

    def test_non_json_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="不是"):
            judge_eval.parse_judgment("我觉得还行，给 4 分。")


class TestJudgeSettings:
    def test_no_judge_config_reuses_generation_settings(self) -> None:
        cfg = _settings(deepseek_api_key="sk-gen", deepseek_model="gen-model")
        assert judge_eval.judge_settings(cfg) is cfg

    def test_judge_model_with_own_key(self) -> None:
        cfg = _settings(
            deepseek_api_key="sk-gen", deepseek_model="gen-model",
            judge_api_key="sk-judge", judge_model="judge-model",
            judge_base_url="https://judge.internal/v1",
        )
        js = judge_eval.judge_settings(cfg)
        assert js.provider == "deepseek"
        assert js.deepseek_api_key == "sk-judge"
        assert js.deepseek_model == "judge-model"
        assert deepseek.chat_url(js) == "https://judge.internal/v1/chat/completions"
        # 原生成配置不被改
        assert cfg.deepseek_model == "gen-model" and cfg.deepseek_api_key == "sk-gen"

    def test_judge_model_only_falls_back_to_generation_key(self) -> None:
        cfg = _settings(deepseek_api_key="sk-gen", judge_model="judge-model")
        js = judge_eval.judge_settings(cfg)
        assert js.deepseek_api_key == "sk-gen"
        assert js.deepseek_model == "judge-model"

    def test_openai_provider_fallback_key(self) -> None:
        cfg = _settings(
            ai_provider="openai", openai_api_key="sk-openai", openai_base_url="https://oa/v1",
            judge_model="judge-model",
        )
        js = judge_eval.judge_settings(cfg)
        assert js.deepseek_api_key == "sk-openai"
        assert js.deepseek_base_url == "https://oa/v1"


def _sample_result() -> dict[str, Any]:
    return {
        "markdown": "# 开放日\n\n正文首段。\n",
        "style": {"name": "活动报道"},
        "citations": {"mode": "grounded"},
        "sources": [{"ref": f"A{i}", "text": "素材" * 200} for i in range(1, 20)],
        "review": {
            "counts": {"error": 1, "warn": 0},
            "findings": [
                {"severity": "error", "ruleId": "NAME-1", "message": "校名首次须全称"},
                {"severity": "warn", "ruleId": "W-1", "message": "提示项"},
            ],
        },
    }


class TestJudgeMessagesAndClient:
    def test_payload_truncates_sources_and_keeps_error_findings(self) -> None:
        case = {"id": "c1", "topic": "写一篇开放日报道", "platform": "wechat"}
        messages = judge_eval.build_judge_messages(case, _sample_result())
        assert messages[0]["role"] == "system" and "终审编辑" in messages[0]["content"]
        payload = json.loads(messages[1]["content"])
        assert payload["选题"] == "写一篇开放日报道"
        assert len(payload["素材与引用"]) == 12          # 素材条数上限
        assert len(payload["素材与引用"][0]["text"]) <= 240
        assert payload["发前检查"]["errorFindings"] == ["[NAME-1] 校名首次须全称"]  # 只带 error

    def test_judge_client_sends_json_mode_request(self) -> None:
        captured: dict[str, Any] = {}

        class FakeResponse:
            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict[str, Any]:
                return {"choices": [{"message": {"content": json.dumps(_judgment(), ensure_ascii=False)}}]}

        class FakeClient:
            async def post(self, url: str, **kwargs: Any) -> FakeResponse:
                captured["url"] = url
                captured["json"] = kwargs["json"]
                return FakeResponse()

        cfg = _settings(deepseek_api_key="sk-test", deepseek_model="judge-model")
        case = {"id": "c1", "topic": "选题", "platform": "wechat"}
        out = asyncio.run(judge_eval.JudgeClient(cfg, client=FakeClient()).judge(case, _sample_result()))
        assert out["passed"] is True
        assert captured["url"] == "https://api.deepseek.com/chat/completions"
        assert captured["json"]["response_format"] == {"type": "json_object"}
        assert captured["json"]["model"] == "judge-model"


class TestJudgeSummary:
    def test_summary_aggregates_scores_tags_and_errors(self) -> None:
        def row(id_: str, scores: dict[str, float], tags: list[str], passed: bool = True,
                critical: bool = False) -> dict[str, Any]:
            return {
                "id": id_, "platform": "wechat",
                "judgment": {"scores": scores, "overall": round(sum(scores.values()) / 5, 2),
                             "passed": passed, "criticalFailure": critical,
                             "failureTags": tags, "reason": ""},
            }

        rows = [
            row("a", {"grounded": 5, "compliance": 5, "structure": 4, "readability": 4, "tone": 4}, ["通稿腔"]),
            row("b", {"grounded": 3, "compliance": 3, "structure": 4, "readability": 4, "tone": 4},
                ["无据事实", "通稿腔"], passed=False, critical=True),
            {"id": "c", "platform": "wechat", "judgment": None, "passed": False, "error": "超时"},
        ]
        s = judge_eval.summarize(rows)
        assert s["suite"] == "judge"
        assert s["cases"] == 3 and s["judged"] == 2
        assert s["passed"] == 1
        assert s["passRate"] == round(1 / 3, 3)   # 执行失败的行计入分母，不算通过
        assert s["meanScores"]["grounded"] == 4.0
        assert s["meanScores"]["structure"] == 4.0
        assert s["failureTags"] == {"通稿腔": 2, "无据事实": 1}
        assert s["meanOverall"] == round((4.4 + 3.6) / 2, 2)


class TestJudgeRunnerIntegration:
    def test_run_suite_dispatches_judge(self) -> None:
        calls: list[str] = []

        def fake_judge() -> dict[str, Any]:
            calls.append("judge")
            return {"suite": "judge", "status": "ran", "summary": {"passRate": 0.9}}

        assert runner.run_suite("judge", run_judge=fake_judge)["suite"] == "judge"
        assert calls == ["judge"]

    def test_build_report_and_threshold_include_judge(self) -> None:
        report = runner.build_report([
            {"suite": "judge", "status": "ran", "summary": {"passRate": 0.5, "meanOverall": 3.2}},
        ])
        assert report["overall"]["judgePassRate"] == 0.5
        assert runner.below_threshold(report, 0.7) is True
        assert runner.below_threshold(report, 0.4) is False

    def test_print_summary_mentions_judge(self, capsys: pytest.CaptureFixture[str]) -> None:
        report = runner.build_report([{
            "suite": "judge", "status": "ran",
            "summary": {
                "cases": 2, "judged": 2, "passed": 1, "passRate": 0.5, "meanOverall": 3.8,
                "meanScores": {d: 4.0 for d in judge_eval.DIMENSIONS},
                "failureTags": {"通稿腔": 1},
            },
        }])
        runner.print_summary(report)
        out = capsys.readouterr().out
        assert "judge: 通过 1/2（50%）均分 3.80" in out
        assert "事实有据 4.00" in out and "通稿腔" in out

    def test_judge_is_opt_in_not_in_default_suites(self) -> None:
        # 评审会重新成稿一遍（双倍成本），默认跑全部时不自动带上
        assert "judge" in runner.CASES
        assert "judge" not in runner.DEFAULT_SUITES

    def test_list_cases_judge_shares_compose_cases(self) -> None:
        assert [c["id"] for c in runner.list_cases("judge")] == [c["id"] for c in runner.list_cases("compose")]

    def test_judge_suite_runs_offline_with_mock_provider(self) -> None:
        """mock 生成 + mock 评审可整条跑通；真实评审由注入的 fake client 覆盖。"""
        cfg = _settings(ai_provider="mock")
        rules, _ = checker_rules()
        case = judge_eval.load_cases()[0]
        row = asyncio.run(judge_eval.run_case(case, rules, cfg))
        assert row["overall"] == 4.0 and row["passed"] is True
        assert row["model"] == "mock"
        assert row["scores"]["grounded"] == 4.0
        assert row["markdown"]

    def test_run_case_uses_injected_judge_client(self) -> None:
        """注入的 fake client 先后服务成稿与评审：验证评审收到的是真实成稿结果。"""
        cfg = _settings(deepseek_api_key="sk-test", deepseek_model="test-model")
        rules, _ = checker_rules()
        case = judge_eval.load_cases()[0]
        seen: dict[str, Any] = {}

        class FakeClient:
            async def post(self, url: str, **kwargs: Any) -> Any:
                messages = kwargs["json"]["messages"]
                is_judge = "终审编辑" in messages[0]["content"]

                class R:
                    def raise_for_status(self) -> None:
                        return None

                    def json(self) -> dict[str, Any]:
                        if is_judge:
                            seen["judge_payload"] = json.loads(messages[1]["content"])
                            return {"choices": [{"message": {"content": json.dumps({
                                "scores": {"grounded": 5, "compliance": 4, "structure": 4,
                                           "readability": 3, "tone": 4},
                                "criticalFailure": False, "failureTags": [], "reason": "有据",
                            }, ensure_ascii=False)}}]}
                        return {"choices": [{"message": {"content": json.dumps({
                            "title": "校园开放日", "lead": "香港城市大学（东莞）举办开放日。",
                            "sections": [{"heading": "活动亮点", "paragraphs": [
                                {"text": "学校在校园开放日与师生家长交流。", "cites": []},
                            ]}],
                            "imageSuggestions": [],
                        }, ensure_ascii=False)}}]}

                return R()

        row = asyncio.run(judge_eval.run_case(case, rules, cfg, client=FakeClient()))
        assert seen["judge_payload"]["选题"] == case["topic"]
        assert "校园开放日" in seen["judge_payload"]["文章"]
        assert row["scores"] == {"grounded": 5.0, "compliance": 4.0, "structure": 4.0,
                                 "readability": 3.0, "tone": 4.0}
        assert row["passed"] is True


def checker_rules() -> tuple[list[dict[str, Any]], Any]:
    import checker

    return checker.load_rules()
