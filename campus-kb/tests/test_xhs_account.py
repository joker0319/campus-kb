"""账号档案测试：固定标签补齐、提示注入、档案缺失时降级。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from api import xhs_account


@pytest.fixture(autouse=True)
def _clear_cache():
    xhs_account.load.cache_clear()
    yield
    xhs_account.load.cache_clear()


def _use(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, payload: dict | None) -> None:
    """把档案指向临时文件；payload=None 表示文件不存在。用 monkeypatch 保证测试后复原。"""
    path = tmp_path / "xhs_account.json"
    if payload is not None:
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    else:
        path = tmp_path / "missing.json"
    monkeypatch.setattr(xhs_account, "ACCOUNT_PATH", path)
    xhs_account.load.cache_clear()


class TestLoad:
    def test_reads_account_fields(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _use(monkeypatch, tmp_path, {
            "handle": "港城莞校园日记",
            "region": "广东东莞",
            "fixedTags": ["#港城莞", "#香港城市大学东莞"],
            "tagCount": {"min": 6, "max": 9},
        })
        acc = xhs_account.load()
        assert acc["handle"] == "港城莞校园日记"
        assert acc["fixedTags"] == ("#港城莞", "#香港城市大学东莞")
        assert acc["tagCount"] == (6, 9)

    def test_missing_file_falls_back_to_defaults(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _use(monkeypatch, tmp_path, None)
        acc = xhs_account.load()
        # 档案丢了也要保住账号识别标签，且不抛异常
        assert acc["fixedTags"] == ("#香港城市大学东莞", "#港城大东莞", "#港城莞")
        assert acc["tagCount"] == (7, 10)

    def test_broken_json_falls_back(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = tmp_path / "bad.json"
        path.write_text("{not json", encoding="utf-8")
        monkeypatch.setattr(xhs_account, "ACCOUNT_PATH", path)
        xhs_account.load.cache_clear()
        assert xhs_account.load()["fixedTags"]

    def test_invalid_ranges_use_defaults(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _use(monkeypatch, tmp_path, {"fixedTags": ["#港城莞"], "tagCount": {"min": 9, "max": 3}})
        assert xhs_account.load()["tagCount"] == (7, 10)


class TestPromptBlock:
    def test_contains_fixed_tags_and_counts(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _use(monkeypatch, tmp_path, {
            "handle": "港城莞校园日记",
            "region": "广东东莞",
            "fixedTags": ["#香港城市大学东莞", "#港城大东莞", "#港城莞"],
            "defaultTags": ["#小红书高校YOUNG计划"],
            "tagCount": {"min": 7, "max": 10},
            "titleLength": {"min": 11, "max": 20},
            "emojiRange": {"min": 2, "max": 4},
            "banned": ["史上最强"],
            "persona": "校园小编第一人称",
        })
        block = xhs_account.prompt_block()
        assert "港城莞校园日记" in block
        assert "#香港城市大学东莞" in block
        assert "#小红书高校YOUNG计划" in block
        assert "7–10" in block
        assert "11–20" in block
        assert "2–4" in block
        assert "史上最强" in block
        assert "校园小编第一人称" in block

    def test_omits_unset_optional_fields(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _use(monkeypatch, tmp_path, {"fixedTags": ["#港城莞"]})
        block = xhs_account.prompt_block()
        assert "禁用表达" not in block
        assert "账号语气" not in block
        assert "固定栏目" not in block


class TestEnsureTags:
    def test_prepends_fixed_and_dedupes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _use(monkeypatch, tmp_path, {
            "fixedTags": ["#香港城市大学东莞", "#港城莞"],
            "tagCount": {"min": 7, "max": 10},
        })
        out = xhs_account.ensure_tags(["#校园开放日", "#港城莞", "探校日记"])
        assert out == ["#香港城市大学东莞", "#港城莞", "#校园开放日", "#探校日记"]

    def test_caps_at_max(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _use(monkeypatch, tmp_path, {"fixedTags": ["#港城莞"], "tagCount": {"min": 3, "max": 5}})
        out = xhs_account.ensure_tags([f"#场景{i}" for i in range(10)])
        assert len(out) == 5
        assert out[0] == "#港城莞"

    def test_never_drops_fixed_when_max_too_small(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """上限比固定标签还少时，固定标签不能被截掉。"""
        _use(monkeypatch, tmp_path, {
            "fixedTags": ["#a", "#b", "#c"],
            "tagCount": {"min": 1, "max": 2},
        })
        out = xhs_account.ensure_tags([])
        assert out == ["#a", "#b", "#c"]

    def test_blank_and_duplicate_input(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _use(monkeypatch, tmp_path, {"fixedTags": ["#港城莞"], "tagCount": {"min": 7, "max": 10}})
        assert xhs_account.ensure_tags(["", "  ", "#港城莞"]) == ["#港城莞"]
