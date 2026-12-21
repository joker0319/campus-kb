"""规划 + 按大纲成稿（预览版）：大纲提示、plan 阶段、按大纲写、失败降级。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from api import compose, deepseek, pipeline
from api.deepseek import Settings

OUTLINE = {
    "title": "科研新突破",
    "lead": "学校在科研平台建设上取得新进展。",
    "sections": [
        {"heading": "平台建设", "points": ["新增两个省级平台", "与三家企业签约"], "src": ["A1"]},
        {"heading": "人才培养", "points": ["博士生入选计划"], "src": ["A2"]},
    ],
}

ARTICLE_JSON = json.dumps(
    {
        "title": "科研新突破",
        "lead": "导语",
        "sections": [
            {"heading": "平台建设", "paragraphs": [{"text": "新增两个省级平台。", "cites": ["A1"]}]},
            {"heading": "人才培养", "paragraphs": [{"text": "博士生入选计划。", "cites": ["A2"]}]},
        ],
    },
    ensure_ascii=False,
)


def _ctx() -> dict[str, Any]:
    return {
        "cfg": Settings(deepseek_api_key="sk-test", deepseek_model="test-model"),
        "spec": {"id": "news", "name": "新闻动态", "platform": "wechat"},
        "platform": {"id": "wechat", "name": "公众号"},
        "blocks": [
            {"ref": "A1", "text": "新增两个省级平台", "file": "a.txt", "line": 1},
            {"ref": "A2", "text": "博士生入选计划", "file": "b.txt", "line": 1},
        ],
        "rule_items": [],
        "meta": {"terms": ["科研"], "scanned": 2},
        "mode": "grounded",
        "user_prompt": "请围绕选题写公众号文章草稿。\n选题：科研突破\n\n素材",
        "system_prompt": "sys",
        "word_limit": None,
    }


def test_outline_prompt_block_contains_structure() -> None:
    # 默认只给骨架（标题 + 各节小标题），不拼旧要点
    skeleton = compose.outline_prompt_block(OUTLINE)
    assert "【已定大纲】" in skeleton
    assert "科研新突破" in skeleton
    assert "1. 平台建设" in skeleton and "2. 人才培养" in skeleton
    assert "新增两个省级平台" not in skeleton

    # 确认态按节标注优先素材，并明确「每节只写本节主题、改一节不改其他节」
    with_refs = compose.outline_prompt_block(OUTLINE, section_refs=[["A3", "A4"], ["A5"]])
    assert "1. 平台建设（本节优先用素材：A3、A4）" in with_refs
    assert "2. 人才培养（本节优先用素材：A5）" in with_refs
    assert "每节正文只写该节小标题的主题" in with_refs
    assert "其余小节保持各自原主题" in with_refs

    # include_points=True 时才带要点（非确认场景 / 兼容调用）
    block = compose.outline_prompt_block(OUTLINE, include_points=True)
    assert "新增两个省级平台" in block and "（素材：A1）" in block


def test_plan_prompts_platform_specific() -> None:
    system, user = compose.plan_prompts(_ctx(), "科研突破")
    assert "大纲" in system and "只输出 JSON" in system
    assert "公众号文章" in user and "科研" in user

    xhs_ctx = _ctx()
    xhs_ctx["platform"] = {"id": "xhs", "name": "小红书"}
    system2, user2 = compose.plan_prompts(xhs_ctx, "校园开放日")
    assert "小红书" in user2
    assert "不分节" in system2


def test_plan_outline_parses_model_json(monkeypatch: pytest.MonkeyPatch) -> None:
    class Resp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"choices": [{"message": {"content": json.dumps(OUTLINE, ensure_ascii=False)}}]}

    class FakeHttp:
        async def post(self, *a: Any, **k: Any) -> Resp:
            return Resp()

        async def aclose(self) -> None:
            return None

    out = asyncio.run(compose.plan_outline(_ctx(), client=FakeHttp()))  # type: ignore[arg-type]
    assert out["title"] == "科研新突破"
    assert [s["heading"] for s in out["sections"]] == ["平台建设", "人才培养"]
    assert out["sections"][0]["src"] == ["A1"]


def test_plan_outline_bad_json_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    class Resp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"choices": [{"message": {"content": "not json"}}]}

    class FakeHttp:
        async def post(self, *a: Any, **k: Any) -> Resp:
            return Resp()

        async def aclose(self) -> None:
            return None

    with pytest.raises(deepseek.DeepSeekUnavailable):
        asyncio.run(compose.plan_outline(_ctx(), client=FakeHttp()))  # type: ignore[arg-type]


def _patch_pipeline(monkeypatch: pytest.MonkeyPatch, plan_fails: bool = False) -> list[str]:
    """替掉流水线依赖；返回成稿时收到的 user_prompt 列表（检查是否带大纲）。"""
    seen_prompts: list[str] = []
    monkeypatch.setattr(compose, "_prepare", lambda *a, **k: _ctx())

    async def fake_plan(ctx: dict, client: Any = None, topic: str = "") -> dict:
        if plan_fails:
            raise deepseek.DeepSeekUnavailable("大纲超时")
        return OUTLINE

    monkeypatch.setattr(compose, "plan_outline", fake_plan)

    async def fake_raw(cfg, system_prompt, user_prompt, client):  # noqa: ANN001
        seen_prompts.append(user_prompt)
        yield ARTICLE_JSON

    monkeypatch.setattr(compose, "_stream_model_raw", fake_raw)

    def fake_assemble(topic, article, ctx, rules, style) -> dict:
        return {
            "topic": topic,
            "article": article,
            "markdown": "# x",
            "html": "",
            "sources": [],
            "rules": [],
            "meta": {},
            "citations": {"grounded": True, "paragraphCount": 2},
            "review": {"counts": {"total": 0, "error": 0, "warn": 0, "info": 0}, "findings": []},
            "style": {"id": "news", "name": "新闻动态", "auto": True},
            "model": "test-model",
        }

    monkeypatch.setattr(compose, "_assemble", fake_assemble)
    return seen_prompts


def test_pipeline_use_outline_runs_plan_and_writes_by_outline(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = _patch_pipeline(monkeypatch)

    async def run() -> list[dict]:
        return [e async for e in pipeline.run_pipeline_stream("科研突破", [], use_outline=True)]

    events = asyncio.run(run())
    steps = [e for e in events if e["type"] == "step"]
    assert "plan" in [s["id"] for s in steps]
    plan_step = next(s for s in steps if s["id"] == "plan")
    assert "已规划 2 节" in plan_step["detail"]
    # 成稿的 user_prompt 里带了大纲
    assert prompts and "【已定大纲】" in prompts[0]
    assert "平台建设" in prompts[0]
    done = next(e for e in events if e["type"] == "done")
    board = done["result"]["pipeline"]["board"]
    statuses = {t["id"]: t["status"] for t in board["tasks"]}
    assert statuses["plan"] == "done"
    # dashboard 的 state.artifacts 里没有产物名（trace 不含产物）；黑板事件里有 plan 认领/完成
    types = [(e["type"], e["taskId"]) for e in board["events"]]
    assert ("task_claimed", "plan") in types and ("task_done", "plan") in types


def test_pipeline_plan_failure_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = _patch_pipeline(monkeypatch, plan_fails=True)

    async def run() -> list[dict]:
        return [e async for e in pipeline.run_pipeline_stream("科研突破", [], use_outline=True)]

    events = asyncio.run(run())
    plan_step = next(e for e in events if e.get("type") == "step" and e.get("id") == "plan")
    assert "跳过" in plan_step["detail"]
    # 大纲没生成 → 成稿 prompt 不带大纲，仍能正常出稿
    assert prompts and "【已定大纲】" not in prompts[0]
    done = next(e for e in events if e["type"] == "done")
    board = done["result"]["pipeline"]["board"]
    assert {t["id"]: t["status"] for t in board["tasks"]}["plan"] == "skipped"


def test_pipeline_without_outline_has_no_plan_step(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_pipeline(monkeypatch)

    async def run() -> list[dict]:
        return [e async for e in pipeline.run_pipeline_stream("科研突破", [], use_outline=False)]

    events = asyncio.run(run())
    assert not any(e.get("id") == "plan" for e in events if e.get("type") == "step")


# ---- 长文阈值：公众号字数要求 > 1000 字才自动启用大纲 ----

def _ctx_with(word_limit: int | None, platform_id: str = "wechat") -> dict[str, Any]:
    ctx = _ctx()
    ctx["word_limit"] = word_limit
    ctx["platform"] = {"id": platform_id, "name": "公众号" if platform_id == "wechat" else "小红书"}
    return ctx


@pytest.mark.parametrize(
    ("word_limit", "platform_id", "expected"),
    [
        (1500, "wechat", True),
        (1001, "wechat", True),
        (1000, "wechat", False),
        (800, "wechat", False),
        (None, "wechat", False),
        (1500, "xhs", False),
        (None, "xhs", False),
    ],
)
def test_should_plan_threshold(word_limit: int | None, platform_id: str, expected: bool) -> None:
    assert pipeline.should_plan(_ctx_with(word_limit, platform_id), outline_above=1000) is expected


def test_should_plan_explicit_switch_always_wins() -> None:
    assert pipeline.should_plan(_ctx_with(None), use_outline=True, outline_above=1000) is True
    assert pipeline.should_plan(_ctx_with(500), use_outline=True, outline_above=None) is True
    assert pipeline.should_plan(_ctx_with(1500), use_outline=False, outline_above=None) is False


def test_pipeline_long_wechat_auto_plans(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = _patch_pipeline(monkeypatch)
    monkeypatch.setattr(compose, "_prepare", lambda *a, **k: _ctx_with(1500))

    async def run() -> list[dict]:
        return [e async for e in pipeline.run_pipeline_stream("长文选题", [], outline_above=1000)]

    events = asyncio.run(run())
    plan_step = next(e for e in events if e.get("type") == "step" and e.get("id") == "plan")
    assert "已规划 2 节" in plan_step["detail"]
    assert prompts and "【已定大纲】" in prompts[0]
    done = next(e for e in events if e["type"] == "done")
    board = done["result"]["pipeline"]["board"]
    assert {t["id"]: t["status"] for t in board["tasks"]}["plan"] == "done"


def test_pipeline_threshold_skip_records_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = _patch_pipeline(monkeypatch)
    monkeypatch.setattr(compose, "_prepare", lambda *a, **k: _ctx_with(800))

    async def run() -> list[dict]:
        return [e async for e in pipeline.run_pipeline_stream("短文选题", [], outline_above=1000)]

    events = asyncio.run(run())
    assert not any(e.get("id") == "plan" for e in events if e.get("type") == "step")
    assert prompts and "【已定大纲】" not in prompts[0]
    done = next(e for e in events if e["type"] == "done")
    board = done["result"]["pipeline"]["board"]
    task = next(t for t in board["tasks"] if t["id"] == "plan")
    assert task["status"] == "skipped"
    assert "未启用大纲规划" in (task.get("detail") or "")
    assert "800" in (task.get("detail") or "")


def test_pipeline_xhs_never_auto_plans(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_pipeline(monkeypatch)
    monkeypatch.setattr(compose, "_prepare", lambda *a, **k: _ctx_with(1500, "xhs"))

    async def run() -> list[dict]:
        return [e async for e in pipeline.run_pipeline_stream("小红书选题", [], platform="xhs", outline_above=1000)]

    events = asyncio.run(run())
    assert not any(e.get("id") == "plan" for e in events if e.get("type") == "step")



def test_prepare_explicit_word_limit_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(compose, "gather_material", lambda *a, **k: ([], [], {"terms": []}))
    settings = Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
    ctx = compose._prepare("写一篇推文，用 100 字写", [], "auto", settings, "wechat", word_limit=1500)
    assert ctx["word_limit"] == 1500
    assert "1500 字左右" in ctx["system_prompt"]

    ctx2 = compose._prepare("写一篇推文，用 100 字写", [], "auto", settings, "wechat")
    assert ctx2["word_limit"] == 100


def test_pipeline_explicit_word_limit_triggers_outline(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = _patch_pipeline(monkeypatch)
    from api import pipeline as pl

    orig_prepare = compose._prepare

    def fake_prepare(topic, rules, style, settings=None, platform="wechat", word_limit=None, search_query=None, outline=None):
        return _ctx_with(word_limit or 1500)

    monkeypatch.setattr(compose, "_prepare", fake_prepare)

    async def run() -> list[dict]:
        return [e async for e in pl.run_pipeline_stream("长文选题", [], outline_above=1000, word_limit=1500)]

    events = asyncio.run(run())
    plan_step = next(e for e in events if e.get("type") == "step" and e.get("id") == "plan")
    assert "已规划 2 节" in plan_step["detail"]
    assert prompts and "【已定大纲】" in prompts[0]
    assert orig_prepare is not None


# ---- 显式字数：wordLimit 优先于选题文案解析 ----


# ---- 两段式：大纲确认（normalize / revise_outline / confirmed_outline） ----


def test_normalize_outline_strips_and_validates() -> None:
    out = compose.normalize_outline(
        {
            "title": " 标题 ",
            "lead": "导语",
            "sections": [
                {"heading": " 第一节 ", "points": ["要点1", " ", "要点2"], "src": ["A1"], "extra": 1},
                {"heading": "", "points": []},  # 空小节剔除
            ],
            "unexpected": True,
        }
    )
    assert out["title"] == "标题"
    assert len(out["sections"]) == 1
    assert out["sections"][0] == {"heading": "第一节", "points": ["要点1", "要点2"], "src": ["A1"]}
    assert "unexpected" not in out

    with pytest.raises(ValueError):
        compose.normalize_outline({"sections": []})
    with pytest.raises(ValueError):
        compose.normalize_outline("bad")  # type: ignore[arg-type]


def test_revise_outline_parses_model_json(monkeypatch: pytest.MonkeyPatch) -> None:
    class Resp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"choices": [{"message": {"content": json.dumps(OUTLINE, ensure_ascii=False)}}]}

    class FakeHttp:
        async def post(self, *a: Any, **k: Any) -> Resp:
            return Resp()

        async def aclose(self) -> None:
            return None

    out = asyncio.run(compose.revise_outline(_ctx(), OUTLINE, "第二节换个说法", client=FakeHttp()))  # type: ignore[arg-type]
    assert out["title"] == "科研新突破"
    with pytest.raises(ValueError):
        asyncio.run(compose.revise_outline(_ctx(), OUTLINE, "  "))  # 空指令


def test_pipeline_uses_confirmed_outline_without_calling_planner(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = _patch_pipeline(monkeypatch)

    async def should_not_call(*a: Any, **k: Any) -> dict:
        raise AssertionError("confirmedOutlined 时不应再调模型生成大纲")

    monkeypatch.setattr(compose, "plan_outline", should_not_call)

    async def run() -> list[dict]:
        return [
            e async for e in pipeline.run_pipeline_stream(
                "科研突破", [], use_outline=False, confirmed_outline=OUTLINE
            )
        ]

    events = asyncio.run(run())
    plan_step = next(e for e in events if e.get("type") == "step" and e.get("id") == "plan")
    assert "已确认大纲 2 节" in plan_step["detail"]
    assert plan_step["outline"]["title"] == "科研新突破"
    assert prompts and "【已定大纲】" in prompts[0] and "平台建设" in prompts[0]
    done = next(e for e in events if e["type"] == "done")
    assert {t["id"]: t["status"] for t in done["result"]["pipeline"]["board"]["tasks"]}["plan"] == "done"


# ---- 两段式：大纲确认（normalize / revise_outline / confirmed_outline） ----


# ---- 确认大纲后重新检索 + 骨架 prompt ----


def test_outline_search_terms_from_title_and_headings() -> None:
    terms = compose.outline_search_terms({"title": "学生生源质量提升", "sections": [{"heading": "录取分数再创新高"}, {"heading": "奥赛学子加盟"}]})
    joined = " ".join(terms)
    assert terms and ("生源" in joined or "录取" in joined or "奥赛" in joined)
    assert compose.outline_search_terms({}) == []


def test_pipeline_confirmed_outline_reretrieves_by_outline_keywords(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []

    def fake_prepare(topic, rules, style, settings=None, platform="wechat", word_limit=None, search_query=None, outline=None):
        seen.append({"search_query": search_query, "outline": outline})
        return _ctx()

    _patch_pipeline(monkeypatch)
    monkeypatch.setattr(compose, "_prepare", fake_prepare)

    outline = {
        "title": "科研布局再升级",
        "sections": [
            {"heading": "战略领航"},
            {"heading": "学生生源"},
            {"heading": "育人成效：科研训练赋能学生成长"},
        ],
    }

    async def run() -> list[dict]:
        return [e async for e in pipeline.run_pipeline_stream("写一篇介绍学校最新科研进展的推文", [], confirmed_outline=outline)]

    events = asyncio.run(run())
    retrieve_steps = [e for e in events if e.get("type") == "step" and e.get("id") == "retrieve"]
    # 首次按选题检索；确认大纲后带着 outline 逐节重检索（不改大纲结构）
    assert len(seen) == 2
    assert seen[0]["outline"] is None and seen[0]["search_query"] is None
    assert seen[1]["outline"] == outline
    assert len(retrieve_steps) == 2
    assert "按大纲逐节检索" in retrieve_steps[-1]["detail"]


def test_pipeline_confirmed_outline_prompt_is_skeleton_only(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = _patch_pipeline(monkeypatch)

    async def run() -> list[dict]:
        return [e async for e in pipeline.run_pipeline_stream("写一篇招生推文", [], confirmed_outline=OUTLINE)]

    asyncio.run(run())
    assert prompts and "【已定大纲】" in prompts[0]
    assert "平台建设" in prompts[0]
    # 确认过的大纲只用骨架：旧 points 文案不拼进 prompt
    assert "新增两个省级平台" not in prompts[0]


# ---- 确认大纲后重新检索 + 骨架 prompt ----


# ---- 输入方向词（如「学生生源」）：整份重写 + 按新方向重检索素材 ----


def test_is_direction_instruction() -> None:
    assert compose.is_direction_instruction("学生生源")
    assert compose.is_direction_instruction("学生生源质量")
    assert compose.is_direction_instruction("多讲讲科研")
    assert not compose.is_direction_instruction("第二节换个说法")
    assert not compose.is_direction_instruction("标题再短一点")
    assert not compose.is_direction_instruction("  ")


def test_revise_outline_direction_rebuilds_material_and_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_gather(topic: str, rules: list[dict]) -> tuple[list[dict], list[dict], dict]:
        calls.append(topic)
        return (
            [{"ref": "A1", "text": "本科录取生源质量持续跃升", "file": "src.txt", "line": 1}],
            [],
            {"terms": ["生源"]},
        )

    monkeypatch.setattr(compose, "gather_material", fake_gather)
    captured: dict[str, Any] = {}
    new_outline = {
        "title": "学生生源质量再创新高",
        "lead": "生源质量",
        "sections": [{"heading": "本科录取生源质量跃升", "points": ["录取分数提高"], "src": ["A1"]}],
    }

    class Resp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"choices": [{"message": {"content": json.dumps(new_outline, ensure_ascii=False)}}]}

    class FakeHttp:
        async def post(self, *a: Any, **k: Any) -> Resp:
            captured.update(k.get("json") or {})
            return Resp()

        async def aclose(self) -> None:
            return None

    out = asyncio.run(
        compose.revise_outline(_ctx(), OUTLINE, "学生生源", client=FakeHttp(), topic="写一篇招生推文")  # type: ignore[arg-type]
    )
    # 新方向词触发了按它重检索素材
    assert calls == ["学生生源"]
    assert out["title"] == "学生生源质量再创新高"
    msgs = captured.get("messages") or []
    system, user = msgs[0]["content"], msgs[1]["content"]
    # 系统提示要求领会主题词、整份重写
    assert "领会" in system and "整份" in system and "重写" in system
    # 用户提示标明新方向，并使用新检索到的素材（旧素材被替换）
    assert "【新方向】" in user and "学生生源" in user
    assert "本科录取生源质量持续跃升" in user and "（来源：src.txt" in user
    # 旧选题的素材块不再进提示词的素材库（a.txt / b.txt 是 _ctx 里的旧块）
    assert "（来源：a.txt" not in user and "（来源：b.txt" not in user


def test_revise_outline_local_edit_keeps_original_material(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        compose,
        "gather_material",
        lambda *a, **k: calls.append("called") or ([], [], {}),  # type: ignore[func-returns-value]
    )

    class Resp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"choices": [{"message": {"content": json.dumps(OUTLINE, ensure_ascii=False)}}]}

    class FakeHttp:
        async def post(self, *a: Any, **k: Any) -> Resp:
            return Resp()

        async def aclose(self) -> None:
            return None

    out = asyncio.run(
        compose.revise_outline(_ctx(), OUTLINE, "第二节换个说法", client=FakeHttp(), topic="科研突破")  # type: ignore[arg-type]
    )
    assert calls == []  # 局部修改不重检索
    assert out["title"] == "科研新突破"


# ---- 卡片只改某一节（如第 3 节改成「学生生源」）：逐节检索素材，大纲结构不动 ----


def test_gather_outline_material_retrieves_per_section(monkeypatch: pytest.MonkeyPatch) -> None:
    queries: list[str] = []

    def fake_search(query: str, limit: int) -> list[dict]:
        queries.append(query)
        return [
            {
                "file": f"doc-{abs(hash(query)) % 10000}",
                "line": 1,
                "text": f"关于「{query}」的素材",
                "excerpt": "",
                "score": 1.0,
            }
        ]

    monkeypatch.setattr(compose, "_dedup_search", fake_search)
    outline = {
        "title": "科研布局再升级",
        "sections": [
            {"heading": "战略领航"},
            {"heading": "学生生源"},
            {"heading": "育人成效：科研训练赋能学生成长"},
        ],
    }
    blocks, _rules, meta = compose.gather_outline_material(outline, [])
    # 标题 + 每一节各检索一次：改过的第 2 节用自己的小标题「学生生源」检索
    assert queries == ["科研布局再升级", "战略领航", "学生生源", "育人成效：科研训练赋能学生成长"]
    refs = meta["sectionRefs"]
    assert len(refs) == 3
    assert all(len(r) == 1 for r in refs)
    by_ref = {b["ref"]: b["text"] for b in blocks}
    # 第 2 节（学生生源）拿到的就是生源素材，而不是标题/其他节的素材
    assert by_ref[refs[1][0]] == "关于「学生生源」的素材"
    assert "学生生源" in by_ref[refs[1][0]]
    assert "战略领航" in by_ref[refs[0][0]]
    assert "科研布局再升级" in by_ref["A1"]  # 标题检索拿到的整体素材
    # 每节素材 ref 互不重复
    assert len({r[0] for r in refs}) == 3


def test_prepare_with_outline_uses_section_retrieval(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []
    monkeypatch.setattr(
        compose,
        "gather_material",
        lambda *a, **k: called.append("topic") or ([], [], {"terms": []}),  # type: ignore[func-returns-value]
    )
    monkeypatch.setattr(
        compose,
        "gather_outline_material",
        lambda outline, rules=None: called.append("outline")
        or (
            [{"ref": "A1", "text": "生源素材", "file": "s.txt", "line": 1}],
            [],
            {"terms": ["生源"], "sectionRefs": [["A1"]]},
        ),
    )
    settings = Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
    outline = {"title": "科研进展", "sections": [{"heading": "学生生源"}]}
    ctx = compose._prepare("写一篇科研推文", [], "auto", settings, "wechat", outline=outline)
    assert called == ["outline"]
    assert ctx["blocks"][0]["text"] == "生源素材"
    assert ctx["meta"]["sectionRefs"] == [["A1"]]


def test_pipeline_confirmed_outline_prompt_carries_section_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = _patch_pipeline(monkeypatch)
    monkeypatch.setattr(
        compose,
        "_prepare",
        lambda *a, **k: {
            **_ctx(),
            "meta": {"terms": ["科研"], "scanned": 2, "sectionRefs": [["A1"], ["A2"]]},
        },
    )

    async def run() -> list[dict]:
        return [e async for e in pipeline.run_pipeline_stream("科研突破", [], confirmed_outline=OUTLINE)]

    asyncio.run(run())
    assert prompts
    assert "1. 平台建设（本节优先用素材：A1）" in prompts[0]
    assert "2. 人才培养（本节优先用素材：A2）" in prompts[0]
    assert "每节正文只写该节小标题的主题" in prompts[0]
