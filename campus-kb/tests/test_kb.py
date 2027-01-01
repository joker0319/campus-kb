"""知识库在线运维测试（T1.4）：文档增删改后检索可见性、重建索引、快照回滚、
操作耗时/结果入任务队列，以及管理员接口权限与删除类 MCP 工具的审批链路。
"""

from __future__ import annotations

import asyncio
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from api import approvals, auth, db, jobs as jobs_store, kb, mcp_guard, rag, search
from api.main import app


class _Headers:
    def __init__(self, values: dict[str, str]) -> None:
        self._values = {k.lower(): v for k, v in values.items()}

    def get(self, key: str, default: str = "") -> str:
        return self._values.get(key.lower(), default)

    def items(self):  # noqa: ANN201
        return self._values.items()


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    corpus = tmp_path / "corpus" / "text"
    corpus.mkdir(parents=True)
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("CAMPUS_CORPUS_DIR", str(corpus))
    monkeypatch.setenv("CAMPUS_INDEX_DIR", str(tmp_path / "idx"))
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(data))
    monkeypatch.setenv("CAMPUS_EMBEDDING", "off")
    monkeypatch.setenv("CAMPUS_DATABASE_URL", f"sqlite:///{(tmp_path / 'kb.db').resolve().as_posix()}")
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "1")
    monkeypatch.setenv("CAMPUS_AUTH_SECRET", "test-secret-kb")
    monkeypatch.delenv("CAMPUS_ADMIN_EMAILS", raising=False)
    for name in (
        "CAMPUS_MCP_API_KEY",
        "CAMPUS_MCP_API_KEYS",
        "CAMPUS_MCP_KEY_ROLES",
        "CAMPUS_MCP_RATE_LIMIT",
        "CAMPUS_MCP_RATE_WINDOW",
        "CAMPUS_MCP_APPROVAL_TTL",
    ):
        monkeypatch.delenv(name, raising=False)
    auth.clear_codes()
    db.init_db()
    search.clear_caches()
    rag.clear_caches()
    mcp_guard.reset_rate_limits()
    yield tmp_path
    search.clear_caches()
    rag.clear_caches()
    auth.clear_codes()


def _search(query: str, scope: str = search.SCOPE_PUBLIC) -> dict[str, Any]:
    return search.search(query, mode="keyword", limit=10, scope=scope)


def _client() -> TestClient:
    return TestClient(app)


