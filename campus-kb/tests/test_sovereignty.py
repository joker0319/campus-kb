"""港澳台表述规则（rules/sovereignty.json）回归测试。

规则依据：《香港城市大学（东莞）常用表述规范手册 20260618》三、常用信息：
港澳台与领土主权。用户 2026-11-25 裁决：SOEV-003 保持 error，不降级，
只补专有名词豁免（「港澳台侨联招」这类全称改了就错）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import checker

RULES = json.loads(
    (Path(checker.ROOT) / "rules" / "sovereignty.json").read_text(encoding="utf-8")
)["rules"]
BY_ID = {r["id"]: r for r in RULES}


def hits(rule_id: str, text: str) -> list[dict]:
    return checker.HANDLERS[BY_ID[rule_id]["type"]](BY_ID[rule_id], text)


class TestRequireContext:
    """SOEV-003：集体表述港澳台须带「地区/同胞/暨」。"""

    @pytest.mark.parametrize(
        "text",
        [
            "港澳台和国际媒体均有报道",
            "面向港澳台招生",
        ],
    )
    def test_bare_mention_flagged(self, text):
        assert len(hits("SOEV-003", text)) == 1, text

    @pytest.mark.parametrize(
        "text",
        [
            "港澳台及国际生同期入学",
            "港澳台学生28人、国际新生6人",
        ],
    )
    def test_official_wording_exempt(self, text):
        """官方推文原话就这么写；规则不改写官方称呼（2026-12-15 用户裁决 A）。"""
        assert hits("SOEV-003", text) == [], text

    @pytest.mark.parametrize(
        "text",
        [
            "港澳台地区学生28人",
            "港澳台同胞共叙情谊",
            "海峡两岸暨港澳台青年论坛",
        ],
    )
    def test_qualified_mention_passes(self, text):
        assert hits("SOEV-003", text) == [], text

    @pytest.mark.parametrize(
        "text",
        [
            "港澳台侨联招、台湾学测、香港中学文凭考试均可报考",
            "校港澳台办负责对接",
            "港澳台事务办公室设在国际交流处",
        ],
    )
    def test_proper_noun_exempt(self, text):
        """专有名词豁免：改了反而错，不应报错。"""
        assert hits("SOEV-003", text) == [], text

    def test_exempt_does_not_leak_to_neighbors(self):
        """豁免只覆盖命中区间：同句里另一个没豁免的裸写仍要报。"""
        text = "港澳台侨联招录取6人，港澳台和国际媒体均有报道"
        found = hits("SOEV-003", text)
        assert len(found) == 1
        assert found[0]["hit"] == "港澳台"

    def test_exclude_configured(self):
        term = BY_ID["SOEV-003"]["params"]["terms"][0]
        assert term["exclude"], "专有名词豁免必须显式声明，禁止散落在代码里"
        assert "港澳台侨" in term["exclude"]


class TestOtherSovereigntyRules:
    def test_macau_flagged_but_university_exempt(self):
        assert hits("SOEV-001", "赴澳门（Macau）交流") != []
        assert hits("SOEV-001", "澳门大学（University of Macau）") == []

    def test_parallel_wording_forbidden(self):
        assert hits("SOEV-002", "中、港、台三地学者参会") != []
        assert hits("SOEV-002", "两岸四地高校论坛") != []
        assert hits("SOEV-002", "海峡两岸暨香港高校论坛") == []

    def test_formal_document_needs_sovereignty(self):
        assert hits("SOEV-004", "香港、澳门、台湾地区学生") != []
        assert hits("SOEV-004", "中国香港、中国澳门和中国台湾地区学生") == []


class TestNamingFirstMention:
    """NAME-001：全文首次出现校名须用全称。2026-12-15 用户裁决 A —— 标题也算「稿件」，
    标题里用简称就是首处违规，所以这条规则保持严格。"""

    def _hit(self, text: str) -> list[dict]:
        rules = json.loads(
            (Path(checker.ROOT) / "rules" / "naming.json").read_text(encoding="utf-8")
        )["rules"]
        rule = next(r for r in rules if r["id"] == "NAME-001")
        return checker.HANDLERS[rule["type"]](rule, text)

    def test_title_alias_first_flagged(self) -> None:
        """标题在前、正文全称：按全文首次判，标题简称要报。"""
        text = "第十一届会议在港城大（东莞）召开\n2026年11月6日，会议在香港城市大学（东莞）召开。"
        found = self._hit(text)
        assert len(found) == 1
        assert found[0]["hit"] == "港城大（东莞）"

    def test_title_fullname_first_passes(self) -> None:
        text = "香港城市大学（东莞）举办开放日\n开放日在校园举行。"
        assert self._hit(text) == []

    def test_alias_after_fullname_passes(self) -> None:
        text = "香港城市大学（东莞）举办开放日，港城莞师生踊跃参与。"
        assert self._hit(text) == []
