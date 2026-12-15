"""平台层测试：公众号 / 小红书共用检索库，仅在输出格式与文体集合上分流。"""

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import checker
from api import compose, deepseek, styles
from api.main import app

from test_api import _FakeAgentClient

KB = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def client() -> TestClient:
    return TestClient(app)


class TestPlatformResolve:
    def test_known_platforms(self) -> None:
        assert styles.resolve_platform("wechat")["id"] == "wechat"
        assert styles.resolve_platform("xhs")["id"] == "xhs"

    def test_unknown_and_blank_fall_back_to_wechat(self) -> None:
        """前端版本不一致时按公众号处理，不要 422 打断整个请求。"""
        assert styles.resolve_platform("weibo")["id"] == "wechat"
        assert styles.resolve_platform(None)["id"] == "wechat"
        assert styles.resolve_platform("  ")["id"] == "wechat"

    def test_style_sets_do_not_overlap(self) -> None:
        assert set(styles.style_ids("wechat")) == {"news", "celebration", "speech"}
        assert set(styles.style_ids("xhs")) == {"note", "flash"}


class TestPlatformStyleRouting:
    def test_xhs_auto_defaults_to_note(self) -> None:
        assert styles.resolve_style("auto", "写一篇校园开放日笔记", "xhs")["id"] == "note"

    def test_xhs_auto_routes_flash_on_good_news(self) -> None:
        assert styles.resolve_style("auto", "我校学者入选全球榜单", "xhs")["id"] == "flash"

    def test_cross_platform_style_rejudged(self) -> None:
        """小红书请求里带了公众号文体 speech，不能照搬致辞骨架。"""
        spec = styles.resolve_style("speech", "写一篇校园开放日笔记", "xhs")
        assert spec["id"] == "note"
        assert spec["platform"] == "xhs"

    def test_wechat_default_unchanged(self) -> None:
        assert styles.resolve_style("auto", "写一篇会议报道")["id"] == "news"

    def test_meta_carries_platform(self) -> None:
        spec = styles.XHS_STYLES["note"]
        meta = styles.style_meta(spec, "note")
        assert meta == {"id": "note", "name": "校园笔记", "auto": False, "platform": "xhs"}
        assert styles.style_meta(spec, "auto")["auto"] is True


class TestPlatformPrompt:
    def test_xhs_block_states_short_form_and_tags(self) -> None:
        block = styles.style_block(styles.XHS_STYLES["note"])
        assert "小红书" in block
        assert "20 个字" in block or "20 字" in block
        assert "话题标签" in block
        assert "heading" in block

    def test_wechat_block_keeps_sections(self) -> None:
        block = styles.style_block(styles.WECHAT_STYLES["news"])
        assert "微信公众号" in block
        assert "每节一个 heading" in block


class TestParseTags:
    def test_tags_normalized(self) -> None:
        raw = json.dumps({
            "title": "开放日来啦",
            "lead": "钩子",
            "sections": [{"heading": "", "paragraphs": [{"text": "正文", "cites": []}]}],
            "tags": ["校园开放日", "#港城莞", "校园开放日", "  ", "生活"],
        }, ensure_ascii=False)
        article = compose.parse_article(raw)
        assert article["tags"] == ["#校园开放日", "#港城莞", "#生活"]

    def test_tags_capped_at_eight(self) -> None:
        raw = json.dumps({
            "title": "t",
            "lead": "l",
            "sections": [{"heading": "", "paragraphs": [{"text": "正文", "cites": []}]}],
            "tags": [f"#标签{i}" for i in range(12)],
        }, ensure_ascii=False)
        assert len(compose.parse_article(raw)["tags"]) == 8

    def test_missing_tags_default_empty(self) -> None:
        raw = json.dumps({
            "title": "t",
            "lead": "l",
            "sections": [{"heading": "", "paragraphs": [{"text": "正文", "cites": []}]}],
        }, ensure_ascii=False)
        assert compose.parse_article(raw)["tags"] == []


