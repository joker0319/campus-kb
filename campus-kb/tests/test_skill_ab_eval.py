"""三个 skill 的 A/B 成对盲评：解析、顺序随机化、符号检验、A 臂屏蔽与离线跑通。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from api import compose, deepseek, mock_llm, skills
from evals import runner, skill_ab_eval


def _settings(**kwargs: Any) -> deepseek.Settings:
    defaults: dict[str, Any] = {"deepseek_api_key": "", "deepseek_model": "deepseek-chat"}
    defaults.update(kwargs)
    return deepseek.Settings(**defaults)


def _case(skill: str = "plan", **params: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"id": f"{skill}-t", "skill": skill, "label": "测试", "params": params}
    return base


class TestCases:
    def test_用例集共30条且每类10条(self) -> None:
        cases = skill_ab_eval.load_cases()
        assert len(cases) == 30
        for skill in skill_ab_eval.SKILLS:
            assert sum(1 for c in cases if c["skill"] == skill) == 10
        ids = [c["id"] for c in cases]
        assert len(ids) == len(set(ids))

    def test_缺字段或非法技能直接报错(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.json"
        bad.write_text(json.dumps({"cases": [{"id": "x", "skill": "other", "params": {"node": "开学"}}]}), encoding="utf-8")
        with pytest.raises(ValueError, match="skill"):
            skill_ab_eval.load_cases(bad)
        bad.write_text(json.dumps({"cases": [{"id": "x", "skill": "plan", "params": {"node": ""}}]}), encoding="utf-8")
        with pytest.raises(ValueError, match="缺少参数"):
            skill_ab_eval.load_cases(bad)
        bad.write_text(json.dumps({"cases": []}), encoding="utf-8")
        with pytest.raises(ValueError, match="为空"):
            skill_ab_eval.load_cases(bad)


class TestParseJudgment:
    def test_合法结果与代码围栏(self) -> None:
        out = skill_ab_eval.parse_ab_judgment('```json\n{"winner": "2", "reason": " 结构更完整 "}\n```')
        assert out == {"winner": "2", "reason": "结构更完整"}
        assert skill_ab_eval.parse_ab_judgment('{"winner":"tie"}') == {"winner": "tie", "reason": ""}
        assert skill_ab_eval.parse_ab_judgment('前言 {"winner": "1", "reason": "ok"} 后记')["winner"] == "1"

    def test_非法winner与非法JSON直接抛错(self) -> None:
        for raw in (
            '{"winner": "B"}',
            '{"winner": "3"}',
            '{"winner": ""}',
            '{"reason": "缺少winner"}',
            '{"winner": true}',
            "not json",
            "",
        ):
            with pytest.raises(ValueError):
                skill_ab_eval.parse_ab_judgment(raw)


class TestOrderAndDecode:
    def test_随机顺序可复现且两种都出现(self) -> None:
        assert skill_ab_eval.randomize_order("plan-kaixue") == skill_ab_eval.randomize_order("plan-kaixue")
        orders = {skill_ab_eval.randomize_order(f"case-{i}") for i in range(40)}
        assert orders == {"AB", "BA"}

    def test_还原A_B胜负(self) -> None:
        assert skill_ab_eval.decode_winner("1", "AB") == "A"
        assert skill_ab_eval.decode_winner("2", "AB") == "B"
        assert skill_ab_eval.decode_winner("1", "BA") == "B"
        assert skill_ab_eval.decode_winner("2", "BA") == "A"
        assert skill_ab_eval.decode_winner("tie", "BA") == "tie"
        with pytest.raises(ValueError):
            skill_ab_eval.decode_winner("3", "AB")


class TestSignTest:
    def test_全胜六对达到显著(self) -> None:
        out = skill_ab_eval.sign_test(6, 0)
        assert out == {"n": 6, "k": 6, "pValue": round(2 / 64, 4), "significant": True}

    def test_五对全胜还不显著_说明最小样本量(self) -> None:
        out = skill_ab_eval.sign_test(5, 0)
        assert out["pValue"] == round(2 / 32, 4)
        assert out["significant"] is False

    def test_有败场与平局口径(self) -> None:
        out = skill_ab_eval.sign_test(5, 1)
        assert out["n"] == 6 and out["k"] == 5
        assert out["pValue"] == round(2 * (1 + 6) / 64, 4)
        assert out["significant"] is False
        assert skill_ab_eval.sign_test(0, 0) == {"n": 0, "k": 0, "pValue": 1.0, "significant": False}
        assert skill_ab_eval.sign_test(3, 3)["pValue"] == 1.0
        with pytest.raises(ValueError):
            skill_ab_eval.sign_test(-1, 2)


class TestMessages:
    def test_按顺序摆放且不泄露版本信息(self) -> None:
        case = _case("plan", node="开学", platform="wechat", count=4, focus="迎新")
        texts = {"A": "甲稿正文", "B": "乙稿正文"}
        msgs = skill_ab_eval.build_ab_messages(case, texts, "【素材】校史", "BA")
        assert "成对盲评" in msgs[0]["content"]
        payload = json.loads(msgs[1]["content"])
        assert payload["稿件一"] == "乙稿正文" and payload["稿件二"] == "甲稿正文"
        assert payload["本校素材与口径"] == "【素材】校史"
        assert "节点：开学" in payload["需求"] and "内容策划" in payload["需求"]
        raw = msgs[1]["content"]
        assert "版本" not in raw and "基线" not in raw and "完整版" not in raw

    def test_新闻稿与致辞需求描述(self) -> None:
        news = skill_ab_eval.describe_case(_case("news", who="某校", what="举行典礼", when="9月", platform="wechat"))
        assert "新闻稿" in news and "人物/主体：某校" in news and "事件：举行典礼" in news
        speech = skill_ab_eval.describe_case(_case("speech", occasion="开学典礼", speaker="校长", audience="新生"))
        assert "校长致辞" in speech and "场合：开学典礼" in speech and "听众：新生" in speech

    def test_素材不被截断_评委能看到全部块(self) -> None:
        """素材后段（A10 之后的引用与事实）必须原样给到评委，否则会把合法引用误判为编造。"""
        assert skill_ab_eval.MATERIAL_LIMIT >= 12000
        long_context = "A1 开头\n" + ("素材片段" * 1000) + "\n[A24] 尾段事实：住宿费 1200 元"
        assert len(long_context) > 4000
        case = _case("plan", node="招生")
        payload = json.loads(
            skill_ab_eval.build_ab_messages(case, {"A": "甲", "B": "乙"}, long_context, "AB")[1]["content"]
        )
        assert payload["本校素材与口径"] == long_context
        assert "A24" in payload["本校素材与口径"]

    def test_素材查询式与skills一致(self) -> None:
        assert skill_ab_eval._material_query(_case("plan", node="开学", focus="迎新")) == "开学 迎新"
        news_query = skill_ab_eval._material_query(
            _case("news", who="A", what="B", when="9月", where="D", result="C", requirements="要求")
        )
        assert news_query == skills.news_topic(
            "A", "B", when="9月", where="D", result="C", requirements="要求"
        )
        assert "人物/主体：A" in news_query and "事件：B" in news_query and "时间：9月" in news_query
        assert skill_ab_eval._material_query(
            _case("speech", occasion="开学典礼", event="2026年开学典礼", highlights="亮点", speaker="校长")
        ) == "开学典礼 2026年开学典礼 亮点 校长"


class TestAblationAndRun:
    def test_A臂临时屏蔽对标参考并可恢复(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sentinel_refs = lambda *a, **k: [{"sentinel": True}]  # noqa: E731
        sentinel_card = lambda *a, **k: "卡片占位"  # noqa: E731
        sentinel_title = lambda *a, **k: "标题卡占位"  # noqa: E731
        monkeypatch.setattr(skills, "benchmark_refs", sentinel_refs)
        monkeypatch.setattr(skills, "_plan_card_block", sentinel_card)
        monkeypatch.setattr(skills, "title_pattern_block", sentinel_title)

        with skill_ab_eval._without_references():
            assert skills.benchmark_refs(node="开学") == []
            assert skills._plan_card_block("开学") == ""
            assert skills.title_pattern_block("开学") == ""
        # 退出后恢复
        assert skills.benchmark_refs is sentinel_refs
        assert skills._plan_card_block is sentinel_card
        assert skills.title_pattern_block is sentinel_title

    def test_mock_盲评返回平局(self) -> None:
        out = mock_llm.reply([
            {"role": "system", "content": skill_ab_eval.AB_SYSTEM},
            {"role": "user", "content": "{}"},
        ])
        data = json.loads(out["content"])
        assert data["winner"] == "tie"
        assert "mock" in data["reason"]

    def test_离线跑通plan用例并核对A臂无参考(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "bench"
        (root / "text" / "s").mkdir(parents=True)
        (root / "text" / "s" / "a.txt").write_text("2026 年开学典礼举行\n\n9月2日，开学典礼举行。", encoding="utf-8")
        (root / "sources.json").write_text(json.dumps({"articles": [{
            "title": "2026 年开学典礼举行", "school": "S省某校", "published": "2026-09-02",
            "file": "text/s/a.txt", "nodes": ["开学"],
        }]}, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(skills, "bench_dir", lambda: root)
        monkeypatch.setattr(skills, "draft_dir", lambda: tmp_path / "drafts")

        def fake_gather(topic: str, rules: list[dict]) -> tuple[list[dict], list[dict], dict]:
            return (
                [{"ref": "A1", "kind": "wechat", "text": "2026年9月2日举行开学典礼。", "file": "x.txt", "line": 1}],
                [], {"terms": [], "scanned": 1},
            )

        monkeypatch.setattr(compose, "gather_material", fake_gather)
        case = _case("plan", node="开学", platform="wechat", count=4, focus="迎新")
        row = asyncio.run(skill_ab_eval.run_case(
            case, [], _settings(ai_provider="mock"), order="AB",
        ))
        assert row["winner"] == "tie" and row["judgeWinner"] == "tie"
        assert row["order"] == "AB" and row["skill"] == "plan"
        assert row["references"] == {"A": 0, "B": 1}
        assert row["texts"]["A"].strip() and row["texts"]["B"].strip()

    def test_盲评输出非法时抛错不兜底(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class BadJudge:
            def __init__(self, settings: Any, *, client: Any = None) -> None:
                pass

            async def judge(self, *args: Any, **kwargs: Any) -> dict[str, str]:
                return skill_ab_eval.parse_ab_judgment('{"winner": "9"}')

        async def fake_generate(case: Any, arm: str, rules: Any, settings: Any, *, client: Any = None) -> dict:
            return {"text": f"{arm} 稿", "references": []}

        monkeypatch.setattr(skill_ab_eval, "ABJudge", BadJudge)
        monkeypatch.setattr(skill_ab_eval, "generate_arm", fake_generate)
        monkeypatch.setattr(skill_ab_eval, "material_context", lambda case, rules: "素材")
        with pytest.raises(ValueError, match="winner"):
            asyncio.run(skill_ab_eval.run_case(_case("plan", node="开学"), [], _settings(ai_provider="mock")))


class TestSummarizeAndRunner:
    def test_汇总与分技能符号检验(self) -> None:
        rows: list[dict[str, Any]] = (
            [{"skill": "plan", "winner": w} for w in ("B", "B", "B", "B", "A", "tie")]
            + [{"skill": "news", "winner": "tie"} for _ in range(6)]
            + [{"skill": "speech", "winner": "B"} for _ in range(6)]
            + [{"skill": "plan", "error": "超时"}]
        )
        s = skill_ab_eval.summarize(rows)
        assert s["suite"] == "ab" and s["cases"] == 19 and s["errors"] == 1
        assert (s["pairs"], s["aWins"], s["bWins"], s["ties"]) == (18, 1, 10, 7)
        assert s["decided"] == 11 and s["bWinRate"] == round(10 / 11, 3)
        assert s["bySkill"]["plan"]["pairs"] == 6
        assert s["bySkill"]["plan"]["bWinRate"] == 0.8
        assert s["bySkill"]["news"]["decided"] == 0 and s["bySkill"]["news"]["pValue"] == 1.0
        assert s["bySkill"]["speech"]["significant"] is True
        assert s["bySkill"]["speech"]["pValue"] == round(2 / 64, 4)

    def test_明细表与汇总输出(self, capsys: pytest.CaptureFixture[str]) -> None:
        rows = [
            {"id": "plan-a", "skill": "plan", "order": "AB", "winner": "B", "reason": "更具体"},
            {"id": "news-b", "skill": "news", "error": "超时"},
        ]
        skill_ab_eval.print_table(rows)
        out = capsys.readouterr().out
        assert "plan-a" in out and "B（完整）" in out and "执行失败" in out

        report = runner.build_report([
            {"suite": "ab", "status": "ran", "summary": skill_ab_eval.summarize(
                [{"skill": "speech", "winner": "B"} for _ in range(6)]
            )},
        ])
        assert report["overall"]["abBWinRate"] == 1.0
        assert report["overall"]["abPValue"] == round(2 / 64, 4)
        assert report["overall"]["abSignificant"] is True
        runner.print_summary(report)
        printed = capsys.readouterr().out
        assert "- ab: B 胜 6 / A 胜 0 / 平 0" in printed
        assert "符号检验 p=" in printed and "致辞" in printed

    def test_runner分发与用例读取(self) -> None:
        called: list[str] = []

        def fake_ab() -> dict:
            called.append("ab")
            return {"suite": "ab", "status": "skipped", "reason": "未配置"}

        res = runner.run_suite("ab", run_ab=fake_ab)
        assert called == ["ab"] and res["suite"] == "ab"
        assert len(runner.list_cases("ab")) == 30
        assert "ab" not in runner.DEFAULT_SUITES
