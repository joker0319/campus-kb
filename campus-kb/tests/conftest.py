"""测试全局默认：关闭本地 embedding 模型。

单测不应依赖 95MB 模型下载或本机缓存；纯 BM25 降级路径已能覆盖绝大多数逻辑。
需要验证稠密路的用例（tests/test_rag.py 的 fake_model 夹具）会自行覆盖为 auto，
并用假向量注入，避免真实推理。

语料隔离：`corpus/` 被 .gitignore（真实推文与内部档案只存本地），所以干净的
CI 检出里没有语料。依赖语料的测试（检索基线、裁决证据文件等）在没有语料时
应 skip 而不是失败——本地照常跑，CI 上跳过。
"""

from pathlib import Path

import pytest

_KB_ROOT = Path(__file__).resolve().parent.parent
_CORPUS_DIR = _KB_ROOT / "corpus" / "text"


def corpus_available() -> bool:
    """语料目录存在且有内容（本地有、CI 干净检出无）。"""
    return _CORPUS_DIR.is_dir() and any(_CORPUS_DIR.glob("*.txt"))


@pytest.fixture(autouse=True)
def embedding_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_EMBEDDING", "off")


@pytest.fixture(autouse=True)
def rate_limit_reset() -> None:
    """进程内限流计数按用例清零，避免跨用例累计触发 429。"""
    from api import ratelimit

    ratelimit.reset()
    yield
    ratelimit.reset()


@pytest.fixture(autouse=True)
def signed_in_client(request, monkeypatch: pytest.MonkeyPatch, tmp_path):
    """成稿/Agent 接口默认带一个已登录测试用户。

    `require_user` 直接依赖 `_auth.token_email`；打桩后测试不用关心 token 登录流程。
    验证鉴权/角色/归属本身的用例（test_auth / test_roles / test_ownership）自己建用户与临时库，不走这里。
    """
    if any(
        name in str(request.node.fspath)
        for name in (
            "test_auth.py",
            "test_roles.py",
            "test_ownership.py",
            "test_approvals.py",
            "test_audit.py",
            "test_kb.py",
            "test_telemetry.py",
            "test_retention.py",
            "test_sessions.py",
            "test_quota.py",
            "test_loadtest.py",
            "test_alert_webhook.py",
        )
    ):
        yield
        return
    from fastapi.testclient import TestClient

    from api import auth, db
    from api.main import app

    # 隔离默认关系库：接口鉴权（current_user → users 表）不再读写真实 data/campus.db
    monkeypatch.setenv("CAMPUS_DATABASE_URL", f"sqlite:///{(tmp_path / 'test-campus.db').as_posix()}")
    db.init_db()
    monkeypatch.setattr(auth, "token_email", lambda token: "test@campus.local")
    authed = TestClient(app)
    authed.headers["Authorization"] = "Bearer test-token"
    yield authed