class TestPlainExport:
    def test_plain_has_no_markdown_symbols(self) -> None:
        article = {
            "title": "开放日来啦",
            "lead": "今天带你逛校园。",
            "sections": [
                {"heading": "", "paragraphs": [{"text": "第一段。", "cites": ["A1"]}]},
            ],
            "tags": ["#校园开放日", "#港城莞"],
        }
        plain = compose.article_to_plain(article)
        assert "# 开放日" not in plain
        assert "[A1]" not in plain
        assert "第一段。" in plain
        assert plain.rstrip().endswith("#校园开放日 #港城莞")

    def test_markdown_keeps_citations(self) -> None:
        """公众号导出仍要带引用编号，供编辑核对出处。"""
        article = {
            "title": "标题",
            "lead": "导语",
            "sections": [{"heading": "小节", "paragraphs": [{"text": "正文。", "cites": ["A1"]}]}],
            "tags": [],
        }
        assert "[A1]" in compose.article_to_markdown(article)


def _run_xhs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, style: str = "auto") -> tuple[dict, list]:
    (tmp_path / "openday_WX.txt").write_text(
        "香港城市大学（东莞）举办校园开放日，逾千名高中生到访。\n", encoding="utf-8"
    )
    monkeypatch.setenv("CAMPUS_CORPUS_DIR", str(tmp_path))
    payload = {
        "title": "开放日来啦🎉",
        "lead": "今天带你看校园。",
        "sections": [{"heading": "", "paragraphs": [{"text": "逾千名高中生到访。", "cites": ["A1"]}]}],
        "tags": ["校园开放日", "#港城莞"],
        "imageSuggestions": [{"after": "第1段", "description": "校门合影"}],
    }
    fake = _FakeAgentClient([
        {"choices": [{"message": {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)}}]}
    ])
    rules, _ = checker.load_rules()
    settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
    result = asyncio.run(
        compose.compose_article(
            "写一篇校园开放日笔记", rules, settings=settings, client=fake,
            style=style, platform="xhs",
        )
    )
    return result, fake.calls


