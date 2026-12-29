"""成稿反馈与最终版：落盘、汇总、非法输入与接口契约。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from api import db, feedback, models
from api.main import app


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    target = tmp_path / "data"
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(target))
    return target


class TestFeedbackStore:
    def test_record_then_summary(self, data_dir) -> None:
        feedback.record_feedback("up", title="A", platform="wechat", mode="grounded")
        feedback.record_feedback("down", title="B", platform="xhs", mode="general")
        feedback.record_feedback("up", title="C", platform="wechat", mode="grounded")

        s = feedback.summary()
        assert s["total"] == 3
        assert s["up"] == 2 and s["down"] == 1
        assert s["upRate"] == pytest.approx(0.667, abs=1e-3)
        assert s["byPlatform"]["wechat"]["total"] == 2
        assert s["byMode"]["general"]["down"] == 1

    def test_invalid_rating_rejected(self, data_dir) -> None:
        with pytest.raises(ValueError):
            feedback.record_feedback("meh", title="A")

    def test_bad_session_id_rejected(self, data_dir) -> None:
        with pytest.raises(ValueError):
            feedback.record_feedback("up", title="A", session_id="../x")

    def test_invalid_rows_skipped(self, data_dir) -> None:
        """库里 rating 非法的脏行跳过，不影响其它反馈读取。"""
        now = datetime.now(timezone.utc)
        with db.session_scope() as session:
            session.add(models.Feedback(id="fb-bad", rating="meh", created_at=now))
            session.add(models.Feedback(id="fb-ok", rating="up", created_at=now))
        rows = feedback.load_feedback()
        assert len(rows) == 1 and rows[0]["id"] == "fb-ok" and rows[0]["rating"] == "up"

    def test_write_failure_does_not_raise(self, data_dir, monkeypatch) -> None:
        """落库失败不能打断用户操作（反馈只是统计）。"""

        def boom(*args, **kwargs):
            raise SQLAlchemyError("db down")

        monkeypatch.setattr(db, "session_scope", boom)
        # 应静默返回记录而不是抛错
        entry = feedback.record_feedback("up", title="X")
        assert entry["rating"] == "up"


class TestFinalStore:
    def _payload(self, title: str = "最终版标题") -> dict:
        return {
            "topic": "选题",
            "article": {"title": title, "lead": "", "sections": [], "imageSuggestions": []},
            "markdown": "# 标题",
            "platform": "wechat",
            "style": "news",
            "mode": "grounded",
            "sources": [],
        }

    def test_save_then_get(self, data_dir) -> None:
        record = feedback.save_final(self._payload())
        again = feedback.get_final(record["id"])
        assert again is not None
        assert again["title"] == "最终版标题"

    def test_list_is_newest_first(self, data_dir) -> None:
        a = feedback.save_final(self._payload("A"))
        b = feedback.save_final(self._payload("B"))
        titles = [x["title"] for x in feedback.list_finals()]
        assert titles == ["B", "A"]
        assert {x["id"] for x in feedback.list_finals()} == {a["id"], b["id"]}

    def test_requires_article_title(self, data_dir) -> None:
        with pytest.raises(ValueError):
            feedback.save_final({"topic": "t", "article": {}})

    def test_illegal_id_returns_none(self, data_dir) -> None:
        assert feedback.get_final("../etc/passwd") is None

    def test_corrupt_final_skipped(self, data_dir) -> None:
        with db.session_scope() as session:
            session.add(models.Final(id="bad", payload="oops"))  # type: ignore[arg-type]
        assert feedback.list_finals() == []
        assert feedback.get_final("bad") is None


class TestFeedbackHttp:
    def test_post_feedback(self, data_dir) -> None:
        client = TestClient(app)
        r = client.post("/api/feedback", json={
            "rating": "up", "title": "标题", "platform": "wechat", "mode": "grounded",
        })
        assert r.status_code == 200
        body = r.json()
        assert body["rating"] == "up"
        assert body["id"].startswith("fb-")

    def test_post_feedback_rejects_unknown_rating(self, data_dir) -> None:
        client = TestClient(app)
        r = client.post("/api/feedback", json={"rating": "good", "title": "x"})
        assert r.status_code == 400

    def test_summary_endpoint(self, data_dir) -> None:
        client = TestClient(app)
        client.post("/api/feedback", json={"rating": "down", "title": "x"})
        r = client.get("/api/feedback/summary")
        assert r.status_code == 200
        assert r.json()["total"] == 1

    def test_save_final_and_get(self, data_dir) -> None:
        client = TestClient(app)
        r = client.post("/api/final", json={
            "topic": "选题",
            "article": {"title": "最终版", "lead": "", "sections": [], "imageSuggestions": []},
            "markdown": "# 最终版", "platform": "wechat",
        })
        assert r.status_code == 200
        fid = r.json()["id"]

        listing = client.get("/api/final").json()
        assert listing["total"] == 1 and listing["items"][0]["title"] == "最终版"

        detail = client.get(f"/api/final/{fid}")
        assert detail.status_code == 200
        assert detail.json()["markdown"] == "# 最终版"

    def test_unknown_final_404(self, data_dir) -> None:
        client = TestClient(app)
        assert client.get("/api/final/nope").status_code == 404

    def test_final_requires_title(self, data_dir) -> None:
        client = TestClient(app)
        r = client.post("/api/final", json={"topic": "选题", "article": {}})
        assert r.status_code == 400
