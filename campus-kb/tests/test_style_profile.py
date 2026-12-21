"""账号风格画像：统计层、档案提示词块、人工确认流、注入位置。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from api import compose, style_profile
from tools import derive_style_profile as derive


@pytest.fixture()
def isolated_profiles(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把档案文件与语料目录都指到临时目录，避免污染真实文件。"""
    profile_path = tmp_path / "style_profiles.json"
    monkeypatch.setattr(style_profile, "PROFILES_PATH", profile_path)
    return profile_path


def _write_profiles(path: Path, platforms: dict[str, Any]) -> None:
    path.write_text(json.dumps({"platforms": platforms}, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------- 统计层


def test_compute_stats_on_sample_corpus(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    text_dir = tmp_path / "text"
    text_dir.mkdir()
    (text_dir / "a_20260101_WX.txt").write_text(
        "实力圈粉！港城莞这场活动火了\n\n[图1]\n5月1日，香港城市大学（东莞）举办开放日，吸引逾五万人次参与，现场气氛热烈。\n"
        "在校园里走一走，能感受到不一样的氛围。\n来源：学生处\n",
        encoding="utf-8",
    )
    (text_dir / "b_20260102_WX.txt").write_text(
        "全国合作大学齐聚，共绘新图景\n\n11月6日，会议在香港城市大学（东莞）召开，全国11所高校参加。\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CAMPUS_CORPUS_DIR", str(text_dir))
    stats = derive.compute_stats("wechat")
    assert stats["sampleSize"] == 2
    assert stats["title"]["withExclamation"] == 0.5
    assert stats["sourceLineRate"] == 0.5
    assert stats["chars"]["median"] > 0
    assert stats["sentences"]["count"] >= 2
    assert stats["ruleFindings"]["perArticle"] >= 0


def test_compute_stats_empty_corpus_raises(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("CAMPUS_CORPUS_DIR", str(empty))
    with pytest.raises(RuntimeError):
        derive.compute_stats("wechat")


def test_merge_profile_keeps_manual_fields() -> None:
    existing = {
        "platform": "wechat",
        "handle": "某账号",
        "persona": "人工写的语气",
        "banned": ["绝了"],
        "status": "pending",
    }
    stats = {"sampleSize": 10, "chars": {"median": 1200}, "title": {"withExclamation": 0.5}}
    merged = derive.merge_profile(existing, stats, "wechat")
    assert merged["handle"] == "某账号"
    assert merged["persona"] == "人工写的语气"
    assert merged["banned"] == ["绝了"]
    assert merged["status"] == "pending"
    assert merged["stats"]["sampleSize"] == 10
    assert merged["statsAt"]


def test_merge_profile_creates_default_for_new_platform() -> None:
    merged = derive.merge_profile({}, {"sampleSize": 1}, "wechat")
    assert merged["platform"] == "wechat"
    assert merged["status"] == "active"
    assert merged["persona"] == ""


# ---------------------------------------------------------------- 提示词块


def test_prompt_block_contains_stats_only_when_profile_exists(isolated_profiles, monkeypatch) -> None:
    monkeypatch.setattr(style_profile, "PROFILES_PATH", isolated_profiles)
    assert style_profile.prompt_block("wechat") == ""

    _write_profiles(
        isolated_profiles,
        {
            "wechat": {
                "platform": "wechat",
                "status": "active",
                "persona": "",
                "stats": {
                    "sampleSize": 5,
                    "chars": {"p25": 1000, "median": 1500, "p75": 2000},
                    "title": {"length": {"median": 24}, "withExclamation": 0.4, "withVerticalBar": 0.2, "withNumber": 0.4},
                    "sentences": {"avgLength": 80.0, "longRatio": 0.66, "shortRatio": 0.09},
                    "sourceLineRate": 0.9,
                },
            }
        },
    )
    block = style_profile.prompt_block("wechat")
    assert "【账号约定】" in block
    assert "1500" in block and "常带「！」" in block and "来源" in block
    assert "规范命中" not in block  # 合规体检数字不进提示词


def test_pending_persona_is_excluded_until_approved(isolated_profiles, monkeypatch) -> None:
    monkeypatch.setattr(style_profile, "PROFILES_PATH", isolated_profiles)
    _write_profiles(
        isolated_profiles,
        {"wechat": {"platform": "wechat", "status": "pending", "persona": "第一人称带逛语气", "stats": {}}},
    )
    assert "第一人称带逛语气" not in style_profile.prompt_block("wechat")
    assert style_profile.active_persona("wechat") == ""


def test_approve_and_reject_flow(isolated_profiles, monkeypatch) -> None:
    monkeypatch.setattr(style_profile, "PROFILES_PATH", isolated_profiles)
    _write_profiles(
        isolated_profiles,
        {"wechat": {"platform": "wechat", "status": "pending", "persona": "第三人称报道口吻", "stats": {}}},
    )
    approved = style_profile.approve("wechat")
    assert approved["status"] == "active"
    assert "第三人称报道口吻" in style_profile.prompt_block("wechat")
    assert style_profile.status("wechat") == "active"

    rejected = style_profile.reject("wechat")
    assert rejected["persona"] == ""
    assert "第三人称报道口吻" not in style_profile.prompt_block("wechat")

    with pytest.raises(ValueError):
        style_profile.approve("wechat")  # persona 为空不能再确认


def test_xhs_block_keeps_legacy_account_tags(isolated_profiles, monkeypatch) -> None:
    monkeypatch.setattr(style_profile, "PROFILES_PATH", isolated_profiles)
    _write_profiles(
        isolated_profiles,
        {
            "xhs": {
                "platform": "xhs",
                "status": "active",
                "persona": "",
                "stats": {"chars": {"median": 400}, "title": {"length": {"median": 18}}},
            }
        },
    )
    block = style_profile.prompt_block("xhs")
    assert "必带固定标签" in block  # 来自 xhs_account.json
    # 人工账号档案已在时不再叠统计块（统计的「长句 76%」会和「短句 15–25 字」打架）
    assert "400" not in block
    assert "句长" not in block


# ---------------------------------------------------------------- 注入位置


def test_prepare_injects_wechat_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(compose, "gather_material", lambda *a, **k: ([], [], {"terms": []}))
    monkeypatch.setattr(
        compose.style_profile,
        "prompt_block",
        lambda platform: "【账号约定】\n往期篇幅：正文汉字中位 1500 字" if platform == "wechat" else "",
    )
    settings = compose.deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")
    ctx = compose._prepare("写一篇活动报道", [], "auto", settings, "wechat")
    assert "【账号约定】" in ctx["system_prompt"]
    assert "1500 字" in ctx["system_prompt"]


# ---------------------------------------------------------------- 接口


def test_style_profile_api_list_and_approve(isolated_profiles, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from api import auth
    from api.main import app

    monkeypatch.setattr(style_profile, "PROFILES_PATH", isolated_profiles)
    _write_profiles(
        isolated_profiles,
        {
            "wechat": {"platform": "wechat", "status": "pending", "persona": "第三人称报道口吻", "stats": {"chars": {"median": 1500}}},
            "xhs": {"platform": "xhs", "status": "active", "persona": "", "stats": {}},
        },
    )

    # 未登录不能确认
    original = auth.token_email
    auth.token_email = lambda token: None
    try:
        anon = TestClient(app)
        assert anon.post("/api/style-profile/wechat/approve").status_code == 401
    finally:
        auth.token_email = original

    c = TestClient(app)
    c.headers["Authorization"] = "Bearer x"

    listing = c.get("/api/style-profile").json()
    assert listing["platforms"]["wechat"]["exists"] is True
    assert listing["platforms"]["wechat"]["status"] == "pending"
    assert listing["platforms"]["wechat"]["persona"] == "第三人称报道口吻"

    ok = c.post("/api/style-profile/wechat/approve")
    assert ok.status_code == 200
    assert ok.json()["status"] == "active"

    bad = c.post("/api/style-profile/unknown/approve")
    assert bad.status_code == 400


def test_persona_with_school_alias_is_blocked(isolated_profiles, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(style_profile, "PROFILES_PATH", isolated_profiles)
    _write_profiles(
        isolated_profiles,
        {"wechat": {"platform": "wechat", "status": "pending", "persona": "多用「港城莞」简称，口吻亲切", "stats": {}}},
    )
    assert "港城莞" in style_profile.persona_violations("多用「港城莞」简称")
    with pytest.raises(ValueError, match="简称"):
        style_profile.approve("wechat")
    # 被拒的 persona 也不得进提示词（仍 pending）
    assert "港城莞" not in style_profile.prompt_block("wechat")
