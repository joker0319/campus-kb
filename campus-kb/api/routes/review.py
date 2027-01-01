"""校稿、检索、问答与导出路由。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import Response

from .. import deepseek, search as corpus_search
from ..deps import EngineDep, UserDep
from ..schemas import (
    ChatRequest,
    ChatResponse,
    ExportDocxRequest,
    ReviewFileResponse,
    ReviewRequest,
    ReviewResponse,
    RulesResponse,
)
from ..services import review as review_service

router = APIRouter()


@router.get("/api/rules")
def list_rules(engine: EngineDep) -> RulesResponse:
    return review_service.list_rules_payload(engine)


@router.post("/api/review")
def review(req: ReviewRequest, engine: EngineDep) -> ReviewResponse:
    return review_service.run_review(req, engine)


@router.get("/api/search")
def search(
    q: Annotated[str, Query(min_length=1, max_length=100, description="关键词或自然语言提问")],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    mode: Annotated[
        str, Query(description="hybrid / keyword / semantic / strict")
    ] = "hybrid",
    scope: Annotated[
        str, Query(description="public（默认，排除内部档案）/ all（含内部档案，仅供内部核查）")
    ] = corpus_search.SCOPE_PUBLIC,
) -> dict:
    """语料库混合检索：BM25 + 本地语义向量 → 文件名 + 行号 + 摘录 + 召回方式。

    结果里的 retrieval 字段说明本次是否真的启用了语义路（模型缺失时自动降级 BM25）。
    scope 默认 public，外部成稿与问答链路不会把内部档案当素材。
    """
    try:
        return corpus_search.search(q, limit=limit, mode=mode, scope=scope)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/review-file")
async def review_file(engine: EngineDep, file: UploadFile = File(...)) -> ReviewFileResponse:
    """上传 docx → 提取纯文本 → 规则校验 → 返回命中与可下载的 Markdown 报告。

    只接受 .docx；损坏或空文档返回 400。规则与报告生成复用 checker.py，不重写。
    """
    filename = file.filename or "upload.docx"
    if not filename.lower().endswith(".docx"):
        raise HTTPException(status_code=400, detail="仅支持 .docx 文件")
    data = await file.read()
    try:
        return review_service.run_review_file(filename, data, engine)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/export/docx")
def export_docx(req: ExportDocxRequest) -> Response:
    """把当前稿件导出为 .docx（校稿台「导出 docx」）。返回文件字节流。"""
    data, quoted_name = review_service.export_docx_file(req.content, req.title)
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quoted_name}"},
    )


@router.post("/api/chat")
async def chat(req: ChatRequest, engine: EngineDep, user: UserDep) -> ChatResponse:
    """AI 问答：检索知识库片段作为上下文，再交给 DeepSeek 解读。

    与确定性工具分开：本接口不产出校验结论，规则命中一律以 /api/review 为准。
    未配置密钥 503；上游调用失败 502。
    """
    try:
        result = await deepseek.ask(
            req.message,
            engine[0],
            [m.model_dump() for m in req.history],
        )
    except deepseek.DeepSeekNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return ChatResponse(**result)
