"""运行追踪：记录/读取往返、非法 id 拒绝、失败标记、列表倒序、与 pipeline 的集成。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import trace as trace_store


@pytest.fixture(autouse=True)
def _isolated_traces(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path))


def test_run_id_rejects_path_traversal() -> None:
    with pytest.raises(ValueError):
        trace_store.save_run({"runId": "../evil", "steps": []})
    with pytest.raises(ValueError):
        trace_store.load_run("a/b")


def test_recorder_roundtrip_and_list(tmp_path: Path) -> None:
    r1 = trace_store.RunRecorder(topic="选题一", platform="wechat", style="auto", auto_revise=True)
    r1.step({"id": "retrieve", "label": "检索语料", "detail": "命中 3 条"})
    r1.step({"id": "compose", "label": "Agent 成稿", "detail": "完成 4 个段落"})
    r1.finish({"pipeline": {"revisions": [{"instruction": "x"}], "finalCounts": {"error": 0, "warn": 1}}})

    got = trace_store.load_run(r1.run_id)
    assert got is not None
    assert got["ok"] is True
    assert got["topic"] == "选题一"
    assert [s["id"] for s in got["steps"]] == ["retrieve", "compose"]
    assert got["steps"][1]["detail"] == "完成 4 个段落"
    assert got["revisions"] == 1
    assert got["finalCounts"]["error"] == 0
    # 耗时字段存在（>=0）
    assert got["steps"][0]["ms"] >= 0

    r2 = trace_store.RunRecorder(topic="选题二", platform="xhs", style="note")
    r2.fail("模型不可用")

    items = trace_store.list_runs(limit=10)
    assert [x["topic"] for x in items] == ["选题二", "选题一"]  # 按时间倒序
    assert items[0]["ok"] is False
    assert items[0]["error"] == "模型不可用"
    assert items[0]["stepCount"] == 0
    assert items[1]["ok"] is True


def test_load_missing_and_corrupt(tmp_path: Path) -> None:
    assert trace_store.load_run("tr-nope") is None
    p = trace_store.trace_dir() / "tr-corrupt.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("not json", encoding="utf-8")
    assert trace_store.load_run("tr-corrupt") is None


def test_pipeline_records_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    """集成：跑一次流水线（假模型），recorder 应记下各步骤并最终 ok。"""
    from api import compose, deepseek, pipeline

    payload = {
        "title": "科研新进展",
        "lead": "导语",
        "sections": [
            {"heading": "进展", "paragraphs": [{"text": "学校取得进展。", "cites": ["A1"]}]}
        ],
        "imageSuggestions": [],
    }

    # 直接 patch _stream_model_raw 避免依赖真实客户端细节
    async def fake_stream(cfg, system_prompt, user_prompt, client):  # noqa: ANN001
        yield json.dumps(payload, ensure_ascii=False)

    monkeypatch.setattr(compose, "_stream_model_raw", fake_stream)
    monkeypatch.setattr(compose, "_prepare", lambda *a, **k: _fake_ctx())

    rules, _ = _rules()
    rec = trace_store.RunRecorder(topic="选题", platform="wechat", style="auto", auto_revise=False)

    async def collect() -> list[dict]:
        return [
            ev
            async for ev in pipeline.run_pipeline_stream(
                "选题", rules, auto_revise=False, recorder=rec
            )
        ]

    events = asyncio.run(collect())
    meta = next(e for e in events if e["type"] == "meta")
    assert meta["runId"] == rec.run_id
    done = next(e for e in events if e["type"] == "done")
    assert "pipeline" in done["result"]

    saved = trace_store.load_run(rec.run_id)
    assert saved is not None
    assert saved["ok"] is True
    ids = [s["id"] for s in saved["steps"]]
    assert ids[0] == "risk" and "retrieve" in ids and "compose" in ids and "review" in ids and "export" in ids


def _rules():
    import checker

    return checker.load_rules()


def _fake_ctx() -> dict:
    """给 pipeline 用的最小上下文：不触发真实检索与模型。"""
    from api import deepseek, styles

    spec = styles.resolve_style("wechat", "auto", "写一篇科研进展推文")
    settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
    return {
        "spec": spec,
        "platform": {"id": "wechat", "name": "公众号"},
        "blocks": [{"ref": "A1", "id": "A1", "title": "档案", "text": "学校取得进展。"}],
        "rule_items": [],
        "meta": {"terms": ["科研", "进展"], "scanned": 1},
        "mode": "grounded",
        "cfg": settings,
        "system_prompt": "sys",
        "user_prompt": "user",
        "word_limit": None,
    }


def test_trace_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """接口：未登录 401、非法 id 400、不存在 404、列表返回摘要。"""
    from api import auth
    from api.main import app

    # 未登录
    original = auth.token_email
    auth.token_email = lambda token: None
    try:
        anon = TestClient(app)
        assert anon.get("/api/traces").status_code == 401
        assert anon.get("/api/traces/tr-x").status_code == 401
    finally:
        auth.token_email = original

    c = TestClient(app)
    c.headers["Authorization"] = "Bearer x"
    assert c.get("/api/traces/bad/id").status_code == 404
    assert c.get("/api/traces/tr-missing").status_code == 404
    assert c.get("/api/traces").json() == {"total": 0, "items": []}

    r = trace_store.RunRecorder(topic="接口选题", platform="wechat", style="auto")
    r.step({"id": "retrieve", "label": "检索语料", "detail": "命中 2 条"})
    r.finish({"pipeline": {"revisions": [], "finalCounts": {"error": 0, "warn": 0}}})

    listed = c.get("/api/traces").json()
    assert listed["total"] == 1
    assert listed["items"][0]["runId"] == r.run_id
    assert listed["items"][0]["topic"] == "接口选题"
    detail = c.get(f"/api/traces/{r.run_id}")
    assert detail.status_code == 200
    assert detail.json()["steps"][0]["id"] == "retrieve"
