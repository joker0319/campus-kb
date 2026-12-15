"""成稿评测脚本的自测：只验证判定逻辑，不调用模型。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from evals import compose_eval


def _result(paragraphs: list[tuple[str, list[str]]], *, errors: int = 0, plain: str = "") -> dict:
    return {
        "article": {
            "title": "标题",
            "lead": "",
            "sections": [{
                "heading": "",
                "paragraphs": [{"text": t, "cites": c} for t, c in paragraphs],
            }],
        },
        "plain": plain,
        "markdown": "",
        "review": {"counts": {"total": errors, "error": errors, "warn": 0, "info": 0}},
        "citations": {"mode": "grounded"},
        "style": {"name": "测试体"},
    }


def _case(**expect) -> dict:
    base = {
        "paragraphs": [1, 8], "chars": [1, 1000], "maxPressVerbs": 0,
        "maxErrors": 0, "maxBanned": 0, "minCitationCoverage": 0.5,
    }
    base.update(expect)
    return {"id": "t", "topic": "选题", "platform": "xhs", "expect": base, "mustMention": []}


class TestEvaluate:
    def test_passes_when_all_checks_ok(self) -> None:
        row = compose_eval.evaluate(
            _case(), _result([("五一开放日很好逛。", ["A1"]), ("就这样。", ["A2"])])
        )
        assert row["passed"] is True
        assert row["coverage"] == 1.0

    def test_flags_press_verbs(self) -> None:
        row = compose_eval.evaluate(
            _case(), _result([("学校举行了开放日活动。", ["A1"])])
        )
        assert row["pressVerbs"] == 1
        assert row["checks"]["通稿动词"] is False
        assert row["passed"] is False

    def test_flags_unsupported_facts(self) -> None:
        """含数字却没有引用的段落，是发布时最容易出事的编造。"""
        row = compose_eval.evaluate(
            _case(minCitationCoverage=0.0),
            _result([("共有五万人次参与。", []), ("有据内容。", ["A1"])]),
        )
        assert len(row["unsupportedFacts"]) == 1
        assert "五万人次" in row["unsupportedFacts"][0]

    def test_flags_out_of_range_paragraphs(self) -> None:
        paras = [(f"第{i}段。", ["A1"]) for i in range(12)]
        row = compose_eval.evaluate(_case(paragraphs=[4, 8]), _result(paras))
        assert row["paragraphs"] == 12
        assert row["checks"]["段数"] is False

    def test_flags_checker_errors(self) -> None:
        row = compose_eval.evaluate(
            _case(), _result([("有据内容。", ["A1"])], errors=2)
        )
        assert row["checks"]["规范错误"] is False

    def test_flags_banned_words(self) -> None:
        banned = "yyds"
        row = compose_eval.evaluate(
            _case(), _result([("有据内容。", ["A1"])], plain=f"这篇{banned}")
        )
        assert banned in row["bannedHits"]
        assert row["checks"]["禁用词"] is False

    def test_flags_low_coverage(self) -> None:
        row = compose_eval.evaluate(
            _case(minCitationCoverage=0.8),
            _result([("有据。", ["A1"]), ("无据。", []), ("也无据。", [])]),
        )
        assert row["coverage"] == 0.33
        assert row["checks"]["引用覆盖"] is False

    def test_missing_required_phrase(self) -> None:
        case = _case()
        case["mustMention"] = ["招生"]
        row = compose_eval.evaluate(case, _result([("讲校园生活。", ["A1"])]))
        assert row["missing"] == ["招生"]
        assert row["checks"]["必要信息"] is False


class TestGroundedRate:
    """「有没有素材支撑」要按有据段落比例判，不能只看 mode 一个词。"""

    def test_all_paragraphs_cited_passes(self) -> None:
        row = compose_eval.evaluate(
            _case(minGroundedRate=1.0),
            _result([("有据。", ["A1"]), ("也有据。", ["A2"])]),
        )
        assert row["groundedRate"] == 1.0
        assert row["checks"]["有据比例"] is True

    def test_partial_grounded_fails_strict_platform(self) -> None:
        """公众号逐段有据：两条里一条没引用就不达标。"""
        row = compose_eval.evaluate(
            _case(minGroundedRate=1.0),
            _result([("有据。", ["A1"]), ("无据。", [])]),
        )
        assert row["groundedRate"] == 0.5
        assert row["checks"]["有据比例"] is False

    def test_xhs_allows_some_general(self) -> None:
        """小红书允许通识段，阈值 0.8 下 4/5 有据可通过。"""
        row = compose_eval.evaluate(
            _case(minGroundedRate=0.8),
            _result([
                ("有据。", ["A1"]), ("有据。", ["A2"]),
                ("有据。", ["A3"]), ("有据。", ["A4"]), ("没引用。", []),
            ]),
        )
        assert row["groundedRate"] == 0.8
        assert row["checks"]["有据比例"] is True

    def test_mode_is_reported(self) -> None:
        row = compose_eval.evaluate(_case(), _result([("有据。", ["A1"])]))
        assert row["mode"] == "grounded"


class TestCells:
    def test_unsupported_facts_rejected_by_default(self) -> None:
        """不再默认放行 1 段无据硬事实。"""
        row = compose_eval.evaluate(
            _case(), _result([("来了五万人次。", [])])
        )
        assert row["checks"]["无据硬事实"] is False

class TestCasesFile:
    def test_cases_load_and_are_complete(self) -> None:
        cases = compose_eval.load_cases()
        assert len(cases) >= 6
        ids = {c["id"] for c in cases}
        assert len(ids) == len(cases)  # id 不能重复
        # 三类选题各两条，覆盖双平台
        categories = {c["category"] for c in cases}
        assert {"开放日", "招生", "学术成果"} <= categories
        platforms = {c["platform"] for c in cases}
        assert platforms == {"wechat", "xhs"}

    def test_missing_field_raises(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.json"
        bad.write_text(json.dumps({"cases": [{"id": "x", "topic": "t"}]}), encoding="utf-8")
        with pytest.raises(ValueError):
            compose_eval.load_cases(bad)

    def test_empty_cases_raises(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty.json"
        empty.write_text(json.dumps({"cases": []}), encoding="utf-8")
        with pytest.raises(ValueError):
            compose_eval.load_cases(empty)


class TestSummarize:
    def test_pass_rate_and_totals(self) -> None:
        rows = [
            {"passed": True, "avgSentence": 20, "unsupportedFacts": []},
            {"passed": False, "avgSentence": 40, "unsupportedFacts": ["a", "b"]},
        ]
        summary = compose_eval.summarize(rows)
        assert summary["cases"] == 2
        assert summary["passed"] == 1
        assert summary["passRate"] == 0.5
        assert summary["avgSentence"] == 30.0
        assert summary["totalUnsupportedFacts"] == 2


class TestKeyFacts:
    """字数够不代表信息全，信息点覆盖专治「薄稿」。"""

    def _case(self, key_facts: list[str], min_rate: float = 0.6) -> dict:
        return {
            "id": "t", "topic": "选题", "platform": "xhs", "keyFacts": key_facts,
            "expect": {
                "paragraphs": [1, 8], "chars": [1, 1000], "maxPressVerbs": 0,
                "maxErrors": 0, "maxBanned": 0, "minCitationCoverage": 0.5,
                "minKeyFacts": min_rate,
            },
        }

    def test_all_present(self) -> None:
        row = compose_eval.evaluate(
            self._case(["41", "2%"]),
            _result([("41 位学者入选全球前 2% 榜单。", ["A1"])]),
        )
        assert row["keyRate"] == 1.0
        assert row["checks"]["信息点"] is True

    def test_missing_fact_fails(self) -> None:
        row = compose_eval.evaluate(
            self._case(["41", "2%", "榜单"], 1.0),
            _result([("41 位学者入选。", ["A1"])]),
        )
        assert row["keyRate"] == 0.33
        assert row["keyMissed"] == ["2%", "榜单"]
        assert row["checks"]["信息点"] is False

    def test_alternative_writing_counts(self) -> None:
        """「五万」和「5万」是同一条信息的两种写法，任一命中即算。"""
        row = compose_eval.evaluate(
            self._case(["五万|5万"]),
            _result([("共有 5万 人次参与。", ["A1"])]),
        )
        assert row["keyRate"] == 1.0

    def test_no_key_facts_passes_by_default(self) -> None:
        row = compose_eval.evaluate(
            {"id": "t", "topic": "x", "platform": "xhs", "expect": {
                "paragraphs": [1, 8], "chars": [1, 1000], "maxPressVerbs": 0,
                "maxErrors": 0, "maxBanned": 0, "minCitationCoverage": 0.5,
            }},
            _result([("有据。", ["A1"])]),
        )
        assert row["keyRate"] == 1.0
        assert row["checks"]["信息点"] is True


class TestMustMentionAliases:
    """mustMention 用 | 写同义写法时，任一命中即算——否则合格稿会被误杀。"""

    def test_alias_any_match(self) -> None:
        case = _case()
        case["mustMention"] = ["宠物|萌宠|羊驼"]
        row = compose_eval.evaluate(case, _result([("校园里来了羊驼。", ["A1"])]))
        assert row["missing"] == []
        assert row["checks"]["必要信息"] is True

    def test_all_alias_missing_fails(self) -> None:
        case = _case()
        case["mustMention"] = ["宠物|萌宠|羊驼"]
        row = compose_eval.evaluate(case, _result([("讲校园生活。", ["A1"])]))
        assert row["missing"] == ["宠物|萌宠|羊驼"]
        assert row["checks"]["必要信息"] is False
