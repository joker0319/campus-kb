"""三个 skill 后端（api/skills.py）的测试：对标参考检索、提示词注入、草稿文件落盘与接口校验。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from api import compose, deepseek, skills


def _fake_gather(topic: str, rules: list[dict]) -> tuple[list[dict], list[dict], dict]:
    return (
        [{"ref": "A1", "kind": "wechat", "text": "学校近期举行校园活动。", "file": "x.txt", "line": 1}],
        [],
        {"terms": [], "scanned": 1},
    )


@pytest.fixture()
def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "bench"
    (root / "text" / "cuhk-sz").mkdir(parents=True)
    items = [
        {
            "url": "https://mp.weixin.qq.com/s/1", "title": "圣诞奇妙夜：校园亮灯仪式温暖上演",
            "site": "香港中文大学（深圳）", "school": "香港中文大学（深圳）", "slug": "cuhk-sz",
            "published": "2026-12-20", "file": "text/cuhk-sz/a.txt", "chars": 100, "nodes": ["圣诞"],
        },
        {
            "url": "https://mp.weixin.qq.com/s/2", "title": "2026 年开学典礼举行，新生开启新程",
            "site": "香港中文大学（深圳）", "school": "香港中文大学（深圳）", "slug": "cuhk-sz",
            "published": "2026-09-02", "file": "text/cuhk-sz/b.txt", "chars": 100, "nodes": ["开学"],
        },
    ]
    (root / "text" / "cuhk-sz" / "a.txt").write_text(
        "圣诞奇妙夜：校园亮灯仪式温暖上演\n\n12月20日晚，校园亮灯仪式举行。", encoding="utf-8"
    )
    (root / "text" / "cuhk-sz" / "b.txt").write_text(
        "2026 年开学典礼举行，新生开启新程\n\n9月2日，开学典礼举行。", encoding="utf-8"
    )
    (root / "sources.json").write_text(
        json.dumps({"articles": items}, ensure_ascii=False), encoding="utf-8"
    )
    monkeypatch.setattr(skills, "bench_dir", lambda: root)
    monkeypatch.setattr(skills, "draft_dir", lambda: tmp_path / "drafts")
    monkeypatch.setattr(compose, "gather_material", _fake_gather)
    return root


NODE_CARD = """# 跨校节点选题卡（测试样例）

## 1. 开学（2 篇）

**三校已写角度**
- **典礼本体**：举行入学典礼。
- **服务攻略**：报到地图。

**可延伸选题**
- 报到前清单。

## 2. 活动（1 篇）

**已写角度**
- **签约揭牌**：签约仪式。

## 3. 圣诞/元旦（1 篇）

- 节日致辞。

---
"""

TITLE_CARD = """# 跨校标题范式卡（测试样例）

## 一、三校标题风格基线

三句话概括：
- **甲校**＝仪式感。
- **乙校**＝口语化。

## 二、十种标题范式

### 1. 栏目前缀 + 主体（2 篇）

示例。

### 7. 讲话/致辞固定式（1 篇）

`某校长在开学典礼上的讲话`

**适用**：讲话稿单发。

### 8. 人物 + 荣誉（1 篇）

示例。

## 三、节点 → 标题槽位（可直接套）

| 节点 | 首选范式 | 槽位示例 |
|---|---|---|
| 开学 | 2 / 3 / 9 | 【四字对仗】我校举行（年份）入学典礼 |
| 活动 | 1 / 5 / 6 | 活动预告｜（事件） |

## 四、避坑&自检

