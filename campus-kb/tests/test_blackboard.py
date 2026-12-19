"""黑板（RunBoard）：任务认领/完成/跳过、产物读写、事件记录与快照。"""

from __future__ import annotations

import pytest

from api import blackboard


def test_plan_is_idempotent_and_claim_done() -> None:
    board = blackboard.RunBoard(run_id="bb-1", topic="选题")
    board.plan([{"id": "retrieve", "label": "检索语料"}, {"id": "compose", "label": "Agent 成稿"}])
    board.plan([{"id": "retrieve", "label": "检索语料"}])  # 重复登记不叠加
    assert [t.id for t in board.tasks] == ["retrieve", "compose"]

    t = board.claim("retrieve", actor="retriever")
    assert t.status == "running" and t.by == "retriever"
    board.done("retrieve", detail="命中 3 条", actor="retriever")
    assert board.task("retrieve").status == "done"
    assert board.task("retrieve").detail == "命中 3 条"

    types = [e.type for e in board.events]
    assert types == ["task_claimed", "task_done"]


def test_task_auto_registers_and_skip() -> None:
    board = blackboard.RunBoard(run_id="bb-2", topic="选题")
    board.plan([{"id": "retrieve", "label": "检索语料"}])
    # 计划外的条件任务（revise）即时登记
    t = board.task("revise")
    assert t.id == "revise"
    board.skip("revise", reason="没有需要修订的 error")
    assert board.task("revise").status == "skipped"
    assert board.task("revise").detail == "没有需要修订的 error"


def test_artifacts_put_get_has() -> None:
    board = blackboard.RunBoard(run_id="bb-3", topic="选题")
    assert board.get("ctx") is None and not board.has("ctx")
    board.put("ctx", {"blocks": [1, 2]})
    assert board.has("ctx") and board.get("ctx") == {"blocks": [1, 2]}
    board.put("result", {"a": 1})
    assert board.summary()["artifactNames"] == ["ctx", "result"]


def test_summary_snapshot() -> None:
    board = blackboard.RunBoard(run_id="bb-4", topic="选题", platform="wechat", style="auto")
    board.plan([{"id": "retrieve", "label": "检索语料"}])
    board.claim("retrieve", actor="retriever")
    board.done("retrieve", detail="命中 1 条")
    board.put("ctx", {"seed": True})
    snap = board.summary()
    assert snap["runId"] == "bb-4"
    assert snap["tasks"][0]["id"] == "retrieve"
    assert snap["tasks"][0]["status"] == "done"
    assert snap["events"][0]["type"] == "task_claimed"
    assert snap["artifactNames"] == ["ctx"]


def test_new_board_id_unique() -> None:
    a = blackboard.new_board_id()
    b = blackboard.new_board_id()
    assert a != b and a.startswith("bb-")


def test_pipeline_exposes_board_in_done(monkeypatch: pytest.MonkeyPatch) -> None:
    """一次流水线运行后，done 结果带黑板快照，且每个计划任务都被走完（done/skipped）。"""
    import asyncio
    import json

    from api import compose, deepseek, pipeline

    payload = {
        "title": "科研新进展",
        "lead": "导语",
        "sections": [
            {"heading": "进展", "paragraphs": [{"text": "学校取得进展。", "cites": ["A1"]}]}
        ],
        "imageSuggestions": [],
    }

    async def fake_stream(cfg, system_prompt, user_prompt, client):  # noqa: ANN001
        yield json.dumps(payload, ensure_ascii=False)

    from api import styles

    spec = styles.resolve_style("wechat", "auto", "写一篇科研进展推文")
    settings = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
    ctx = {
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

    monkeypatch.setattr(compose, "_stream_model_raw", fake_stream)
    monkeypatch.setattr(compose, "_prepare", lambda *a, **k: ctx)

    import checker

    rules, _ = checker.load_rules()

    async def run() -> list[dict]:
        return [e async for e in pipeline.run_pipeline_stream("选题", rules, auto_revise=False)]

    events = asyncio.run(run())
    done = next(e for e in events if e["type"] == "done")
    board = done["result"]["pipeline"]["board"]
    statuses = {t["id"]: t["status"] for t in board["tasks"]}
    # retrieve/compose/review/export 都是 done；revise 条件未触发 → skipped
    assert statuses["retrieve"] == "done"
    assert statuses["compose"] == "done"
    assert statuses["review"] == "done"
    assert statuses["export"] == "done"
    assert statuses["revise"] == "skipped"
    assert "artifactNames" in board and "events" in board
