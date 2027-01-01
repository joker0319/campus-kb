"""知识库在线运维（T1.4）：文档增删改、重建索引、快照 / 回滚。

范围与取舍：
- 文档 = `corpus/text/*.txt`（检索语料）；文件名即文档名（去 `.txt`），与检索结果的
  `file` 字段一致。内部档案（`*_DOCUMENT`）可经 scope=all / internal 管理，
  默认列表只给公开档，避免通过只读 MCP 工具泄露内部档案。
- 每次写操作（增 / 改 / 删 / 重建索引 / 快照 / 回滚）都清空检索缓存，保证改动立即可见；
  同时把 action、target、耗时（durationMs）、状态与结果写入 `jobs` 表 `kind=kb`
  的操作记录，供管理员在 `/api/admin/kb/operations` 查看；重启后残留的 running
  记录由启动恢复标为 failed。
- 快照是 `data/kb-snapshots/kb-<UTC时间>-<随机>.zip`，含 `manifest.json`（文件列表、
  字节数、sha256）与 `text/` 下的正文；默认只覆盖语料正文，不含图片与外部元数据。
- 回滚先自动打一份 `pre-rollback:<id>` 安全快照，再用目录整换（staging → text）
  原子替换，避免半恢复状态；同时删除快照之后新增、快照中不存在的文档。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import db, jobs as jobs_store, rag, search

logger = logging.getLogger(__name__)

KB_DOC_MAX_BYTES = 1_000_000
SNAPSHOT_VERSION = 1
SNAPSHOT_ID_RE = re.compile(r"^kb-\d{8}T\d{6}-[0-9a-f]{6}$")
INTERNAL_SUFFIX = "_DOCUMENT"
SCOPES = ("public", "internal", "all")


class KbError(ValueError):
    """知识库运维参数或状态错误。"""


class KbNotFound(KbError):
    """知识库文档或快照不存在。"""


# ---------------------------------------------------------------- 基础路径与校验


def _text_dir() -> Path:
    return search.corpus_dir()


def snapshots_dir() -> Path:
    return db.data_dir() / "kb-snapshots"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mtime_iso(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
    except OSError:
        return ""
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_scope(scope: str) -> str:
    value = (scope or "public").strip().lower()
    if value not in SCOPES:
        raise KbError("scope 仅支持 public / internal / all")
    return value


def normalize_name(name: str) -> str:
    """文档名规范化与白名单校验：返回去 `.txt` 的文档名（可含中文标题字符）。"""
    raw = (name or "").strip()
    if raw.lower().endswith(".txt"):
        raw = raw[:-4]
    stem = raw.strip()
    if not stem:
        raise KbError("文档名不能为空")
    if len(stem) > 160:
        raise KbError("文档名最长 160 个字符")
    if stem in (".", "..") or stem.startswith("."):
        raise KbError("文档名不能以 . 开头")
    if any(ch in stem for ch in ("/", "\\", "\x00")) or any(ord(ch) < 32 for ch in stem):
        raise KbError("文档名不能包含路径分隔符、控制字符或空字节")
    return stem


def doc_file_name(stem: str) -> str:
    return f"{stem}.txt"


def is_internal(stem: str) -> bool:
    return stem.endswith(INTERNAL_SUFFIX)


def _doc_scope(stem: str) -> str:
    return "internal" if is_internal(stem) else "public"


def _doc_path(name: str) -> Path:
    stem = normalize_name(name)
    return _text_dir() / doc_file_name(stem)


def _doc_summary(path: Path) -> dict[str, Any]:
    stem = path.stem
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        size = path.stat().st_size
    except OSError:
        text, size = "", 0
    return {
        "name": stem,
        "scope": _doc_scope(stem),
        "title": rag.title_of(stem),
        "bytes": size,
        "chars": len(text),
        "lines": len(text.splitlines()),
        "updatedAt": _mtime_iso(path),
    }


def _clear_search_caches() -> None:
    search.clear_caches()
    rag.clear_index_caches()


# ---------------------------------------------------------------- 操作记录包装


def _run_op(
    action: str, target: str, actor: str, fn: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
    """执行一次运维动作并写入任务队列记录（耗时 / 状态 / 结果）。"""
    record = jobs_store.start_kb_operation(action, target, actor=actor)
    op_id = str(record["id"])
    started = time.perf_counter()
    try:
        result = fn()
    except Exception as exc:
        elapsed = (time.perf_counter() - started) * 1000
        try:
            jobs_store.finish_kb_operation(
                op_id,
                status="failed",
                duration_ms=elapsed,
                error=str(exc) or exc.__class__.__name__,
            )
        except Exception:  # noqa: BLE001 - 记录失败不掩盖原始错误
            logger.exception("知识库操作失败记录写入异常：%s", op_id)
        raise
    elapsed = (time.perf_counter() - started) * 1000
    finished = jobs_store.finish_kb_operation(
        op_id, status="done", duration_ms=elapsed, result=result
    )
    return {
        **result,
        "operationId": op_id,
        "durationMs": finished.get("durationMs", round(elapsed, 2)),
    }


# ---------------------------------------------------------------- 文档增删改查


def list_docs(scope: str = "public") -> list[dict[str, Any]]:
    """列出语料文档（按文档名排序）；scope=public 默认只含公开推文。"""
    resolved = _normalize_scope(scope)
    root = _text_dir()
    if not root.is_dir():
        return []
    rows = [_doc_summary(p) for p in sorted(root.glob("*.txt")) if p.is_file()]
    if resolved == "all":
        return rows
    return [row for row in rows if row["scope"] == resolved]


def read_doc(name: str) -> dict[str, Any]:
    """读取单个文档全文与元信息；不存在抛 KbNotFound。"""
    path = _doc_path(name)
    if not path.is_file():
        raise KbNotFound(f"文档不存在：{path.stem}")
    summary = _doc_summary(path)
    return {**summary, "content": path.read_text(encoding="utf-8", errors="replace")}


def save_doc(name: str, content: str, *, actor: str = "") -> dict[str, Any]:
    """新建或更新文档：原子写盘、清检索缓存、记录操作耗时与结果。"""
    stem = normalize_name(name)
    if not isinstance(content, str) or not content.strip():
        raise KbError("文档正文不能为空")
    if "\x00" in content:
        raise KbError("文档正文不能包含空字节")
    raw = content.encode("utf-8")
    if len(raw) > KB_DOC_MAX_BYTES:
        raise KbError(f"文档超过大小限制（{KB_DOC_MAX_BYTES} 字节）")

    def _do() -> dict[str, Any]:
        root = _text_dir()
        root.mkdir(parents=True, exist_ok=True)
        target = root / doc_file_name(stem)
        existed = target.is_file()
        tmp = root / f".{uuid.uuid4().hex}.tmp"
        try:
            tmp.write_bytes(raw)
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
        _clear_search_caches()
        chunks = len(rag.build_chunks((search.Doc(stem, content),)))
        return {
            "name": stem,
            "action": "updated" if existed else "created",
            "scope": _doc_scope(stem),
            "bytes": len(raw),
            "chars": len(content),
            "lines": len(content.splitlines()),
            "chunks": chunks,
        }

    return _run_op("doc.save", stem, actor, _do)


def delete_doc(name: str, *, actor: str = "") -> dict[str, Any]:
    """删除文档；文件不存在抛 KbNotFound（失败也会落一条操作记录）。"""
    stem = normalize_name(name)

    def _do() -> dict[str, Any]:
        path = _text_dir() / doc_file_name(stem)
        if not path.is_file():
            raise KbNotFound(f"文档不存在：{stem}")
        size = path.stat().st_size
        scope = _doc_scope(stem)
        path.unlink()
        _clear_search_caches()
        return {"name": stem, "deleted": True, "scope": scope, "bytes": size}

    return _run_op("doc.delete", stem, actor, _do)


# ---------------------------------------------------------------- 索引重建


def rebuild_index(*, actor: str = "", warm_vectors: bool = True) -> dict[str, Any]:
    """清空并全量重建检索索引（分块 / BM25，可选向量），返回各 scope 的统计。"""

    def _do() -> dict[str, Any]:
        _clear_search_caches()
        root = str(_text_dir())
        idx = rag.index_dir(root)
        removed = 0
        if idx.is_dir():
            for path in sorted(idx.glob("vectors-*.json")):
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    continue
        scopes: dict[str, dict[str, Any]] = {}
        for scope in (search.SCOPE_PUBLIC, search.SCOPE_ALL):
            docs = search.load_corpus(root, scope)
            stamp = search.corpus_stamp(root, scope)
            info = rag.warm_index(docs, root=root, stamp=stamp, with_vectors=warm_vectors)
            scopes[scope] = {
                "docs": len(docs),
                "chunks": int(info["chunks"]),
                "dense": bool(info["dense"]),
            }
        public = scopes[search.SCOPE_PUBLIC]
        return {
            "docs": scopes[search.SCOPE_ALL]["docs"],
            "publicDocs": public["docs"],
            "chunks": public["chunks"],
            "dense": public["dense"],
            "scopes": scopes,
            "removedIndexFiles": removed,
            "indexDir": str(idx),
        }

    return _run_op("index.rebuild", "corpus", actor, _do)


# ---------------------------------------------------------------- 快照 / 回滚


def _new_snapshot_id() -> str:
    base = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    return f"kb-{base}-{uuid.uuid4().hex[:6]}"


def _snapshot_path(snapshot_id: str) -> Path:
    sid = (snapshot_id or "").strip()
    if not SNAPSHOT_ID_RE.fullmatch(sid):
        raise KbError("快照 id 格式不正确")
    return snapshots_dir() / f"{sid}.zip"


def _read_manifest(path: Path) -> dict[str, Any]:
    try:
        with zipfile.ZipFile(path) as zf:
            data = json.loads(zf.read("manifest.json").decode("utf-8"))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
        raise KbError(f"快照损坏或清单缺失：{path.stem}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("files"), list):
        raise KbError(f"快照清单格式错误：{path.stem}")
    return data


def create_snapshot(label: str = "", *, actor: str = "") -> dict[str, Any]:
    """把当前语料正文打成 zip 快照，返回快照 id / 文件数 / 字节数。"""
    clean_label = (label or "").strip()
    if len(clean_label) > 200:
        raise KbError("快照备注最长 200 个字符")
    sid = _new_snapshot_id()

    def _do() -> dict[str, Any]:
        root = _text_dir()
        files = sorted(root.glob("*.txt")) if root.is_dir() else []
        entries: list[dict[str, Any]] = []
        payload: list[tuple[str, bytes]] = []
        total = 0
        for path in files:
            if not path.is_file():
                continue
            data = path.read_bytes()
            total += len(data)
            entries.append({
                "name": path.name,
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })
            payload.append((path.name, data))
        created_at = _now_iso()
        manifest = {
            "version": SNAPSHOT_VERSION,
            "id": sid,
            "createdAt": created_at,
            "createdBy": actor,
            "label": clean_label,
            "files": entries,
            "totalBytes": total,
        }
        dest_dir = snapshots_dir()
        dest_dir.mkdir(parents=True, exist_ok=True)
        final = dest_dir / f"{sid}.zip"
        tmp = dest_dir / f".{sid}.{uuid.uuid4().hex[:6]}.tmp"
        try:
            with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
                for fname, data in payload:
                    zf.writestr(f"text/{fname}", data)
            os.replace(tmp, final)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
        return {
            "snapshotId": sid,
            "label": clean_label,
            "files": len(entries),
            "bytes": total,
            "createdAt": created_at,
        }

    return _run_op("snapshot.create", sid, actor, _do)


def list_snapshots() -> list[dict[str, Any]]:
    """列出快照（最新在前）；损坏的快照也会列出并带 error 说明。"""
    root = snapshots_dir()
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(root.glob("kb-*.zip"), reverse=True):
        item: dict[str, Any] = {
            "id": path.stem,
            "createdAt": "",
            "createdBy": "",
            "label": "",
            "files": 0,
            "bytes": 0,
            "error": "",
        }
        try:
            manifest = _read_manifest(path)
            files = manifest.get("files") or []
            item.update({
                "createdAt": str(manifest.get("createdAt") or ""),
                "createdBy": str(manifest.get("createdBy") or ""),
                "label": str(manifest.get("label") or ""),
                "files": len(files),
                "bytes": int(manifest.get("totalBytes") or 0),
            })
        except KbError as exc:
            item["error"] = str(exc)
        out.append(item)
    return out


def _load_snapshot_contents(snapshot_id: str) -> dict[str, bytes]:
    """校验快照清单与 sha256，返回 {文件名（含 .txt）: 正文}。"""
    path = _snapshot_path(snapshot_id)
    if not path.is_file():
        raise KbNotFound(f"快照不存在：{snapshot_id}")
    manifest = _read_manifest(path)
    contents: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            for entry in manifest["files"]:
                if not isinstance(entry, dict):
                    raise KbError("快照清单条目格式错误")
                raw_name = str(entry.get("name") or "")
                stem = normalize_name(raw_name)
                fname = doc_file_name(stem)
                if fname != raw_name:
                    raise KbError(f"快照内文件名非法：{raw_name}")
                member = f"text/{fname}"
                if member not in names:
                    raise KbError(f"快照缺少文件：{fname}")
                data = zf.read(member)
                expected = str(entry.get("sha256") or "")
                if expected and hashlib.sha256(data).hexdigest() != expected:
                    raise KbError(f"快照文件校验失败：{fname}")
                contents[fname] = data
    except (OSError, zipfile.BadZipFile) as exc:
        raise KbError(f"快照损坏：{snapshot_id}") from exc
    return contents


def rollback_snapshot(snapshot_id: str, *, actor: str = "") -> dict[str, Any]:
    """回滚到指定快照：先自动备份当前状态，再整目录替换语料正文并清缓存。"""
    sid = (snapshot_id or "").strip()
    contents = _load_snapshot_contents(sid)  # 先完整校验，损坏时不进入操作记录

    def _do() -> dict[str, Any]:
        backup = create_snapshot(label=f"pre-rollback:{sid}", actor=actor)
        backup_id = str(backup["snapshotId"])
        root = _text_dir()
        existing = {p.name for p in root.glob("*.txt")} if root.is_dir() else set()
        removed = len(existing - set(contents))

        parent = root.parent
        parent.mkdir(parents=True, exist_ok=True)
        staging = parent / f".text-rollback-{uuid.uuid4().hex[:8]}"
        old = parent / f".text-old-{uuid.uuid4().hex[:8]}"
        staging.mkdir()
        for fname, data in contents.items():
            (staging / fname).write_bytes(data)

        moved_old = False
        try:
            if root.exists():
                os.replace(root, old)
                moved_old = True
            os.replace(staging, root)
        except Exception:
            if moved_old and not root.exists() and old.exists():
                os.replace(old, root)
            shutil.rmtree(staging, ignore_errors=True)
            raise
        if moved_old and old.exists():
            shutil.rmtree(old, ignore_errors=True)
        _clear_search_caches()
        return {
            "snapshotId": sid,
            "restored": len(contents),
            "removed": removed,
            "backupSnapshotId": backup_id,
            "docs": len(contents),
        }

    return _run_op("snapshot.rollback", sid, actor, _do)


# ---------------------------------------------------------------- 操作记录查询


def list_operations(limit: int = 50, action: str = "") -> list[dict[str, Any]]:
    """最近知识库运维操作（完整记录，最新在前）。"""
    return jobs_store.list_kb_operations(limit=limit, action=action)
