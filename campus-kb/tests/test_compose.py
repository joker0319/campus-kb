"""文章生成测试：检索 → 成稿 → 出处/规范校验。用假 client，不依赖网络与密钥。"""

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import checker
from api import compose, deepseek
from api.main import app

from test_api import _FakeAgentClient

KB = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def client() -> TestClient:
    return TestClient(app)


def _article_payload() -> dict:
    """模型返回的合规 JSON：所有段落都带真实素材编号 A1。"""
    return {
        "title": "港城莞科研新进展",
        "lead": "一句话导语",
        "sections": [
            {
                "heading": "科研",
                "paragraphs": [
                    {"text": "据档案记载，学校取得进展。", "cites": ["A1"]},
                ],
            }
        ],
        "imageSuggestions": [{"after": "科研", "description": "实验室照片"}],
    }


class TestGatherMaterial:
    def test_returns_numbered_blocks(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """检索结果带 A# 编号、文件名与行号；规范带 R# 编号。"""
        (tmp_path / "x_WX.txt").write_text("学校取得重要科研进展\n", encoding="utf-8")
        monkeypatch.setenv("CAMPUS_CORPUS_DIR", str(tmp_path))
        rules, _ = checker.load_rules()
        blocks, rule_items, meta = compose.gather_material("科研进展", rules)

        assert blocks
        assert blocks[0]["ref"].startswith("A")
        assert blocks[0]["file"].endswith("_WX.txt")
        assert "line" in blocks[0] and "text" in blocks[0]
        assert meta["scanned"] >= 1

    def test_empty_corpus_returns_no_blocks(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("CAMPUS_CORPUS_DIR", str(tmp_path))
        rules, _ = checker.load_rules()
        blocks, _, _ = compose.gather_material("不存在的话题", rules)
        assert blocks == []

    def test_uses_full_chunk_not_short_excerpt(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """关键事实在 96 字之外时，成稿素材必须带完整块，不能只给摘要。"""
        text = (
            "学校概况与办学理念介绍部分很长很长，反复说明校园位于松山湖科学城，"
            "坚持教研合一与两校一质，本科生从入学起就有机会进入实验室参与科研。"
            "关键事实：2027年QS世界大学排名位列第52位。"
        )
        (tmp_path / "x_WX.txt").write_text(text + "\n", encoding="utf-8")
        monkeypatch.setenv("CAMPUS_CORPUS_DIR", str(tmp_path))
        monkeypatch.setenv("CAMPUS_EMBEDDING", "off")
        rules, _ = checker.load_rules()
        blocks, _, _ = compose.gather_material("学校QS排名", rules)

        assert blocks
        assert any("第52位" in b["text"] for b in blocks)


class TestParseArticle:
    def test_parses_valid_json(self) -> None:
        article = compose.parse_article(json.dumps(_article_payload(), ensure_ascii=False))
        assert article["title"] == "港城莞科研新进展"
        assert article["sections"][0]["paragraphs"][0]["cites"] == ["A1"]
        assert article["imageSuggestions"][0]["description"] == "实验室照片"

    def test_strips_code_fence(self) -> None:
        raw = "```json\n" + json.dumps(_article_payload(), ensure_ascii=False) + "\n```"
        assert compose.parse_article(raw)["title"] == "港城莞科研新进展"

    def test_invalid_json_degrades_to_empty(self) -> None:
        article = compose.parse_article("not json")
        assert article["title"] == ""
        assert article["sections"] == []

    def test_drops_truncated_sentences(self) -> None:
        """被切断的素材句不能流到发布稿里，宁可整句丢掉。"""
        payload = _article_payload()
        payload["sections"][0]["paragraphs"][0]["text"] = (
            "学校录取最低分为62…（素材原文截断，具体分数待补充）。完整事实在此。"
        )
        text = compose.parse_article(json.dumps(payload, ensure_ascii=False))[
            "sections"
        ][0]["paragraphs"][0]["text"]
        assert "素材原文截断" not in text
        assert "…" not in text
        assert "完整事实在此。" in text

    def test_inline_cites_move_out_of_text(self) -> None:
        """模型把 [A1] 写进正文时，正文要干净、编号并回 cites，前端只渲染一次角标。"""
        payload = _article_payload()
        payload["sections"][0]["paragraphs"] = [
            {"text": "据档案记载，学校取得进展。[A1][A2]", "cites": ["A1"]},
        ]
        article = compose.parse_article(json.dumps(payload, ensure_ascii=False))
        para = article["sections"][0]["paragraphs"][0]
        assert "[A1]" not in para["text"] and "[A2]" not in para["text"]
        assert para["text"] == "据档案记载，学校取得进展。"
        # 正文明写的编号并回 cites，且与显式给的编号去重
        assert para["cites"] == ["A1", "A2"]

    def test_inline_cites_stripped_from_title_and_lead(self) -> None:
        payload = _article_payload()
        payload["title"] = "港城莞科研新进展 [A1]"
        payload["lead"] = "一句话导语[A2]"
        article = compose.parse_article(json.dumps(payload, ensure_ascii=False))
        assert article["title"] == "港城莞科研新进展"
        assert article["lead"] == "一句话导语"

    def test_fullwidth_brackets_also_stripped(self) -> None:
        payload = _article_payload()
        payload["sections"][0]["paragraphs"] = [{"text": "正文内容【A1】", "cites": []}]
        para = compose.parse_article(json.dumps(payload, ensure_ascii=False))["sections"][0][
            "paragraphs"
        ][0]
        assert para["text"] == "正文内容【A1】"  # 中文方头括号是正常正文，不改动
        assert para["cites"] == []


class TestLeadDedup:
    """导语与首段近义重复时不再单独输出导语，避免同一句话连出现两遍。"""

    def test_near_duplicate_lead_dropped(self) -> None:
        lead = "2026年9月2日，香港城市大学（东莞）2026年开学典礼在松山湖举行，1301名新生入学。"
        article = {
            "title": "开学典礼",
            "lead": lead,
            "sections": [{
                "heading": "新程开启",
                "paragraphs": [{
                    "text": "2026年9月2日，香港城市大学（东莞）2026年开学典礼在松山湖举行，1301名新生正式入学。",
                    "cites": ["A1"],
                }],
            }],
        }
        md = compose.article_to_markdown(article)
        assert lead not in md
        assert "1301名新生正式入学" in md

    def test_distinct_lead_kept(self) -> None:
        article = {
            "title": "开学典礼",
            "lead": "1301名新生开启求学新程。",
            "sections": [{
                "heading": "现场",
                "paragraphs": [{"text": "9月2日，开学典礼在松山湖展演中心大剧院举行。", "cites": ["A1"]}],
            }],
        }
        md = compose.article_to_markdown(article)
        assert "1301名新生开启求学新程" in md


class TestCheckCitations:
    def test_grounded_when_all_paragraphs_cited(self) -> None:
        blocks = [{"ref": "A1", "file": "x.txt", "line": 1, "text": "", "kind": "archive"}]
        article = compose.parse_article(json.dumps(_article_payload(), ensure_ascii=False))
        report = compose.check_citations(article, blocks)
        assert report["grounded"] is True
        assert report["uncitedParagraphs"] == 0
        assert [s["ref"] for s in report["cited"]] == ["A1"]

    def test_uncited_paragraph_flagged(self) -> None:
        blocks = [{"ref": "A1", "file": "x.txt", "line": 1, "text": "", "kind": "archive"}]
        article = {
            "sections": [{"heading": "", "paragraphs": [
                {"text": "没有出处的段落", "cites": []},
            ]}],
        }
        report = compose.check_citations(article, blocks)
        assert report["grounded"] is False
        assert report["uncitedParagraphs"] == 1

    def test_invalid_cite_flagged(self) -> None:
        blocks = [{"ref": "A1", "file": "x.txt", "line": 1, "text": "", "kind": "archive"}]
        article = {
            "sections": [{"heading": "", "paragraphs": [
                {"text": "引用了不存在的编号", "cites": ["A99"]},
            ]}],
        }
        report = compose.check_citations(article, blocks)
        assert report["invalidCites"] == ["A99"]
        assert report["grounded"] is False

    def test_placeholder_paragraph_not_counted(self) -> None:
        article = {
            "sections": [{"heading": "", "paragraphs": [
                {"text": "（素材不足，待补充）", "cites": []},
            ]}],
        }
        report = compose.check_citations(article, [])
        assert report["paragraphCount"] == 0

    def test_general_mode_marks_uncited_as_knowledge(self) -> None:
        """语料未覆盖时无引用段落算通识撰写，不冒充有据。"""
        article = {
            "sections": [{"heading": "", "paragraphs": [
                {"text": "跨年活动常有倒计时与祝福环节。", "cites": []},
            ]}],
        }
        report = compose.check_citations(article, [], mode=compose.MODE_GENERAL)
        assert report["uncitedParagraphs"] == 1
        assert report["generalParagraphs"] == 1
        assert report["mode"] == compose.MODE_GENERAL
        assert report["grounded"] is False


class TestGeneralCompose:
    """语料未覆盖的选题（如元旦跨年）也要能出完整稿，并标为通识。"""

    def _run(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, payload: dict):
        monkeypatch.setenv("CAMPUS_CORPUS_DIR", str(tmp_path))
        settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
        fake = _FakeAgentClient([
            {"choices": [{"message": {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)}}]}
        ])
        rules, _ = checker.load_rules()
        result = asyncio.run(
            compose.compose_article("写一篇元旦跨年活动的推文", rules, settings=settings, client=fake)
        )
        return result, fake.calls

    def test_empty_corpus_yields_full_article_in_general_mode(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        payload = {
            "title": "元旦跨年，与你一起奔赴新一年",
            "lead": "辞旧迎新，校园里满是期待。",
            "sections": [{"heading": "跨年的仪式感", "paragraphs": [
                {"text": "倒计时、互道祝福，是许多人迎接新年的方式。", "cites": []},
            ]}],
            "imageSuggestions": [],
        }
        result, calls = self._run(monkeypatch, tmp_path, payload)
        assert result["article"]["title"] == payload["title"]
        assert result["sources"] == []
        assert result["meta"]["mode"] == compose.MODE_GENERAL
        assert result["citations"]["mode"] == compose.MODE_GENERAL
        assert result["citations"]["generalParagraphs"] == 1
        assert result["citations"]["grounded"] is False
        user = calls[0]["json"]["messages"][1]["content"]
        assert "【通识成稿】" in user

    def test_weak_hits_with_uncited_paragraphs_not_marked_grounded(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """命中弱相关素材但成稿有无据段落时，仍判 general，不能把编造洗成有据。"""
        # 两份都含「活动 / 跨年」的弱相关素材，让检索预判为 grounded（命中 >= 2 块）
        (tmp_path / "club_WX.txt").write_text(
            "元旦跨年活动里的社团技能展示：见缝插针练排演，把训练成果搬到舞台上。\n",
            encoding="utf-8",
        )
        (tmp_path / "event_WX.txt").write_text(
            "校园文化活动丰富多彩，跨年时节各学生社团会组织节目与互动摊位。\n",
            encoding="utf-8",
        )
        payload = {
            "title": "元旦跨年", "lead": "导语",
            "sections": [{"heading": "跨年", "paragraphs": [
                {"text": "据社团素材，排练很辛苦。", "cites": ["A1"]},
                {"text": "跨年当晚举办了盛大活动，具体流程如下。", "cites": []},
            ]}], "imageSuggestions": [],
        }
        result, _ = self._run(monkeypatch, tmp_path, payload)
        assert result["citations"]["retrievalMode"] == compose.MODE_GROUNDED
        assert result["citations"]["mode"] == compose.MODE_GENERAL
        assert result["citations"]["generalParagraphs"] == 1
        assert result["citations"]["grounded"] is False
        assert result["meta"]["mode"] == compose.MODE_GENERAL

    def test_general_prompt_forbids_fabricated_facts(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        payload = {
            "title": "跨年活动", "lead": "导语",
            "sections": [{"heading": "安排", "paragraphs": [
                {"text": "活动安排以学校通知为准。", "cites": []},
            ]}], "imageSuggestions": [],
        }
        _result, calls = self._run(monkeypatch, tmp_path, payload)
        system = calls[0]["json"]["messages"][0]["content"]
        assert "严禁编造本校具体人名" in system
        assert "不要输出「（素材不足，待补充）」" in system


class TestReviewArticle:
    def test_review_skips_submission_format_rules(self) -> None:
        """公众号文章不是投稿件：SUB-* 投稿格式规则不应出现在发前检查里。"""
        rules, _ = checker.load_rules()
        article = {
            "title": "一篇公众号文章",
            "lead": "导语",
            "sections": [{"heading": "正文", "paragraphs": [
                {"text": "Macau 与 Macao 的写法需要规范，括号用（全角）。", "cites": []},
            ]}],
        }
        report = compose.review_article(article, rules)
        assert all(not f["ruleId"].startswith("SUB") for f in report["findings"])


class TestMarkdown:
    def test_includes_title_sections_and_cites(self) -> None:
        article = compose.parse_article(json.dumps(_article_payload(), ensure_ascii=False))
        md = compose.article_to_markdown(article)
        assert "# 港城莞科研新进展" in md
        assert "## 科研" in md
        assert "[A1]" in md
        assert "配图建议" in md


class TestTitleHints:
    """职务对照表从 TITLE-001 规则生成，避免模型照抄素材里的泛称职务。"""

    def test_builds_mapping_from_rule(self) -> None:
        rules, _ = checker.load_rules()
        hint = compose._title_hints(rules)
        assert "李娟=副校长（学术）" in hint
        assert "不算编造" in hint

    def test_absent_rule_yields_empty(self) -> None:
        assert compose._title_hints([{"id": "ENG-001"}]) == ""
        assert compose._title_hints([]) == ""

    def test_rule_without_people_yields_empty(self) -> None:
        rules = [{"id": "TITLE-001", "params": {"people": []}}]
        assert compose._title_hints(rules) == ""

    def test_injected_into_system_prompt(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """成稿系统提示里必须带上职务口径，否则模型无从得知该补哪几个字。"""
        (tmp_path / "news_WX.txt").write_text("港城莞举行开学典礼\n", encoding="utf-8")
        monkeypatch.setenv("CAMPUS_CORPUS_DIR", str(tmp_path))
        settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
        fake = _FakeAgentClient([
            {"choices": [{"message": {"role": "assistant", "content": json.dumps(_article_payload(), ensure_ascii=False)}}]}
        ])
        rules, _ = checker.load_rules()

        asyncio.run(compose.compose_article("写一篇开学典礼推文", rules, settings=settings, client=fake))

        system = fake.calls[0]["json"]["messages"][0]["content"]
        assert "【职务口径】" in system
        assert "李娟=副校长（学术）" in system


class TestComposeArticle:
    def test_without_key_returns_503(self, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            deepseek, "get_settings", lambda: deepseek.Settings(deepseek_api_key="")
        )
        r = client.post("/api/compose", json={"topic": "写一篇科研进展推文"})
        assert r.status_code == 503
        assert "DEEPSEEK_API_KEY" in r.json()["detail"]

    def test_short_topic_rejected(self, client: TestClient) -> None:
        assert client.post("/api/compose", json={"topic": "x"}).status_code == 422

    def test_full_pipeline_with_fake_client(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """端到端：检索真实语料 → 假模型返回文章 → 出处与规范校验。"""
        (tmp_path / "news_WX.txt").write_text("港城莞取得重大科研突破\n", encoding="utf-8")
        monkeypatch.setenv("CAMPUS_CORPUS_DIR", str(tmp_path))
        settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
        payload = _article_payload()
        fake = _FakeAgentClient([
            {"choices": [{"message": {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)}}]}
        ])
        rules, _ = checker.load_rules()

        result = asyncio.run(compose.compose_article("写一篇科研突破推文", rules, settings=settings, client=fake))

        assert result["topic"] == "写一篇科研突破推文"
        assert result["article"]["title"] == payload["title"]
        assert result["citations"]["grounded"] is True
        assert result["sources"]
        assert "A1" in result["markdown"]
        assert result["review"]["counts"]["total"] >= 0
        assert result["model"] == "test-model"
        # 请求用了 JSON 模式，且上下文带编号素材
        sent = fake.calls[0]["json"]
        assert sent["response_format"] == {"type": "json_object"}
        assert "[A1]" in sent["messages"][1]["content"]

    def test_upstream_failure_maps_to_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import httpx

        settings = deepseek.Settings(deepseek_api_key="sk-test")
        rules, _ = checker.load_rules()

        class BrokenClient:
            async def __aenter__(self): return self
            async def __aexit__(self, *_a): return False
            async def aclose(self): return None
            async def post(self, *_a, **_k):
                raise httpx.ConnectError("boom")

        with pytest.raises(deepseek.DeepSeekUnavailable):
            asyncio.run(compose.compose_article("科研", rules, settings=settings, client=BrokenClient()))


BLOCKS = [{"ref": "A1", "kind": "wechat", "text": "学校取得科研突破", "file": "x_WX.txt", "line": 3}]


class TestReviseArticle:
    """改稿：沿用原素材编号，只按指令调整被点名的部分。"""

    def test_revise_reuses_material_refs(self) -> None:
        settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
        revised_payload = _article_payload()
        revised_payload["title"] = "短标题"
        fake = _FakeAgentClient([
            {"choices": [{"message": {"role": "assistant", "content": json.dumps(revised_payload, ensure_ascii=False)}}]}
        ])
        rules, _ = checker.load_rules()
        article = compose.parse_article(json.dumps(_article_payload(), ensure_ascii=False))

        result = asyncio.run(
            compose.revise_article("科研进展", article, "标题再短一点", BLOCKS, [], rules, settings=settings, client=fake)
        )

        assert result["article"]["title"] == "短标题"
        assert result["instruction"] == "标题再短一点"
        assert result["citations"]["grounded"] is True
        assert result["meta"]["revised"] is True
        sent = fake.calls[0]["json"]["messages"]
        assert "标题再短一点" in sent[1]["content"]
        # 当前草稿与编号素材都要进上下文，否则模型改出来的引用会对不上
        assert "港城莞科研新进展" in sent[1]["content"]
        assert "[A1]" in sent[1]["content"]

    def test_empty_model_output_keeps_previous_draft(self) -> None:
        """模型返回不可解析内容时，保留原稿而不是覆盖成空白。"""
        settings = deepseek.Settings(deepseek_api_key="sk-test")
        fake = _FakeAgentClient([
            {"choices": [{"message": {"role": "assistant", "content": "抱歉，我无法完成"}}]}
        ])
        rules, _ = checker.load_rules()
        article = compose.parse_article(json.dumps(_article_payload(), ensure_ascii=False))

        result = asyncio.run(
            compose.revise_article("科研进展", article, "改标题", BLOCKS, [], rules, settings=settings, client=fake)
        )

        assert result["article"]["title"] == article["title"]
        assert result["article"]["sections"][0]["paragraphs"][0]["text"] == "据档案记载，学校取得进展。"

    def test_revise_endpoint_without_key_returns_503(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(deepseek, "get_settings", lambda: deepseek.Settings(deepseek_api_key=""))
        r = client.post(
            "/api/compose/revise",
            json={"topic": "科研", "instruction": "标题短一点", "article": _article_payload(), "sources": BLOCKS},
        )
        assert r.status_code == 503

    def test_blank_instruction_rejected(self, client: TestClient) -> None:
        r = client.post(
            "/api/compose/revise",
            json={"instruction": "", "article": _article_payload(), "sources": BLOCKS},
        )
        assert r.status_code == 422


class TestFirstMentionOrder:
    """标题与导语按出现顺序排在正文前，校名首次出现须是全文第一次。"""

    def test_title_before_body_is_checked(self) -> None:
        rules, _ = checker.load_rules()
        article = {
            "title": "第十一届会议在港城大（东莞）召开",
            "lead": "2026年11月6日，会议在香港城市大学（东莞）召开。",
            "sections": [{"heading": "", "paragraphs": [
                {"text": "会议由香港城市大学（东莞）主办。", "cites": ["A1"]},
            ]}],
        }
        report = compose.review_article(article, rules)
        assert any(f["ruleId"] == "NAME-001" for f in report["findings"])
        assert report["counts"]["error"] >= 1

    def test_full_name_in_title_passes(self) -> None:
        rules, _ = checker.load_rules()
        article = {
            "title": "香港城市大学（东莞）举办开放日",
            "lead": "逾五万人次参与。",
            "sections": [{"heading": "", "paragraphs": [
                {"text": "开放日在校园举行。", "cites": ["A1"]},
            ]}],
        }
        report = compose.review_article(article, rules)
        assert not any(f["ruleId"] == "NAME-001" for f in report["findings"])


class TestWordLimit:
    """用户明确说「用 100 个字写」：提示词要说、成稿后也要真的压下来。"""

    def test_detect_word_limit(self) -> None:
        assert compose.requested_word_limit("用100个字写") == 100
        assert compose.requested_word_limit("控制在 300 字以内") == 300
        assert compose.requested_word_limit("300字以内") == 300
        assert compose.requested_word_limit("100字左右的推文") == 100
        # 直接缀在句尾的写法也要认：「推文52字」「写一篇52字的推文」「52字」
        assert compose.requested_word_limit("写一篇介绍学校最新科研进展的推文52字") == 52
        assert compose.requested_word_limit("写一篇52字的推文") == 52
        assert compose.requested_word_limit("52字") == 52
        assert compose.requested_word_limit("压缩到80字") == 80
        # 年份、小数字、改标题这类不算字数要求
        assert compose.requested_word_limit("写一篇2025年科研推文") is None
        assert compose.requested_word_limit("标题再短一点") is None
        assert compose.requested_word_limit("写一篇5000字的") is None  # 超出合理篇幅上限
        assert compose.requested_word_limit("") is None

    def test_prompt_and_output_respect_word_limit(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        (tmp_path / "news_WX.txt").write_text("港城莞取得重大科研突破\n", encoding="utf-8")
        monkeypatch.setenv("CAMPUS_CORPUS_DIR", str(tmp_path))
        settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
        long_text = "学校在科研平台建设上取得了一系列进展，" * 12  # 远超过 100 字
        payload = _article_payload()
        payload["sections"] = [
            {"heading": "进展", "paragraphs": [
                {"text": long_text, "cites": ["A1"]},
                {"text": "第二段也写了很多内容，" * 6, "cites": ["A1"]},
            ]},
        ]
        fake = _FakeAgentClient([
            {"choices": [{"message": {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)}}]}
        ])
        rules, _ = checker.load_rules()

        result = asyncio.run(
            compose.compose_article("用100个字写一篇科研突破推文", rules, settings=settings, client=fake)
        )

        sent = fake.calls[0]["json"]["messages"][0]["content"]
        assert "用户字数要求" in sent and "100" in sent
        assert compose._word_count(result["article"]) <= 120

    def test_revise_word_limit_compresses(self) -> None:
        settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
        revised_payload = _article_payload()
        revised_payload["sections"] = [
            {"heading": "进展", "paragraphs": [
                {"text": "学校在科研平台建设上取得了一系列进展，" * 12, "cites": ["A1"]},
            ]},
        ]
        fake = _FakeAgentClient([
            {"choices": [{"message": {"role": "assistant", "content": json.dumps(revised_payload, ensure_ascii=False)}}]}
        ])
        rules, _ = checker.load_rules()
        article = compose.parse_article(json.dumps(_article_payload(), ensure_ascii=False))

        result = asyncio.run(
            compose.revise_article(
                "科研进展", article, "压缩到100字以内", BLOCKS, [], rules, settings=settings, client=fake
            )
        )

        assert compose._word_count(result["article"]) <= 120
        assert "用户字数要求" in fake.calls[0]["json"]["messages"][0]["content"]


class TestReviseSection:
    """成稿后只重写某一节：其余小节、标题、导语原样保留，目标节按新标题补检索素材。"""

    def _article(self) -> dict:
        return {
            "title": "原文标题",
            "lead": "原导语",
            "sections": [
                {"heading": "战略领航", "paragraphs": [{"text": "原第一节。", "cites": ["A1"]}]},
                {"heading": "学生生源", "paragraphs": [{"text": "旧内容。", "cites": ["A1"]}]},
                {
                    "heading": "育人成效：科研训练赋能学生成长",
                    "paragraphs": [{"text": "原第三节。", "cites": ["A1"]}],
                },
            ],
            "imageSuggestions": [],
        }

    def test_rewrites_only_target_section(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
        model_out = {
            "sections": [
                {
                    "heading": "模型乱改的标题",
                    "paragraphs": [{"text": "本科录取生源质量持续提升。", "cites": ["A2"]}],
                }
            ]
        }
        fake = _FakeAgentClient([
            {"choices": [{"message": {"role": "assistant", "content": json.dumps(model_out, ensure_ascii=False)}}]}
        ])

        def fake_search(query: str, limit: int) -> list[dict]:
            assert "学生生源" in query
            return [
                {"file": "生源_WX", "line": 9, "text": "本科录取生源质量持续提升", "excerpt": "", "score": 1.0}
            ]

        monkeypatch.setattr(compose, "_dedup_search", fake_search)
        rules, _ = checker.load_rules()
        article = self._article()
        result = asyncio.run(
            compose.revise_section(
                "科研进展", article, 1, "围绕学生生源重写", BLOCKS, [], rules,
                settings=settings, client=fake,
            )
        )

        secs = result["article"]["sections"]
        # 三个小节标题逐字保留（模型想改标题也不采纳）；其他两节与标题、导语原样不动
        assert [s["heading"] for s in secs] == ["战略领航", "学生生源", "育人成效：科研训练赋能学生成长"]
        assert secs[0] == article["sections"][0]
        assert secs[2] == article["sections"][2]
        assert result["article"]["title"] == "原文标题"
        assert result["article"]["lead"] == "原导语"
        # 目标节被替换为模型新写的内容
        assert secs[1]["paragraphs"][0]["text"] == "本科录取生源质量持续提升。"
        assert secs[1]["paragraphs"][0]["cites"] == ["A2"]
        # 新检索素材接在旧编号后继续编号（旧 A1 不动，新素材是 A2）
        assert [b["ref"] for b in result["sources"]] == ["A1", "A2"]
        assert result["sources"][1]["file"] == "生源_WX.txt"
        assert result["citations"]["grounded"] is True
        assert result["meta"]["revisedSection"] == 1
        assert result["meta"]["revised"] is True

        sent = fake.calls[0]["json"]["messages"]
        assert "只重写文章中的一节" in sent[0]["content"]
        assert "第 2 节：学生生源" in sent[1]["content"]
        assert "围绕学生生源重写" in sent[1]["content"]
        assert "育人成效：科研训练赋能学生成长" in sent[1]["content"]  # 其他小节仅作衔接提示
        assert "[A2]" in sent[1]["content"]

    def test_empty_model_output_keeps_target_section(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
        fake = _FakeAgentClient([
            {"choices": [{"message": {"role": "assistant", "content": "抱歉，我无法完成"}}]}
        ])
        monkeypatch.setattr(compose, "_dedup_search", lambda q, limit: [])
        rules, _ = checker.load_rules()
        article = self._article()
        result = asyncio.run(
            compose.revise_section(
                "科研进展", article, 1, "重写本节", BLOCKS, [], rules,
                settings=settings, client=fake,
            )
        )
        assert result["article"]["sections"] == article["sections"]

    def test_out_of_range_section_raises(self) -> None:
        settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
        rules, _ = checker.load_rules()
        with pytest.raises(ValueError):
            asyncio.run(
                compose.revise_section(
                    "科研进展", self._article(), 9, "重写", BLOCKS, [], rules, settings=settings
                )
            )

    def test_merge_search_blocks_skips_existing_and_continues_numbering(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            compose,
            "_dedup_search",
            lambda q, limit: [
                {"file": "x_WX", "line": 3, "text": "已有素材", "excerpt": "", "score": 1.0},
                {"file": "新_WX", "line": 7, "text": "新素材", "excerpt": "", "score": 0.9},
            ],
        )
        merged = compose._merge_search_blocks(BLOCKS, "学生生源", limit=10)
        assert [b["ref"] for b in merged] == ["A1", "A2"]
        assert merged[1]["text"] == "新素材" and merged[1]["file"] == "新_WX.txt"

    def test_endpoint_routes_section_index(self, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[int] = []

        async def fake_revise_section(topic, article, section_index, *a, **k):
            seen.append(section_index)
            raise ValueError("小节序号超出范围")

        monkeypatch.setattr("api.routes.content.revise_section", fake_revise_section)
        r = client.post(
            "/api/compose/revise",
            json={
                "topic": "科研",
                "instruction": "重写这一节",
                "article": _article_payload(),
                "sources": BLOCKS,
                "sectionIndex": 0,
            },
        )
        assert seen == [0]
        assert r.status_code == 422


class TestReviseSection:
    """成稿后只重写某一节：其余小节、标题、导语原样保留，目标节按新标题补检索素材。"""

    def _article(self) -> dict:
        return {
            "title": "原文标题",
            "lead": "原导语",
            "sections": [
                {"heading": "战略领航", "paragraphs": [{"text": "原第一节。", "cites": ["A1"]}]},
                {"heading": "学生生源", "paragraphs": [{"text": "旧内容。", "cites": ["A1"]}]},
                {
                    "heading": "育人成效：科研训练赋能学生成长",
                    "paragraphs": [{"text": "原第三节。", "cites": ["A1"]}],
                },
            ],
            "imageSuggestions": [],
        }

    def test_rewrites_only_target_section(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
        model_out = {
            "sections": [
                {
                    "heading": "模型乱改的标题",
                    "paragraphs": [{"text": "本科录取生源质量持续提升。", "cites": ["A2"]}],
                }
            ]
        }
        fake = _FakeAgentClient([
            {"choices": [{"message": {"role": "assistant", "content": json.dumps(model_out, ensure_ascii=False)}}]}
        ])

        def fake_search(query: str, limit: int) -> list[dict]:
            assert "学生生源" in query
            return [
                {"file": "生源_WX", "line": 9, "text": "本科录取生源质量持续提升", "excerpt": "", "score": 1.0}
            ]

        monkeypatch.setattr(compose, "_dedup_search", fake_search)
        rules, _ = checker.load_rules()
        article = self._article()
        result = asyncio.run(
            compose.revise_section(
                "科研进展", article, 1, "围绕学生生源重写", BLOCKS, [], rules,
                settings=settings, client=fake,
            )
        )

        secs = result["article"]["sections"]
        # 三个小节标题逐字保留（模型想改标题也不采纳）；其他两节与标题、导语原样不动
        assert [s["heading"] for s in secs] == ["战略领航", "学生生源", "育人成效：科研训练赋能学生成长"]
        assert secs[0] == article["sections"][0]
        assert secs[2] == article["sections"][2]
        assert result["article"]["title"] == "原文标题"
        assert result["article"]["lead"] == "原导语"
        # 目标节被替换为模型新写的内容
        assert secs[1]["paragraphs"][0]["text"] == "本科录取生源质量持续提升。"
        assert secs[1]["paragraphs"][0]["cites"] == ["A2"]
        # 新检索素材接在旧编号后继续编号（旧 A1 不动，新素材是 A2）
        assert [b["ref"] for b in result["sources"]] == ["A1", "A2"]
        assert result["sources"][1]["file"] == "生源_WX.txt"
        assert result["citations"]["grounded"] is True
        assert result["meta"]["revisedSection"] == 1
        assert result["meta"]["revised"] is True

        sent = fake.calls[0]["json"]["messages"]
        assert "只重写文章中的一节" in sent[0]["content"]
        assert "第 2 节：学生生源" in sent[1]["content"]
        assert "围绕学生生源重写" in sent[1]["content"]
        assert "育人成效：科研训练赋能学生成长" in sent[1]["content"]  # 其他小节仅作衔接提示
        assert "[A2]" in sent[1]["content"]

    def test_empty_model_output_keeps_target_section(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
        fake = _FakeAgentClient([
            {"choices": [{"message": {"role": "assistant", "content": "抱歉，我无法完成"}}]}
        ])
        monkeypatch.setattr(compose, "_dedup_search", lambda q, limit: [])
        rules, _ = checker.load_rules()
        article = self._article()
        result = asyncio.run(
            compose.revise_section(
                "科研进展", article, 1, "重写本节", BLOCKS, [], rules,
                settings=settings, client=fake,
            )
        )
        assert result["article"]["sections"] == article["sections"]

    def test_out_of_range_section_raises(self) -> None:
        settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
        rules, _ = checker.load_rules()
        with pytest.raises(ValueError):
            asyncio.run(
                compose.revise_section(
                    "科研进展", self._article(), 9, "重写", BLOCKS, [], rules, settings=settings
                )
            )

    def test_merge_search_blocks_skips_existing_and_continues_numbering(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            compose,
            "_dedup_search",
            lambda q, limit: [
                {"file": "x_WX", "line": 3, "text": "已有素材", "excerpt": "", "score": 1.0},
                {"file": "新_WX", "line": 7, "text": "新素材", "excerpt": "", "score": 0.9},
            ],
        )
        merged = compose._merge_search_blocks(BLOCKS, "学生生源", limit=10)
        assert [b["ref"] for b in merged] == ["A1", "A2"]
        assert merged[1]["text"] == "新素材" and merged[1]["file"] == "新_WX.txt"

    def test_endpoint_routes_section_index(self, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[int] = []

        async def fake_revise_section(topic, article, section_index, *a, **k):
            seen.append(section_index)
            raise ValueError("小节序号超出范围")

        monkeypatch.setattr("api.routes.content.revise_section", fake_revise_section)
        r = client.post(
            "/api/compose/revise",
            json={
                "topic": "科研",
                "instruction": "重写这一节",
                "article": _article_payload(),
                "sources": BLOCKS,
                "sectionIndex": 0,
            },
        )
        assert seen == [0]
        assert r.status_code == 422
