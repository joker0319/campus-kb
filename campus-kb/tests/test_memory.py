"""对话记忆持久化：落盘、限长、非法会话 ID 与端点契约。"""

import json

import pytest
from fastapi.testclient import TestClient

from api import deepseek, memory
from api.main import app


@pytest.fixture
def session_dir(tmp_path, monkeypatch):
    target = tmp_path / "sessions"
    monkeypatch.setenv("CAMPUS_SESSION_DIR", str(target))
    return target


class TestSessionStore:
    def test_append_then_load(self, session_dir) -> None:
        assert memory.load("s1") == []
        memory.append("s1", "上一个问题", "上一个回答")

        assert memory.load("s1") == [
            {"role": "user", "content": "上一个问题"},
            {"role": "assistant", "content": "上一个回答"},
        ]
        payload = json.loads((session_dir / "s1.json").read_text(encoding="utf-8"))
        assert payload["turns"] and payload["updatedAt"]

    def test_keeps_only_recent_turns(self, session_dir) -> None:
        for idx in range(memory.MAX_TURNS + 5):
            memory.append("s2", f"q{idx}", f"a{idx}")

        turns = memory.load("s2")
        assert len(turns) == memory.MAX_TURNS * 2
        assert turns[0]["content"] == "q5"
        assert turns[-1]["content"] == f"a{memory.MAX_TURNS + 4}"

    def test_clear_removes_session(self, session_dir) -> None:
        memory.append("s3", "问题", "回答")
        memory.clear("s3")
        assert memory.load("s3") == []
        assert not (session_dir / "s3.json").exists()

    @pytest.mark.parametrize("bad", ["../etc/passwd", "a/b", "", "x" * 65, "bad id"])
    def test_illegal_session_id_rejected(self, session_dir, bad: str) -> None:
        # 读取容错降级为空，不能让非法 ID 把问答打挂
        assert memory.load(bad) == []
        # 写入必须拒绝，杜绝路径穿越落盘
        with pytest.raises(ValueError):
            memory.append(bad, "问题", "回答")
        # clear 用于清理入口，非法 ID 直接忽略而不是抛错
        memory.clear(bad)

    def test_corrupt_file_degrades_to_empty(self, session_dir) -> None:
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / "broken.json").write_text("{not json", encoding="utf-8")
        assert memory.load("broken") == []

    def test_empty_answer_is_not_persisted(self, session_dir) -> None:
        memory.append("s4", "问题", "   ")
        assert memory.load("s4") == []