class TestComposeXhs:
    def test_prompt_and_result_shape(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        result, calls = _run_xhs(monkeypatch, tmp_path)
        system = calls[0]["json"]["messages"][0]["content"]
        # 平台格式进 prompt：短段、标签、不分节
        assert "小红书" in system
        assert "话题标签" in system
        assert "小红书笔记" in calls[0]["json"]["messages"][1]["content"]

        assert result["platform"] == {"id": "xhs", "name": "小红书"}
        assert result["style"]["platform"] == "xhs"
        assert result["meta"]["platform"] == "xhs"
        # 小红书不排公众号版式，正文用纯文本
        assert result["html"] == ""
        assert "#校园开放日" in result["plain"]
        # 账号固定标签会自动补齐并排在前面，模型给的场景标签保留、重复的去重
        assert result["article"]["tags"] == [
            "#香港城市大学东莞", "#港城大东莞", "#港城莞", "#校园开放日",
        ]

    def test_citation_and_review_still_run(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """换平台不能削弱底线：引用核对与规范检查照旧。"""
        result, _ = _run_xhs(monkeypatch, tmp_path)
        assert result["citations"]["grounded"] is True
        assert result["review"]["counts"]["total"] == 0

    def test_wechat_result_has_no_plain(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        (tmp_path / "news_WX.txt").write_text("香港城市大学（东莞）举行会议。\n", encoding="utf-8")
        monkeypatch.setenv("CAMPUS_CORPUS_DIR", str(tmp_path))
        payload = {
            "title": "会议举行",
            "lead": "导语",
            "sections": [{"heading": "小节", "paragraphs": [{"text": "正文。", "cites": ["A1"]}]}],
            "imageSuggestions": [],
        }
        fake = _FakeAgentClient([
            {"choices": [{"message": {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)}}]}
        ])
        rules, _ = checker.load_rules()
        settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
        result = asyncio.run(
            compose.compose_article("写一篇会议报道", rules, settings=settings, client=fake, style="news")
        )
        assert result["platform"]["id"] == "wechat"
        assert result["plain"] == ""
        assert "<section" in result["html"]


class TestComposeHttp:
    def test_platform_field_accepted(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """请求体带 platform 不应被 422 拒绝；未配置密钥时明确 503。"""
        monkeypatch.setattr(
            deepseek, "get_settings", lambda: deepseek.Settings(deepseek_api_key="")
        )
        resp = client.post("/api/compose", json={"topic": "写一篇开放日笔记", "platform": "xhs"})
        assert resp.status_code == 503

    def test_unknown_platform_not_rejected(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            deepseek, "get_settings", lambda: deepseek.Settings(deepseek_api_key="")
        )
        resp = client.post("/api/compose", json={"topic": "写一篇会议报道", "platform": "weibo"})
        assert resp.status_code == 503


class TestLeadDedupe:
    """模型常把导语写成正文首段的翻版，导出时不能同一句话连着出现两遍。"""

    def _article(self, lead: str, first: str) -> dict:
        return {
            "title": "标题",
            "lead": lead,
            "sections": [{"heading": "", "paragraphs": [{"text": first, "cites": ["A1"]}]}],
            "tags": ["#香港城市大学东莞"],
        }

    def test_plain_skips_duplicate_lead(self) -> None:
        sentence = "五一小长假第一天，我挤进了校园开放日。"
        plain = compose.article_to_plain(self._article(sentence, sentence))
        assert plain.count(sentence) == 1

    def test_markdown_skips_duplicate_lead(self) -> None:
        sentence = "五一小长假第一天，我挤进了校园开放日。"
        md = compose.article_to_markdown(self._article(sentence, sentence))
        assert md.count(sentence) == 1

    def test_keeps_distinct_lead(self) -> None:
        plain = compose.article_to_plain(
            self._article("先给你一个钩子。", "正文第一段从这里开始。")
        )
        assert "先给你一个钩子。" in plain
        assert "正文第一段从这里开始。" in plain

    def test_keeps_lead_when_body_empty(self) -> None:
        article = {"title": "标题", "lead": "只有导语", "sections": [], "tags": []}
        assert "只有导语" in compose.article_to_plain(article)


class TestLeadDedupe:
    """模型常把导语写成正文首段的翻版，导出时不能同一句话连着出现两遍。"""

    def _article(self, lead: str, first: str) -> dict:
        return {
            "title": "标题",
            "lead": lead,
            "sections": [{"heading": "", "paragraphs": [{"text": first, "cites": ["A1"]}]}],
            "tags": ["#香港城市大学东莞"],
        }

    def test_plain_skips_duplicate_lead(self) -> None:
        sentence = "五一小长假第一天，我挤进了校园开放日。"
        plain = compose.article_to_plain(self._article(sentence, sentence))
        assert plain.count(sentence) == 1

    def test_markdown_skips_duplicate_lead(self) -> None:
        sentence = "五一小长假第一天，我挤进了校园开放日。"
        md = compose.article_to_markdown(self._article(sentence, sentence))
        assert md.count(sentence) == 1

    def test_keeps_distinct_lead(self) -> None:
        plain = compose.article_to_plain(
            self._article("先给你一个钩子。", "正文第一段从这里开始。")
        )
        assert "先给你一个钩子。" in plain
        assert "正文第一段从这里开始。" in plain

    def test_keeps_lead_when_body_empty(self) -> None:
        article = {"title": "标题", "lead": "只有导语", "sections": [], "tags": []}
        assert "只有导语" in compose.article_to_plain(article)


class TestCapParagraphs:
    """段数靠提示词守不住，由后端合并收口；合并只拼接，不能丢内容或出处。"""

    def _article(self, texts: list[str]) -> dict:
        return {
            "title": "标题",
            "lead": "",
            "sections": [{
                "heading": "",
                "paragraphs": [
                    {"text": t, "cites": [f"A{i + 1}"]} for i, t in enumerate(texts)
                ],
            }],
            "tags": [],
        }

    def test_merges_down_to_limit(self) -> None:
        texts = [f"这是第{i}段的内容，长度差不多。" for i in range(11)]
        article = compose._cap_paragraphs(self._article(texts), 8)
        paras = article["sections"][0]["paragraphs"]
        assert len(paras) == 8

    def test_keeps_all_text_and_cites(self) -> None:
        texts = [f"这是第{i}段的内容，长度差不多。" for i in range(11)]
        article = compose._cap_paragraphs(self._article(texts), 8)
        merged = "".join(p["text"] for p in article["sections"][0]["paragraphs"])
        assert merged == "".join(texts)  # 一个字都不能丢
        cites = [c for p in article["sections"][0]["paragraphs"] for c in p["cites"]]
        assert set(cites) == {f"A{i + 1}" for i in range(11)}

    def test_noop_when_within_limit(self) -> None:
        texts = ["一。", "二。", "三。"]
        article = self._article(texts)
        out = compose._cap_paragraphs(article, 8)
        assert out["sections"][0]["paragraphs"] == article["sections"][0]["paragraphs"]

    def test_shortest_paragraph_absorbs_first(self) -> None:
        """极短段应被合并掉，长段保留完整。"""
        texts = ["这是一段很长很长的场景描写，讲了当天的天气和人群。" * 2, "短。", "另一段正常长度的正文内容。"]
        article = compose._cap_paragraphs(self._article(texts), 2)
        paras = article["sections"][0]["paragraphs"]
        assert len(paras) == 2
        assert "短。" in paras[0]["text"] or "短。" in paras[1]["text"]


class TestCapParagraphs:
    """段数靠提示词守不住，由后端合并收口；合并只拼接，不能丢内容或出处。"""

    def _article(self, texts: list[str]) -> dict:
        return {
            "title": "标题",
            "lead": "",
            "sections": [{
                "heading": "",
                "paragraphs": [
                    {"text": t, "cites": [f"A{i + 1}"]} for i, t in enumerate(texts)
                ],
            }],
            "tags": [],
        }

    def test_merges_down_to_limit(self) -> None:
        texts = [f"这是第{i}段的内容，长度差不多。" for i in range(11)]
        article = compose._cap_paragraphs(self._article(texts), 8)
        paras = article["sections"][0]["paragraphs"]
        assert len(paras) == 8

    def test_keeps_all_text_and_cites(self) -> None:
        texts = [f"这是第{i}段的内容，长度差不多。" for i in range(11)]
        article = compose._cap_paragraphs(self._article(texts), 8)
        merged = "".join(p["text"] for p in article["sections"][0]["paragraphs"])
        assert merged == "".join(texts)  # 一个字都不能丢
        cites = [c for p in article["sections"][0]["paragraphs"] for c in p["cites"]]
        assert set(cites) == {f"A{i + 1}" for i in range(11)}

    def test_noop_when_within_limit(self) -> None:
        texts = ["一。", "二。", "三。"]
        article = self._article(texts)
        out = compose._cap_paragraphs(article, 8)
        assert out["sections"][0]["paragraphs"] == article["sections"][0]["paragraphs"]

    def test_shortest_paragraph_absorbs_first(self) -> None:
        """极短段应被合并掉，长段保留完整。"""
        texts = ["这是一段很长很长的场景描写，讲了当天的天气和人群。" * 2, "短。", "另一段正常长度的正文内容。"]
        article = compose._cap_paragraphs(self._article(texts), 2)
        paras = article["sections"][0]["paragraphs"]
        assert len(paras) == 2
        assert "短。" in paras[0]["text"] or "短。" in paras[1]["text"]


class TestExpressiveParagraph:
    """结尾互动句不需要出处，不能因此把整篇判成通识成稿。"""

    def _article(self, *texts_cites: tuple[str, list[str]]) -> dict:
        return {
            "title": "标题", "lead": "",
            "sections": [{"heading": "", "paragraphs": [
                {"text": t, "cites": c} for t, c in texts_cites
            ]}],
            "tags": [],
        }

    def test_interaction_sentence_does_not_trigger_general(self) -> None:
        article = self._article(
            ("逾五万人次参与开放日。", ["A1"]),
            ("你最想先冲哪个环节？评论区告诉我。", []),
        )
        cites = compose.check_citations(article, [{"ref": "A1", "text": "素材"}])
        assert cites["mode"] == "grounded"
        assert cites["generalParagraphs"] == 0
        assert cites["paragraphCount"] == 2  # 仍计入总段数

    def test_factual_uncited_paragraph_still_flagged(self) -> None:
        """含数字的无据段落不能被豁免。"""
        article = self._article(
            ("逾五万人次参与开放日。", ["A1"]),
            ("现场还来了 300 位家长，一起逛了图书馆。", []),
        )
        cites = compose.check_citations(article, [{"ref": "A1", "text": "素材"}])
        assert cites["mode"] == "general"
        assert cites["generalParagraphs"] == 1

    def test_long_unverified_paragraph_still_flagged(self) -> None:
        """超过 60 字的长段即使有互动词，也不能当表达性段落放过。"""
        body = "校园生活是每个人成长路上很特别的一段经历，你最该做的是" * 3
        article = self._article(("正文有据。", ["A1"]), (body, []))
        cites = compose.check_citations(article, [{"ref": "A1", "text": "素材"}])
        assert cites["mode"] == "general"

    def test_detects_chinese_numbers_as_hard_facts(self) -> None:
        assert compose.is_expressive_paragraph("来了五万位同学，你也去看看？") is False
        assert compose.is_expressive_paragraph("你也想来看看吗？评论区聊聊") is True


class TestExpressiveParagraph:
    """结尾互动句不需要出处，不能因此把整篇判成通识成稿。"""

    def _article(self, *texts_cites: tuple[str, list[str]]) -> dict:
        return {
            "title": "标题", "lead": "",
            "sections": [{"heading": "", "paragraphs": [
                {"text": t, "cites": c} for t, c in texts_cites
            ]}],
            "tags": [],
        }

    def test_interaction_sentence_does_not_trigger_general(self) -> None:
        article = self._article(
            ("逾五万人次参与开放日。", ["A1"]),
            ("你最想先冲哪个环节？评论区告诉我。", []),
        )
        cites = compose.check_citations(article, [{"ref": "A1", "text": "素材"}])
        assert cites["mode"] == "grounded"
        assert cites["generalParagraphs"] == 0
        assert cites["paragraphCount"] == 2  # 仍计入总段数

    def test_factual_uncited_paragraph_still_flagged(self) -> None:
        """含数字的无据段落不能被豁免。"""
        article = self._article(
            ("逾五万人次参与开放日。", ["A1"]),
            ("现场还来了 300 位家长，一起逛了图书馆。", []),
        )
        cites = compose.check_citations(article, [{"ref": "A1", "text": "素材"}])
        assert cites["mode"] == "general"
        assert cites["generalParagraphs"] == 1

    def test_long_unverified_paragraph_still_flagged(self) -> None:
        """超过 60 字的长段即使有互动词，也不能当表达性段落放过。"""
        body = "校园生活是每个人成长路上很特别的一段经历，你最该做的是" * 3
        article = self._article(("正文有据。", ["A1"]), (body, []))
        cites = compose.check_citations(article, [{"ref": "A1", "text": "素材"}])
        assert cites["mode"] == "general"

    def test_detects_chinese_numbers_as_hard_facts(self) -> None:
        assert compose.is_expressive_paragraph("来了五万位同学，你也去看看？") is False
        assert compose.is_expressive_paragraph("你也想来看看吗？评论区聊聊") is True


class TestSovereigntyExclude:
    """「港澳台联招」是联招考试的专名，不能按集体提法要求补「地区」。"""

    def test_exclude_covers_terms(self) -> None:
        import json
        import re
        from pathlib import Path

        rules = json.loads(
            (Path(__file__).parent.parent / "rules/sovereignty.json").read_text(encoding="utf-8")
        )["rules"]
        rule = next(r for r in rules if r["id"] == "SOEV-003")
        excl = rule["params"]["terms"][0]["exclude"]
        assert re.search(excl, "港澳台联招考试"), "豁免应覆盖「港澳台联招」"
        assert re.search(excl, "港澳台侨联招"), "豁免应覆盖「港澳台侨联招」"
        assert re.search(excl, "港澳台办"), "豁免应覆盖「港澳台办」"
        assert re.search(excl, "港澳台学生28人"), "官方写法「港澳台学生」应豁免"
        assert re.search(excl, "港澳台及国际生同期入学"), "官方写法「港澳台及国际生」应豁免"
        assert not re.search(excl, "港澳台和国际媒体"), "其它裸写不应被豁免"