def _login(client: TestClient, email: str) -> str:
    auth.clear_codes()
    code = client.post("/api/auth/code", json={"email": email}).json()["dev_code"]
    resp = client.post("/api/auth/verify", json={"email": email, "code": code})
    assert resp.status_code == 200
    return resp.json()["token"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------- 文档增删改可见性


def test_save_update_delete_change_search_visibility() -> None:
    assert _search("古籍阅览室").get("total", 0) == 0

    created = kb.save_doc(
        "图书馆开放时间_20260101_WX",
        "图书馆开放时间\n\n古籍阅览室每周一开放，周六 9:00-21:00。",
        actor="ops@example.com",
    )
    assert created["action"] == "created" and created["scope"] == "public"
    assert created["operationId"].startswith("job-") and created["chunks"] == 1
    assert created["durationMs"] >= 0

    hits = _search("古籍阅览室")
    assert hits["total"] >= 1
    assert hits["results"][0]["file"] == "图书馆开放时间_20260101_WX"
    docs = kb.list_docs()
    assert [d["name"] for d in docs] == ["图书馆开放时间_20260101_WX"]
    detail = kb.read_doc("图书馆开放时间_20260101_WX.txt")  # 允许带 .txt
    assert "古籍阅览室" in detail["content"] and detail["lines"] == 3

    updated = kb.save_doc(
        "图书馆开放时间_20260101_WX",
        "图书馆开放时间\n\n食堂早餐 6:30 开始供应，午餐 11:30 开始。",
        actor="ops@example.com",
    )
    assert updated["action"] == "updated"
    assert _search("古籍阅览室")["total"] == 0
    assert _search("食堂早餐")["results"][0]["file"] == "图书馆开放时间_20260101_WX"

    deleted = kb.delete_doc("图书馆开放时间_20260101_WX", actor="ops@example.com")
    assert deleted["deleted"] is True and deleted["bytes"] > 0
    assert _search("食堂早餐")["total"] == 0
    assert kb.list_docs() == []
    with pytest.raises(kb.KbNotFound):
        kb.read_doc("图书馆开放时间_20260101_WX")


def test_delete_missing_doc_logs_failed_operation() -> None:
    with pytest.raises(kb.KbNotFound):
        kb.delete_doc("不存在的文档")
    ops = kb.list_operations(action="doc.delete")
    assert len(ops) == 1
    assert ops[0]["status"] == "failed" and "不存在" in str(ops[0].get("error") or "")
    assert ops[0]["durationMs"] >= 0


def test_internal_document_kept_out_of_public_scope() -> None:
    kb.save_doc("公开推文_20260101_WX", "公开推文正文：书院开放日报名。")
    kb.save_doc("内部档案_20260101_DOCUMENT", "内部档案正文：会议室租赁报价单。")

    public_names = [d["name"] for d in kb.list_docs("public")]
    internal_names = [d["name"] for d in kb.list_docs("internal")]
    all_names = [d["name"] for d in kb.list_docs("all")]
    assert public_names == ["公开推文_20260101_WX"]
    assert internal_names == ["内部档案_20260101_DOCUMENT"]
    assert sorted(all_names) == sorted(public_names + internal_names)

    assert _search("会议室租赁报价单")["total"] == 0
    assert _search("会议室租赁报价单", scope=search.SCOPE_ALL)["total"] >= 1
    assert kb.read_doc("内部档案_20260101_DOCUMENT")["scope"] == "internal"
    with pytest.raises(kb.KbError):
        kb.list_docs("secret")


def test_name_and_content_validation() -> None:
    for bad in ("", "   ", "..", "../x", "a/b", "a\\b", ".hidden", "x" * 161, "bad\x00name"):
        with pytest.raises(kb.KbError):
            kb.save_doc(bad, "正文")
    with pytest.raises(kb.KbError):
        kb.save_doc("ok", "  \n ")
    with pytest.raises(kb.KbError):
        kb.save_doc("ok", "x" * (kb.KB_DOC_MAX_BYTES + 1))
    # 没有任何文档因为校验失败落盘
    assert kb.list_docs("all") == []


# ---------------------------------------------------------------- 索引重建


def test_rebuild_index_removes_stale_vectors_and_records_operation() -> None:
    kb.save_doc("文档一_20260101_WX", "第一份文档：图书馆开放时间 8:00-22:00。")
    kb.save_doc("文档二_20260102_WX", "第二份文档：食堂早餐 6:30 开始供应。")

    idx = rag.index_dir(str(search.corpus_dir()))
    idx.mkdir(parents=True, exist_ok=True)
    stale = idx / "vectors-old-1.json"
    keep = idx / "notes.txt"
    stale.write_text("{}", encoding="utf-8")
    keep.write_text("keep", encoding="utf-8")

    result = kb.rebuild_index(actor="ops@example.com", warm_vectors=False)
    assert result["docs"] == 2 and result["publicDocs"] == 2
    assert result["chunks"] >= 2 and result["dense"] is False
    assert result["removedIndexFiles"] == 1
    assert result["indexDir"] == str(idx)
    assert result["scopes"]["public"]["docs"] == 2
    assert result["scopes"]["all"]["docs"] == 2
    assert result["durationMs"] >= 0 and result["operationId"].startswith("job-")
    assert not stale.exists() and keep.exists()

    # 重建后检索仍可用
    assert _search("食堂早餐")["results"][0]["file"] == "文档二_20260102_WX"

    ops = kb.list_operations(action="index.rebuild")
    assert len(ops) == 1
    assert ops[0]["status"] == "done" and ops[0]["actor"] == "ops@example.com"
    assert ops[0]["result"]["chunks"] == result["chunks"]
    assert ops[0]["durationMs"] >= 0


def test_operations_are_jobs_and_cannot_be_retried() -> None:
    saved = kb.save_doc("可检索文档_20260101_WX", "图书馆自习区座位预约说明。")
    summary = jobs_store.list_jobs(limit=10)
    assert summary and summary[0]["kind"] == "kb" and summary[0]["status"] == "done"
    assert summary[0]["id"] == saved["operationId"]
    with pytest.raises(ValueError, match="不支持重试"):
        jobs_store.requeue_failed(saved["operationId"], owner=None)
    with pytest.raises(ValueError, match="不支持恢复"):
        jobs_store.resume_job(saved["operationId"], owner=None)
    with pytest.raises(ValueError, match="不支持后台重跑"):
        asyncio.run(jobs_store.run_job(saved["operationId"], []))


def test_interrupted_kb_operation_is_marked_failed_on_recovery() -> None:
    record = jobs_store.start_kb_operation("doc.save", "半途文档", actor="ops@example.com")
    op_id = record["id"]
    assert any(j["id"] == op_id for j in jobs_store.unfinished_jobs())

    results = asyncio.run(jobs_store.recover_unfinished_jobs([]))
    assert any(r["id"] == op_id and r["status"] == "failed" for r in results)
    done = jobs_store.load_job(op_id)
    assert done is not None and done["status"] == "failed"
    assert "重启" in str(done.get("error") or "")
    assert done["items"][0]["status"] == "failed"
    assert all(j["id"] != op_id for j in jobs_store.unfinished_jobs())


# ---------------------------------------------------------------- 快照与回滚


def test_snapshot_rollback_restores_documents_and_search() -> None:
    kb.save_doc("文档A_20260101_WX", "文档A旧版：樱花大道春季赏花路线。")
    kb.save_doc("文档B_20260102_WX", "文档B：校车时刻表 7:00 发车。")
    snap = kb.create_snapshot("baseline", actor="ops@example.com")
    assert snap["files"] == 2 and snap["bytes"] > 0
    assert snap["snapshotId"].startswith("kb-")
    listed = kb.list_snapshots()
    assert listed[0]["id"] == snap["snapshotId"]
    assert listed[0]["label"] == "baseline" and listed[0]["files"] == 2
    assert listed[0]["createdBy"] == "ops@example.com" and listed[0]["error"] == ""

    # 快照之后：改 A、删 B、新增 C
    kb.save_doc("文档A_20260101_WX", "文档A新版：图书馆通宵自习室开放。")
    kb.delete_doc("文档B_20260102_WX")
    kb.save_doc("文档C_20260103_WX", "文档C：体育馆羽毛球场地预约。")
    assert _search("樱花大道")["total"] == 0
    assert _search("体育馆羽毛球")["total"] >= 1
    assert _search("校车时刻表")["total"] == 0

    result = kb.rollback_snapshot(snap["snapshotId"], actor="ops@example.com")
    assert result["snapshotId"] == snap["snapshotId"]
    assert result["restored"] == 2 and result["removed"] == 1 and result["docs"] == 2
    assert result["backupSnapshotId"].startswith("kb-")
    assert result["backupSnapshotId"] != snap["snapshotId"]

    assert "樱花大道" in kb.read_doc("文档A_20260101_WX")["content"]
    assert "校车时刻表" in kb.read_doc("文档B_20260102_WX")["content"]
    with pytest.raises(kb.KbNotFound):
        kb.read_doc("文档C_20260103_WX")
    assert _search("樱花大道")["results"][0]["file"] == "文档A_20260101_WX"
    assert _search("校车时刻表")["results"][0]["file"] == "文档B_20260102_WX"
    assert _search("体育馆羽毛球")["total"] == 0

    snapshots = kb.list_snapshots()
    backup = next(s for s in snapshots if s["id"] == result["backupSnapshotId"])
    assert backup["label"] == f"pre-rollback:{snap['snapshotId']}"
    ops = kb.list_operations(action="snapshot.rollback")
    assert ops[0]["status"] == "done" and ops[0]["target"] == snap["snapshotId"]
    assert ops[0]["result"]["restored"] == 2 and ops[0]["durationMs"] >= 0


def test_snapshot_rollback_rejects_bad_id_missing_and_tampered_archive() -> None:
    kb.save_doc("文档X_20260101_WX", "原始正文：图书馆周末开放。")
    snap = kb.create_snapshot("v1")
    sid = snap["snapshotId"]

    with pytest.raises(kb.KbError):
        kb.rollback_snapshot("../../etc/passwd")
    with pytest.raises(kb.KbNotFound):
        kb.rollback_snapshot("kb-20260101T000000-abcdef")

    # 篡改快照内正文但保留旧清单：sha256 校验失败，语料不被改动
    path = kb.snapshots_dir() / f"{sid}.zip"
    with zipfile.ZipFile(path) as zf:
        entries = {name: zf.read(name) for name in zf.namelist()}
    entries["text/文档X_20260101_WX.txt"] = "被篡改的正文".encode("utf-8")
    tampered = kb.snapshots_dir() / f"{sid}.zip.tmp"
    with zipfile.ZipFile(tampered, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    tampered.replace(path)

    with pytest.raises(kb.KbError, match="校验失败"):
        kb.rollback_snapshot(sid)
    assert "原始正文" in kb.read_doc("文档X_20260101_WX")["content"]
    # 校验失败不进入操作记录，也没有产生安全快照
    assert kb.list_operations(action="snapshot.rollback") == []
    assert len(kb.list_snapshots()) == 1


def test_list_snapshots_reports_corrupt_zip() -> None:
    root = kb.snapshots_dir()
    root.mkdir(parents=True, exist_ok=True)
    broken = root / "kb-20260101T000000-badbad.zip"
    broken.write_bytes(b"not a zip")
    rows = kb.list_snapshots()
    assert len(rows) == 1 and rows[0]["id"] == "kb-20260101T000000-badbad"
    assert "损坏" in rows[0]["error"]


# ---------------------------------------------------------------- HTTP 管理员接口


def test_admin_kb_endpoints_require_admin() -> None:
    editor = _login(_client(), "editor@example.com")
    anon = _client()
    calls = [
        ("get", "/api/admin/kb/docs", None),
        ("get", "/api/admin/kb/docs/demo", None),
        ("put", "/api/admin/kb/docs/demo", {"content": "正文"}),
        ("delete", "/api/admin/kb/docs/demo", None),
        ("post", "/api/admin/kb/rebuild", {}),
        ("get", "/api/admin/kb/snapshots", None),
        ("post", "/api/admin/kb/snapshots", {}),
        ("post", "/api/admin/kb/snapshots/kb-20260101T000000-abcdef/rollback", None),
        ("get", "/api/admin/kb/operations", None),
    ]
    for method, url, body in calls:
        kwargs: dict[str, Any] = {}
        if body is not None:
            kwargs["json"] = body
        r_anon = getattr(anon, method)(url, **kwargs)
        assert r_anon.status_code == 401, (method, url)
        r_editor = getattr(anon, method)(url, headers=_auth(editor), **kwargs)
        assert r_editor.status_code == 403, (method, url)


def test_admin_kb_http_crud_rebuild_snapshot_and_operations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    monkeypatch.setenv("CAMPUS_ADMIN_EMAILS", "admin@example.com")
    token = _login(client, "admin@example.com")
    headers = _auth(token)
    name = "在线新增文档_20260101_WX"
    quoted = quote(name, safe="")

    # 新建 → 检索立即可见
    r = client.put(f"/api/admin/kb/docs/{quoted}", headers=headers, json={"content": "标题\n\n图书馆通宵自习区开放到 23:00。"})
    assert r.status_code == 200
    saved = r.json()
    assert saved["action"] == "created" and saved["chunks"] == 1
    assert saved["operationId"].startswith("job-") and saved["durationMs"] >= 0
    found = client.get("/api/search", params={"q": "通宵自习区", "mode": "keyword"})
    assert found.status_code == 200
    assert any(x["file"] == name for x in found.json()["results"])

    # 列表、详情、校验错误、404
    listed = client.get("/api/admin/kb/docs", headers=headers)
    assert listed.status_code == 200 and listed.json()["total"] == 1
    assert listed.json()["items"][0]["name"] == name
    detail = client.get(f"/api/admin/kb/docs/{quoted}", headers=headers)
    assert detail.status_code == 200 and "通宵自习区" in detail.json()["content"]
    assert client.get("/api/admin/kb/docs/missing-doc", headers=headers).status_code == 404
    bad = client.put("/api/admin/kb/docs/.hidden", headers=headers, json={"content": "正文"})
    assert bad.status_code == 400
    assert client.delete("/api/admin/kb/docs/missing-doc", headers=headers).status_code == 404

    # 快照 → 修改 → 回滚
    snap = client.post("/api/admin/kb/snapshots", headers=headers, json={"label": "before-change"})
    assert snap.status_code == 200
    sid = snap.json()["snapshotId"]
    assert snap.json()["files"] == 1
    upd = client.put(f"/api/admin/kb/docs/{quoted}", headers=headers, json={"content": "标题\n\n图书馆闭馆维修中。"})
    assert upd.status_code == 200 and upd.json()["action"] == "updated"
    snaps = client.get("/api/admin/kb/snapshots", headers=headers)
    assert snaps.status_code == 200 and snaps.json()["total"] == 1
    rolled = client.post(f"/api/admin/kb/snapshots/{sid}/rollback", headers=headers)
    assert rolled.status_code == 200 and rolled.json()["restored"] == 1
    assert "通宵自习区" in client.get(f"/api/admin/kb/docs/{quoted}", headers=headers).json()["content"]

    # 重建索引
    rebuilt = client.post("/api/admin/kb/rebuild", headers=headers, json={"warmVectors": False})
    assert rebuilt.status_code == 200
    assert rebuilt.json()["docs"] == 1 and rebuilt.json()["chunks"] == 1

    # 操作记录含耗时与结果，可按 action 过滤
    ops = client.get("/api/admin/kb/operations", headers=headers)
    assert ops.status_code == 200
    items = ops.json()["items"]
    done_actions = {o["action"] for o in items if o["status"] == "done"}
    assert {"doc.save", "snapshot.create", "snapshot.rollback", "index.rebuild"} <= done_actions
    assert all(o["durationMs"] >= 0 for o in items)
    # 前面删除不存在文档的 404 也落了失败记录
    assert any(o["action"] == "doc.delete" and o["status"] == "failed" for o in items)
    only_rebuild = client.get(
        "/api/admin/kb/operations", headers=headers, params={"action": "index.rebuild"}
    )
    assert [o["action"] for o in only_rebuild.json()["items"]] == ["index.rebuild"]
    assert only_rebuild.json()["items"][0]["result"]["chunks"] == 1

    # 删除 → 检索不可见
    deleted = client.delete(f"/api/admin/kb/docs/{quoted}", headers=headers)
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
    after = client.get("/api/search", params={"q": "通宵自习区", "mode": "keyword"})
    assert all(x["file"] != name for x in after.json()["results"])
    assert client.get("/api/admin/kb/docs", headers=headers).json()["total"] == 0


# ---------------------------------------------------------------- MCP 删除/回滚审批链路


def _http_ctx(tool: str, arguments: Any, headers: dict[str, str] | None = None):
    request = SimpleNamespace(headers=_Headers(headers or {}))
    return SimpleNamespace(
        method="tools/call",
        params={"name": tool, "arguments": arguments},
        request=request,
    )


def _run_middleware(ctx: Any):
    calls: list[Any] = []

    async def _next(c: Any) -> str:
        calls.append(c)
        return "executed"

    async def _main() -> Any:
        return await mcp_guard.guard_middleware(ctx, _next)

    return asyncio.run(_main()), calls


def test_mcp_mutations_go_through_risk_guard_and_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_MCP_API_KEYS", "boss:key-a,writer:key-w")
    monkeypatch.setenv("CAMPUS_MCP_KEY_ROLES", "boss:admin,writer:editor")
    kb.save_doc("待删除文档_20260101_WX", "待删除正文：旧通知。")
    admin_headers = {"X-API-Key": "key-a"}
    writer_headers = {"X-API-Key": "key-w"}

    # 写工具 save_kb_doc：editor 缺 confirm 被拦，带 confirm 放行
    blocked, calls = _run_middleware(
        _http_ctx("save_kb_doc", {"name": "x", "content": "y"}, writer_headers)
    )
    assert not calls and json.loads(blocked["content"][0]["text"])["error"]["code"] == "confirmation_required"
    ok, calls = _run_middleware(
        _http_ctx("save_kb_doc", {"name": "x", "content": "y", "confirm": True}, writer_headers)
    )
    assert len(calls) == 1 and ok == "executed"

    # destructive 删除：即使 admin + confirm 也必须审批，不执行上游
    args = {"name": "待删除文档_20260101_WX", "confirm": True}
    blocked, calls = _run_middleware(_http_ctx("delete_kb_doc", args, admin_headers))
    assert calls == []
    payload = json.loads(blocked["content"][0]["text"])
    assert payload["error"]["code"] == "approval_required"
    aid = payload["error"]["approval_id"]
    assert aid.startswith("ap-")
    # 未审批前文档仍在
    assert kb.read_doc("待删除文档_20260101_WX")["name"] == "待删除文档_20260101_WX"
    # editor 无权调用 destructive，也不新建审批单
    denied, calls = _run_middleware(_http_ctx("delete_kb_doc", args, writer_headers))
    assert calls == [] and json.loads(denied["content"][0]["text"])["error"]["code"] == "forbidden"

    # 审批通过后，以同一参数 + approval_id 重调放行且审批单被消费
    approvals.approve(aid, "admin@example.com")
    allowed, calls = _run_middleware(
        _http_ctx("delete_kb_doc", {**args, "approval_id": aid}, admin_headers)
    )
    assert allowed == "executed" and len(calls) == 1
    assert approvals.get_approval(aid)["status"] == "consumed"

    # 回滚快照同样是 destructive：未审批拦截
    snap = kb.create_snapshot("v1")
    blocked2, calls2 = _run_middleware(
        _http_ctx(
            "rollback_kb_snapshot",
            {"snapshot_id": snap["snapshotId"], "confirm": True},
            admin_headers,
        )
    )
    assert calls2 == []
    assert json.loads(blocked2["content"][0]["text"])["error"]["code"] == "approval_required"


def test_mcp_kb_tools_execute_and_return_json() -> None:
    async def scenario() -> None:
        saved = await _call("save_kb_doc", {"name": "工具文档_20260101_WX", "content": "标题\n\n工具写入正文。"})
        assert saved["action"] == "created"
        docs = await _call("list_kb_docs", {})
        assert docs["total"] == 1 and docs["items"][0]["name"] == "工具文档_20260101_WX"
        detail = await _call("read_kb_doc", {"name": "工具文档_20260101_WX"})
        assert "工具写入正文" in detail["content"]
        rebuilt = await _call("rebuild_kb_index", {"warm_vectors": False})
        assert rebuilt["docs"] == 1 and rebuilt["chunks"] >= 1
        snap = await _call("create_kb_snapshot", {"label": "mcp"})
        snaps = await _call("list_kb_snapshots", {})
        assert snaps["total"] == 1 and snaps["items"][0]["id"] == snap["snapshotId"]
        missing = await mcp_server_call("read_kb_doc", {"name": "没有这个文档"})
        assert "不存在" in missing

    asyncio.run(scenario())


async def _call(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = await mcp_server_call(tool, arguments)
    return json.loads(result) if isinstance(result, str) else result


async def mcp_server_call(tool: str, arguments: dict[str, Any]) -> Any:
    from api import mcp_server

    res = await mcp_server.mcp.call_tool(tool, arguments)
    content = getattr(res, "content", res)
    texts = [getattr(item, "text", str(item)) for item in content]
    return "\n".join(texts)