class TestMemoryEndpoint:
    @pytest.fixture
    def client(self) -> TestClient:
        return TestClient(app)

    def test_stored_history_wins_and_answer_is_saved(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch, session_dir
    ) -> None:
        memory.append("sess1", "上一个问题", "上一个回答")
        seen: dict[str, object] = {}

        async def fake_stream(message, rules, history=None, **kwargs):
            seen["history"] = history
            yield {
                "type": "done",
                "result": {
                    "answer": "新回答", "steps": [], "model": "test-model", "usedTools": [],
                },
            }

        monkeypatch.setattr(
            deepseek, "get_settings", lambda: deepseek.Settings(deepseek_api_key="sk-test")
        )
        monkeypatch.setattr("api.main.agent.run_agent_stream", fake_stream)

        response = client.post(
            "/api/agent/stream",
            json={
                "message": "新问题",
                "sessionId": "sess1",
                "history": [{"role": "user", "content": "前端旧历史"}],
            },
        )

        assert response.status_code == 200
        assert seen["history"] == [
            {"role": "user", "content": "上一个问题"},
            {"role": "assistant", "content": "上一个回答"},
        ]
        assert memory.load("sess1")[-1]["content"] == "新回答"

    def test_first_session_falls_back_to_request_history(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch, session_dir
    ) -> None:
        seen: dict[str, object] = {}

        async def fake_stream(message, rules, history=None, **kwargs):
            seen["history"] = history
            yield {
                "type": "done",
                "result": {"answer": "回答", "steps": [], "model": "m", "usedTools": []},
            }

        monkeypatch.setattr(
            deepseek, "get_settings", lambda: deepseek.Settings(deepseek_api_key="sk-test")
        )
        monkeypatch.setattr("api.main.agent.run_agent_stream", fake_stream)

        client.post(
            "/api/agent/stream",
            json={
                "message": "新问题",
                "sessionId": "fresh",
                "history": [{"role": "user", "content": "前端历史"}, {"role": "assistant", "content": "旧回答"}],
            },
        )
        assert len(seen["history"]) == 2  # type: ignore[arg-type]

    def test_old_turns_are_passed_as_brief_to_agent(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch, session_dir
    ) -> None:
        for idx in range(14):
            memory.append("briefsess", f"老问题{idx}", f"老回答{idx}，内容较长" * 4)
        seen: dict[str, object] = {}

        async def fake_stream(message, rules, history=None, **kwargs):
            seen["history"] = history
            seen["brief"] = kwargs.get("brief")
            yield {
                "type": "done",
                "result": {"answer": "好", "steps": [], "model": "m", "usedTools": []},
            }

        monkeypatch.setattr(
            deepseek, "get_settings", lambda: deepseek.Settings(deepseek_api_key="sk-test")
        )
        monkeypatch.setattr("api.main.agent.run_agent_stream", fake_stream)
        client.post(
            "/api/agent/stream",
            json={"message": "继续", "sessionId": "briefsess"},
        )
        assert isinstance(seen["brief"], str) and "老问题" in seen["brief"]
        assert len(seen["history"]) == memory.KEEP_RECENT_TURNS * 2  # type: ignore[arg-type]

    def test_invalid_session_id_returns_422(self, client: TestClient) -> None:
        response = client.post(
            "/api/agent/stream", json={"message": "你好", "sessionId": "../bad"}
        )
        assert response.status_code == 422

    def test_clear_endpoint(self, client: TestClient, session_dir) -> None:
        memory.append("s5", "问题", "回答")
        response = client.delete("/api/agent/memory/s5")
        assert response.status_code == 200
        assert response.json() == {"ok": True}
        assert memory.load("s5") == []


class TestDraftStore:
    """跨轮续稿：草稿单独落盘，与对话历史分开存。"""

    def _result(self) -> dict:
        return {
            "article": {"title": "标题", "lead": "", "sections": [], "tags": []},
            "markdown": "# 标题",
            "html": "",
            "sources": [],
            "rules": [],
        }

    def test_save_then_load(self, session_dir) -> None:
        memory.save_draft("s1", "写一篇推文", "news", "wechat", self._result())
        draft = memory.load_draft("s1")
        assert draft is not None
        assert draft["topic"] == "写一篇推文"
        assert draft["style"] == "news"
        assert draft["platform"] == "wechat"
        assert draft["result"]["article"]["title"] == "标题"

    def test_missing_returns_none(self, session_dir) -> None:
        assert memory.load_draft("nope") is None

    def test_clear_removes_draft(self, session_dir) -> None:
        memory.save_draft("s2", "选题", "auto", "wechat", self._result())
        memory.clear("s2")
        assert memory.load_draft("s2") is None

    def test_corrupt_draft_returns_none(self, session_dir) -> None:
        drafts = session_dir.parent / "drafts"
        drafts.mkdir(parents=True, exist_ok=True)
        (drafts / "broken.json").write_text("{not json", encoding="utf-8")
        assert memory.load_draft("broken") is None

    def test_draft_without_article_is_ignored(self, session_dir) -> None:
        memory.save_draft("s3", "选题", "auto", "wechat", {"sources": []})
        assert memory.load_draft("s3") is None

    def test_illegal_session_id_rejected(self, session_dir) -> None:
        with pytest.raises(ValueError):
            memory.save_draft("../x", "选题", "auto", "wechat", self._result())
        assert memory.load_draft("a/b") is None