- **对标校名绝不能出现在标题或正文**。
- 数字必须有出处。
"""


@pytest.fixture()
def cards(bench: Path) -> Path:
    folder = bench / "cards" / "cross-school"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "node-topics.md").write_text(NODE_CARD, encoding="utf-8")
    (folder / "title-patterns.md").write_text(TITLE_CARD, encoding="utf-8")
    return bench


class TestCards:
    def test_节点选题卡按节点抽取(self, cards: Path) -> None:
        block = skills.node_topic_block("开学")
        assert block.startswith("【节点选题卡｜开学】")
        assert "典礼本体" in block and "报到前清单" in block
        assert "签约揭牌" not in block
        # 标题写「圣诞/元旦」时按包含匹配
        assert "节日致辞" in skills.node_topic_block("圣诞")
        assert skills.node_topic_block("校庆") == ""

    def test_标题范式卡含基线_范例_槽位_自检(self, cards: Path) -> None:
        block = skills.title_pattern_block("开学")
        assert "【标题范式卡" in block
        assert "甲校" in block and "仪式感" in block
        assert "可选标题范式" in block and "栏目前缀" in block
        assert "节点标题槽位（开学）" in block and "入学典礼" in block
        assert "对标校名绝不能出现" in block and "数字必须有出处" in block
        # 非讲话场景不带讲话稿小节正文
        assert "某校长在开学典礼上的讲话" not in block

    def test_讲话场景抽出固定式(self, cards: Path) -> None:
        block = skills.title_pattern_block(speech=True)
        assert "讲话/致辞固定式" in block
        assert "某校长在开学典礼上的讲话" in block
        # 不会把后面的「人物 + 荣誉」小节正文带进来
        assert "### 8." not in block and "示例。\n\n示例。" not in block

    def test_缺卡片时返回空(self, bench: Path) -> None:
        assert skills.node_topic_block("开学") == ""
        assert skills.title_pattern_block("开学") == ""
        assert skills.title_pattern_block(speech=True) == ""


class TestCardsWiring:
    def test_内容策划注入节点卡与标题卡(self, cards: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, str] = {}

        async def fake_call(system_prompt: str, user_prompt: str, settings=None, client=None) -> str:
            captured["system"] = system_prompt
            captured["user"] = user_prompt
            return "# 内容策划｜开学｜公众号\n"

        monkeypatch.setattr(skills, "_call_text", fake_call)
        asyncio.run(skills.plan_content("开学", count=2))
        user = captured["user"]
        assert "【节点选题卡｜开学】" in user
        assert "典礼本体" in user
        assert "【标题范式卡" in user
        assert "节点标题槽位（开学）" in user
        # 原按节点取的文章参考仍在
        assert "《2026 年开学典礼举行，新生开启新程》" in user
        assert "卡片里的数字是样本统计" in captured["system"]

    def test_新闻稿注入标题卡(self, cards: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict[str, str] = {}

        async def fake_compose(topic: str, rules: list[dict], **kwargs: Any) -> dict:
            seen["extra"] = kwargs.get("extra_instructions", "")
            return {"article": {"title": "T"}, "markdown": "# T\n"}

        monkeypatch.setattr(compose, "compose_article", fake_compose)
        asyncio.run(skills.write_news("我校", "举行合作签约仪式", rules=[]))
        assert "【标题范式卡" in seen["extra"]
        assert "节点标题槽位（活动）" in seen["extra"]
        assert "不得照抄原句" in seen["extra"]

    def test_致辞注入讲话标题参考(self, cards: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, str] = {}

        async def fake_call(system_prompt: str, user_prompt: str, settings=None, client=None) -> str:
            captured["user"] = user_prompt
            return "# 在开学典礼上的致辞\n"

        monkeypatch.setattr(skills, "_call_text", fake_call)
        asyncio.run(skills.write_speech("开学典礼", rules=[]))
        assert "讲话/致辞固定式" in captured["user"]
        assert "某校长在开学典礼上的讲话" in captured["user"]


class TestFactGuardrail:
    def test_三个skill提示词都注入事实红线(self, bench: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, str] = {}

        async def fake_call(system_prompt: str, user_prompt: str, settings=None, client=None) -> str:
            captured["system"] = system_prompt
            return "# 标题\n\n正文\n"

        monkeypatch.setattr(skills, "_call_text", fake_call)
        asyncio.run(skills.plan_content("圣诞", count=2))
        assert "【事实与引用红线" in captured["system"]
        assert "不得当作我校事实" in captured["system"]
        asyncio.run(skills.write_speech("开学典礼", rules=[]))
        assert "【事实与引用红线" in captured["system"]
        assert "宁可写泛化表述或删去" in captured["system"]

        seen: dict[str, str] = {}

        async def fake_compose(topic: str, rules: list[dict], **kwargs: Any) -> dict:
            seen["extra"] = kwargs.get("extra_instructions", "")
            return {"article": {"title": "T"}, "markdown": "# T\n"}

        monkeypatch.setattr(compose, "compose_article", fake_compose)
        asyncio.run(skills.write_news("我校", "举行签约仪式", rules=[]))
        assert "【事实与引用红线" in seen["extra"]
        assert "引用编号只能使用" in seen["extra"]

    def test_内部术语不进成品(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, str] = {}

        async def fake_call(system_prompt: str, user_prompt: str, settings=None, client=None) -> str:
            captured["system"] = system_prompt
            return (
                "# 内容策划｜圣诞｜公众号\n"
                "- 借鉴要点：借「标题范式卡」中的句式（范式10），对标写法参考第2条\n"
                "- 借鉴要点：参考卡里的互动征集写法\n"
            )

        monkeypatch.setattr(skills, "_call_text", fake_call)
        out = asyncio.run(skills.plan_content("圣诞", count=1))
        assert "不得出现内部资料名称" in captured["system"]
        assert "- 借鉴要点：" in captured["system"]
        md = out["markdown"]
        for banned in ("范式卡", "对标写法参考", "范式10", "参考卡", "第2条"):
            assert banned not in md
        assert "往期同节点推文" in md and "标题写法" in md


class TestBenchmarkRefs:
    def test_无对标库时返回空(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(skills, "bench_dir", lambda: tmp_path / "missing")
        assert skills.benchmark_refs(node="圣诞") == []

    def test_按节点过滤并带摘录(self, bench: Path) -> None:
        refs = skills.benchmark_refs(node="圣诞")
        assert len(refs) == 1
        assert refs[0]["title"].startswith("圣诞奇妙夜")
        assert "亮灯仪式" in refs[0]["excerpt"]
        # 摘录不包含标题行本身
        assert "圣诞奇妙夜" not in refs[0]["excerpt"]

    def test_节点没有文章时返回空_不退化成全库(self, bench: Path) -> None:
        assert skills.benchmark_refs(node="五一") == []

    def test_有关键词时相关度优先(self, bench: Path) -> None:
        refs = skills.benchmark_refs(query="开学典礼 新生")
        assert refs[0]["title"].startswith("2026 年开学典礼")

    def test_标题命中优先且不拿零命中凑数(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "bench"
        (root / "text" / "x").mkdir(parents=True)
        items = [
            # 标题命中，日期较早
            {"title": "2026年开学典礼举行", "school": "S", "published": "2026-09-01",
             "file": "text/x/a.txt", "nodes": ["开学"]},
            # 只有摘录命中（导语带「开学」），日期最新
            {"title": "双胞胎姐妹探索AI新世界", "school": "S", "published": "2026-10-01",
             "file": "text/x/b.txt", "nodes": ["开学"]},
            # 标题命中，日期居中
            {"title": "开学第一课开讲", "school": "S", "published": "2026-09-05",
             "file": "text/x/c.txt", "nodes": ["开学"]},
            # 标题与摘录都不含关键词，只是节点标签命中
            {"title": "校园体育设施全攻略", "school": "S", "published": "2026-11-01",
             "file": "text/x/d.txt", "nodes": ["开学"]},
        ]
        (root / "text" / "x" / "a.txt").write_text("2026年开学典礼举行\n\n9月1日举行开学典礼。", encoding="utf-8")
        (root / "text" / "x" / "b.txt").write_text("双胞胎姐妹探索AI新世界\n\n开学第一天，她们来到校园。", encoding="utf-8")
        (root / "text" / "x" / "c.txt").write_text("开学第一课开讲\n\n校长讲授开学第一课。", encoding="utf-8")
        (root / "text" / "x" / "d.txt").write_text("校园体育设施全攻略\n\n图书馆与运动场介绍。", encoding="utf-8")
        (root / "sources.json").write_text(json.dumps({"articles": items}, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(skills, "bench_dir", lambda: root)

        refs = skills.benchmark_refs(node="开学", query="开学", k=4)
        titles = [r["title"] for r in refs]
        # 有标题命中时只保留标题命中的两篇（分数相同按日期新在前）
        assert titles == ["开学第一课开讲", "2026年开学典礼举行"]
        # 只靠摘录命中或零命中的都不再被拿来凑数，宁可少于 k
        assert "双胞胎姐妹探索AI新世界" not in titles
        assert "校园体育设施全攻略" not in titles

    def test_无标题命中时退到摘录命中(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "bench"
        (root / "text" / "x").mkdir(parents=True)
        items = [
            {"title": "双胞胎姐妹探索AI新世界", "school": "S", "published": "2026-10-01",
             "file": "text/x/b.txt", "nodes": ["开学"]},
            {"title": "校园体育设施全攻略", "school": "S", "published": "2026-11-01",
             "file": "text/x/d.txt", "nodes": ["开学"]},
        ]
        (root / "text" / "x" / "b.txt").write_text("双胞胎姐妹探索AI新世界\n\n开学第一天，她们来到校园。", encoding="utf-8")
        (root / "text" / "x" / "d.txt").write_text("校园体育设施全攻略\n\n图书馆与运动场介绍。", encoding="utf-8")
        (root / "sources.json").write_text(json.dumps({"articles": items}, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(skills, "bench_dir", lambda: root)

        refs = skills.benchmark_refs(node="开学", query="开学", k=4)
        assert [r["title"] for r in refs] == ["双胞胎姐妹探索AI新世界"]


class TestDraft:
    def test_草稿落盘_同名不覆盖(self, bench: Path) -> None:
        p1 = skills.save_draft("plan", "标题", "# 内容\n")
        p2 = skills.save_draft("plan", "标题", "# 内容2\n")
        assert Path(p1).exists() and Path(p2).exists() and p1 != p2
        assert Path(p1).read_text(encoding="utf-8") == "# 内容\n"


class TestPlanContent:
    def test_输出策划并注入对标写法参考(self, bench: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, str] = {}

        async def fake_call(system_prompt: str, user_prompt: str, settings=None, client=None) -> str:
            captured["system"] = system_prompt
            captured["user"] = user_prompt
            return "# 内容策划｜圣诞｜公众号\n\n## 1. 校园亮灯\n- 建议标题：...\n"

        monkeypatch.setattr(skills, "_call_text", fake_call)

        import asyncio

        out = asyncio.run(skills.plan_content("圣诞", period="2026-12", count=3, focus="温暖"))
        assert out["kind"] == "plan"
        assert out["title"] == "内容策划｜圣诞｜公众号"
        assert Path(out["draftPath"]).read_text(encoding="utf-8").startswith("# 内容策划｜圣诞｜公众号")
        assert out["references"] == [
            {"school": "香港中文大学（深圳）", "title": "圣诞奇妙夜：校园亮灯仪式温暖上演",
             "published": "2026-12-20", "nodes": ["圣诞"]}
        ]
        # 用户提示包含需求、对标标题、禁止照抄说明
        assert "节点：圣诞" in captured["user"]
        assert "选题数量：3" in captured["user"]
        assert "《圣诞奇妙夜：校园亮灯仪式温暖上演》" in captured["user"]
        assert "不得照抄原句" in captured["user"]
        assert "学校近期举行校园活动" in captured["user"]

    def test_无对标数据时不注入对标段落(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio

        captured: dict[str, str] = {}

        async def fake_call(system_prompt: str, user_prompt: str, settings=None, client=None) -> str:
            captured["user"] = user_prompt
            return "# 内容策划｜校庆｜公众号\n"

        monkeypatch.setattr(skills, "bench_dir", lambda: tmp_path / "missing")
        monkeypatch.setattr(skills, "draft_dir", lambda: tmp_path / "drafts")
        monkeypatch.setattr(compose, "gather_material", _fake_gather)
        monkeypatch.setattr(skills, "_call_text", fake_call)
        asyncio.run(skills.plan_content("校庆", count=2))
        assert "对标写法参考" not in captured["user"]
        assert "学校近期举行校园活动" in captured["user"]

    def test_参数校验(self, bench: Path) -> None:
        import asyncio

        with pytest.raises(ValueError):
            asyncio.run(skills.plan_content("圣诞", count=0))
        with pytest.raises(ValueError):
            asyncio.run(skills.plan_content("圣诞", platform="weibo"))
        with pytest.raises(ValueError):
            asyncio.run(skills.plan_content("  "))


class TestWriteNews:
    def test_复用成稿流水线并落草稿(self, bench: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        called: dict[str, Any] = {}

        async def fake_compose(topic: str, rules: list[dict], **kwargs: Any) -> dict:
            called["topic"] = topic
            called["kwargs"] = kwargs
            return {
                "article": {"title": "港城莞举行合作签约仪式"},
                "markdown": "# 港城莞举行合作签约仪式\n\n正文\n",
                "sources": [],
            }

        monkeypatch.setattr(compose, "compose_article", fake_compose)
        out = asyncio.run(skills.write_news(
            "香港城市大学（东莞）", "举行合作签约仪式", when="2026-12-20",
            where="松山湖", result="签署合作协议", rules=[],
        ))
        assert out["kind"] == "news"
        assert out["title"] == "港城莞举行合作签约仪式"
        assert Path(out["draftPath"]).exists()
        assert called["kwargs"]["style"] == "news"
        assert called["kwargs"]["platform"] == "wechat"
        assert "谁" not in called["topic"]
        assert "人物/主体：香港城市大学（东莞）" in called["topic"]
        assert "签署合作协议" in called["topic"]

    def test_对标参考只借写法_不带校名限制(self, bench: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict[str, str] = {}

        async def fake_compose(topic: str, rules: list[dict], **kwargs: Any) -> dict:
            seen["extra"] = kwargs.get("extra_instructions", "")
            return {"article": {"title": "T"}, "markdown": "# T\n"}

        monkeypatch.setattr(compose, "compose_article", fake_compose)
        out = asyncio.run(skills.write_news("某主体", "校园亮灯仪式", rules=[]))
        assert "圣诞奇妙夜" in seen["extra"]
        assert "不得照抄原句" in seen["extra"]
        assert out["references"]

    def test_平台与必填校验(self, bench: Path) -> None:
        import asyncio

        with pytest.raises(ValueError, match="只支持公众号"):
            asyncio.run(skills.write_news("a", "b", platform="xhs"))
        with pytest.raises(ValueError, match="不能为空"):
            asyncio.run(skills.write_news("", "b"))


class TestWriteSpeech:
    def test_致辞注入活动要素与对标参考并落草稿(self, bench: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, str] = {}

        async def fake_call(system_prompt: str, user_prompt: str, settings=None, client=None) -> str:
            captured["system"] = system_prompt
            captured["user"] = user_prompt
            return "# 在2027年开学典礼上的致辞\n\n尊敬的各位来宾：\n\n大家好！\n"

        monkeypatch.setattr(skills, "_call_text", fake_call)
        import asyncio

        out = asyncio.run(skills.write_speech(
            "开学典礼", event="2027年开学典礼", speaker="校长", audience="2027级新生",
            highlights="科研进展", rules=[],
        ))
        assert out["kind"] == "speech"
        assert out["title"] == "在2027年开学典礼上的致辞"
        content = Path(out["draftPath"]).read_text(encoding="utf-8")
        assert content.startswith("# 在2027年开学典礼上的致辞")
        user = captured["user"]
        assert "场合：开学典礼" in user
        assert "讲话人：校长" in user
        assert "听众：2027级新生" in user
        assert "要提到的亮点：科研进展" in user
        assert "《2026 年开学典礼举行，新生开启新程》" in user
        # 致辞也返回素材与发前检查，供评审模型与前端复用
        assert out["sources"] and out["sources"][0]["ref"] == "A1"
        assert out["review"]["counts"] == {"total": 0, "error": 0, "warn": 0, "info": 0}
        assert "学校近期举行校园活动" in user
        # 未给讲话人姓名时，系统提示明确禁止补具体姓名
        assert "不得在致辞中写具体姓名" in captured["system"]
        # 对标节点跟着场合走
        assert out["references"] and out["references"][0]["nodes"] == ["开学"]

    def test_场合映射节点(self) -> None:
        assert skills.occasion_node("2026 年毕业典礼") == "毕业"
        assert skills.occasion_node("合作签约仪式") == "活动"
        assert skills.occasion_node("校庆日") == "校庆"
        assert skills.occasion_node("教师节表彰") == ""


class TestSkillApi:
    def test_策划接口返回草稿路径(self, bench: Path, monkeypatch, signed_in_client) -> None:
        async def fake_plan(node: str, **kwargs: Any) -> dict:
            return {"kind": "plan", "title": f"内容策划｜{node}", "draftPath": "/tmp/x.md",
                    "markdown": "# x", "references": []}

        monkeypatch.setattr(skills, "plan_content", fake_plan)
        res = signed_in_client.post("/api/skills/plan", json={"node": "圣诞", "count": 3})
        assert res.status_code == 200
        assert res.json()["draftPath"] == "/tmp/x.md"

    def test_策划参数越界返回422(self, bench: Path, signed_in_client) -> None:
        res = signed_in_client.post("/api/skills/plan", json={"node": "圣诞", "count": 99})
        assert res.status_code == 422

    def test_致辞未配置密钥返回503(self, monkeypatch, signed_in_client) -> None:
        async def boom(*args: Any, **kwargs: Any) -> dict:
            raise deepseek.DeepSeekNotConfigured("未配置")

        monkeypatch.setattr(skills, "write_speech", boom)
        res = signed_in_client.post("/api/skills/speech", json={"occasion": "开学典礼"})
        assert res.status_code == 503
