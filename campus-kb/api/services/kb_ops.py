"""知识库运维响应转换：操作记录行 → KbOperationOut。"""

from __future__ import annotations

from typing import Any

from ..schemas import KbOperationOut


def operation_items(rows: list[dict[str, Any]]) -> list[KbOperationOut]:
    items: list[KbOperationOut] = []
    for row in rows:
        raw_result = row.get("result")
        items.append(
            KbOperationOut(
                id=str(row.get("id") or ""),
                action=str(row.get("action") or ""),
                target=str(row.get("target") or ""),
                actor=str(row.get("actor") or ""),
                status=str(row.get("status") or ""),
                createdAt=str(row.get("createdAt") or ""),
                finishedAt=str(row.get("finishedAt") or ""),
                durationMs=float(row.get("durationMs") or 0.0),
                result=raw_result if isinstance(raw_result, dict) else {},
                error=str(row.get("error") or ""),
            )
        )
    return items
