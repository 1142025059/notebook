"""MCP 等外部调用方使用的 JSON API。

这一层只做协议转换和错误映射，业务规则都在 questions/summaries/imports 中。
"""
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .db import db
from .imports import (BatchError, get_batch, resolve_category, stage_questions,
                      stage_summaries)
from .questions import get_question_detail, search_questions
from .summaries import get_summary, search_summaries

router = APIRouter(prefix="/api/v1", tags=["api"])


class QuestionItemIn(BaseModel):
    title: str = Field(..., description="题干，支持 Markdown")
    answer: str = Field("", description="可选回答，支持 Markdown")
    reference: str = Field("", description="可选参考答案，支持 Markdown；入库时写成该题的参考答案")


class SummaryItemIn(BaseModel):
    title: str = Field(..., description="总结标题")
    content: str = Field(..., description="Markdown 正文")


class StageQuestionsIn(BaseModel):
    category: str | int = Field(..., description="分类名称或 id")
    items: list[QuestionItemIn] = Field(..., description="待审批题目")
    label: str = Field("", description="清单标题，可选")
    source: str = Field("mcp", description="来源标记")
    agent: str = Field("", description="提交方 Agent 名称，可选")
    model: str = Field("", description="提交方使用的模型名，可选")


class StageSummariesIn(BaseModel):
    category: str | int = Field(..., description="分类名称或 id")
    items: list[SummaryItemIn] = Field(..., description="待审批知识总结")
    label: str = Field("", description="批次标签，可选")
    source: str = Field("mcp", description="来源标记")
    agent: str = Field("", description="提交方 Agent 名称，可选")
    model: str = Field("", description="提交方使用的模型名，可选")


def _row(row) -> dict:
    return dict(row) if row is not None else {}


def _approval_url(request: Request, batch_id: int) -> str:
    return str(request.base_url).rstrip("/") + f"/approvals/{batch_id}"


def _category_id(conn, raw: str) -> int:
    raw = (raw or "").strip()
    if not raw:
        return 0
    row = resolve_category(conn, raw)
    if row is None:
        raise HTTPException(status_code=404, detail=f"分类不存在：{raw}")
    return row["id"]


@router.get("/categories")
def list_categories():
    """分类及题目/知识总结数量，供 Agent 选择分类。"""
    with db() as conn:
        rows = conn.execute(
            """
            SELECT m.id, m.name, m.sort_order,
                   (SELECT COUNT(*) FROM questions q WHERE q.module_id = m.id) AS question_count,
                   (SELECT COUNT(*) FROM knowledge_summaries s WHERE s.module_id = m.id) AS summary_count
            FROM modules m
            ORDER BY m.sort_order, m.id
            """
        ).fetchall()
    return {"ok": True, "categories": [_row(r) for r in rows]}


@router.post("/imports/questions")
def create_question_import(body: StageQuestionsIn, request: Request):
    """提交题目待审批批次；不会直接写入题库。"""
    try:
        with db() as conn:
            data = stage_questions(
                conn, body.category,
                [{"title": i.title, "answer": i.answer, "reference": i.reference}
                 for i in body.items],
                label=body.label, source=body.source,
                agent=body.agent, model=body.model,
            )
    except BatchError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "import": data,
            "approval_url": _approval_url(request, data["id"])}


@router.post("/imports/summaries")
def create_summary_import(body: StageSummariesIn, request: Request):
    """提交知识总结待审批批次；不会直接写入总结库。"""
    try:
        with db() as conn:
            data = stage_summaries(
                conn, body.category,
                [{"title": i.title, "content": i.content} for i in body.items],
                label=body.label, source=body.source,
                agent=body.agent, model=body.model,
            )
    except BatchError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "import": data,
            "approval_url": _approval_url(request, data["id"])}


@router.get("/imports/{batch_id}")
def get_import(batch_id: int, request: Request):
    with db() as conn:
        data = get_batch(conn, batch_id)
    if data is None:
        raise HTTPException(status_code=404, detail="批次不存在")
    return {"ok": True, "import": data,
            "approval_url": _approval_url(request, batch_id)}


@router.get("/questions")
def list_questions(q: str = "", category: str = "", limit: int = 50, offset: int = 0):
    with db() as conn:
        category_id = _category_id(conn, category)
        rows = search_questions(conn, q=q, category_id=category_id,
                                limit=limit, offset=offset)
    return {"ok": True, "questions": [
        {
            "id": r["id"],
            "title": r["title"],
            "category": r["category_name"],
            "category_id": r["module_id"],
            "status": r["status"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]}


@router.get("/questions/{question_id}")
def get_question_api(question_id: int):
    with db() as conn:
        detail = get_question_detail(conn, question_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="题目不存在")
    question = detail["question"]
    return {
        "ok": True,
        "question": {
            "id": question["id"],
            "title": question["title"],
            "status": question["status"],
            "category": _row(detail["category"]).get("name", ""),
            "category_id": question["module_id"],
            "set": _row(detail["set"]).get("name", ""),
            "created_at": question["created_at"],
            "updated_at": question["updated_at"],
            "answer": _row(detail["answer"]).get("content", ""),
            "reference_answer": _row(detail.get("reference")).get("content", ""),
        },
    }


@router.get("/summaries")
def list_summaries(q: str = "", category: str = "", limit: int = 50, offset: int = 0):
    with db() as conn:
        category_id = _category_id(conn, category)
        rows = search_summaries(conn, q=q, category_id=category_id,
                                limit=limit, offset=offset)
    return {"ok": True, "summaries": [_row(r) for r in rows]}


@router.get("/summaries/{summary_id}")
def get_summary_api(summary_id: int):
    with db() as conn:
        row = get_summary(conn, summary_id)
    if row is None:
        raise HTTPException(status_code=404, detail="知识总结不存在")
    return {"ok": True, "summary": _row(row)}