class TestDraftStore:
    """跨轮续稿：草稿单独落盘，与对话历史分开存。"""

    def _result(self) -> dict:
        return {
            "article": {"title": "标题", "lead": "", "sections": [], "tags": []},
            "markdown": "# 标题",
            "html": "",
            "sources": [],
            "rules": [],
        }

    def test_save_then_load(self, session_dir) -> None:
        memory.save_draft("s1", "写一篇推文", "news", "wechat", self._result())
        draft = memory.load_draft("s1")
        assert draft is not None
        assert draft["topic"] == "写一篇推文"
        assert draft["style"] == "news"
        assert draft["platform"] == "wechat"
        assert draft["result"]["article"]["title"] == "标题"

    def test_missing_returns_none(self, session_dir) -> None:
        assert memory.load_draft("nope") is None

    def test_clear_removes_draft(self, session_dir) -> None:
        memory.save_draft("s2", "选题", "auto", "wechat", self._result())
        memory.clear("s2")
        assert memory.load_draft("s2") is None

    def test_corrupt_draft_returns_none(self, session_dir) -> None:
        drafts = session_dir.parent / "drafts"
        drafts.mkdir(parents=True, exist_ok=True)
        (drafts / "broken.json").write_text("{not json", encoding="utf-8")
        assert memory.load_draft("broken") is None

    def test_draft_without_article_is_ignored(self, session_dir) -> None:
        memory.save_draft("s3", "选题", "auto", "wechat", {"sources": []})
        assert memory.load_draft("s3") is None

    def test_illegal_session_id_rejected(self, session_dir) -> None:
        with pytest.raises(ValueError):
            memory.save_draft("../x", "选题", "auto", "wechat", self._result())
        assert memory.load_draft("a/b") is None


class TestContextCompression:
    """上下文压缩：旧轮次进摘要 brief，prompt 只带受限 brief + 最近几轮原文。"""

    def test_old_turns_compressed_into_brief(self, session_dir) -> None:
        for idx in range(18):
            memory.append(
                "long",
                f"第{idx}个问题，关于选题策划与新闻稿写作",
                f"第{idx}条回答，这里是较长的正文内容，描述具体做法与注意点。" * 3,
            )
        ctx = memory.context("long")
        assert len(ctx["turns"]) == memory.KEEP_RECENT_TURNS * 2
        assert ctx["turns"][0]["content"].startswith("第12个问题")
        assert ctx["brief"]
        assert len(ctx["brief"]) <= memory.MAX_BRIEF_CHARS
        # 最近摘要里仍能找到较早轮次的痕迹
        assert "第11个问题" in ctx["brief"]
        # 落盘也存了 brief（供下次追加时接着并入）
        raw = json.loads((session_dir / "long.json").read_text(encoding="utf-8"))
        assert raw["brief"] and len(raw["brief"]) <= memory.MAX_BRIEF_CHARS

    def test_context_is_bounded_vs_full_transcript(self, session_dir) -> None:
        """30 轮长对话：受限上下文体积不足全量原文的 30%。"""
        full = 0
        for idx in range(30):
            q = f"问题{idx}：" + "校园开放日与招生宣传" * 4
            a = f"回答{idx}：" + "这是一段较长的助手回复，包含素材编号与结构化要点。" * 6
            full += len(q) + len(a)
            memory.append("bounded", q, a)
        ctx = memory.context("bounded")
        compact = len(ctx["brief"]) + sum(len(t["content"]) for t in ctx["turns"])
        assert compact < full * 0.3
        assert len(ctx["turns"]) == memory.KEEP_RECENT_TURNS * 2

    def test_brief_budget_keeps_latest_lines(self) -> None:
        turns = [
            {"role": "user", "content": f"很早的问题{i}"}
            if i % 2 == 0
            else {"role": "assistant", "content": f"很早的回答{i}"}
            for i in range(8)
        ]
        brief = memory.merge_brief("", turns, budget=60)
        assert len(brief) <= 60
        assert "问题6" in brief or "回答7" in brief  # 保留更晚的信息
        assert "问题0" not in brief

    def test_clear_removes_brief(self, session_dir) -> None:
        for idx in range(15):
            memory.append("clr", f"问{idx}", f"答{idx}")
        assert memory.context("clr")["brief"]
        memory.clear("clr")
        assert memory.context("clr") == {"brief": "", "turns": []}

    def test_key_sentence_strips_citations_and_clips(self) -> None:
        line = memory._key_sentence("## 标题\n已完成初稿[A1][A2]。后续内容…", 30)
        assert "[A1]" not in line and line.startswith("标题")
        assert len(line) <= 31
