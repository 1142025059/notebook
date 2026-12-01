"""MCP 工具定义。

写操作只有 stage_*：创建待审批批次。审批入库只发生在网页，MCP 没有 commit 工具。
"""
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from .client import NotebookAPIError, NotebookClient

mcp = MCPServer(
    "notebook",
    instructions=(
        "Notebook 的题目和知识总结入口。写操作只能调用 stage_questions 或 "
        "stage_summaries 创建待审批批次；调用后必须把返回的 approval_url 给用户，"
        "由用户在网页逐条审批入库。审批完成前不要声称内容已经加入题库。"
    ),
)
client = NotebookClient()


class QuestionItem(BaseModel):
    title: str = Field(..., description="题干，支持 Markdown")
    answer: str = Field("", description="可选回答，支持 Markdown")


class SummaryItem(BaseModel):
    title: str = Field(..., description="知识总结标题")
    content: str = Field(..., description="Markdown 正文")


def _safe(fn, *args, **kwargs) -> dict:
    try:
        return fn(*args, **kwargs)
    except NotebookAPIError as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool(
    description="列出题库分类，以及每个分类下已有题目和知识总结数量。提交前先用这个选分类。",
    annotations=ToolAnnotations(read_only_hint=True),
)
def list_categories() -> dict:
    return _safe(client.categories)


@mcp.tool(
    description=(
        "提交题目到待审批批次，不会直接写入题库。items 每项是 {title, answer?}。"
        "调用后必须把返回的 approval_url 展示给用户，等用户在网页审批；"
        "审批前不得声称题目已加入。"
    ),
)
def stage_questions(category: str, items: list[QuestionItem], label: str = "") -> dict:
    return _safe(
        client.stage_questions, category,
        [item.model_dump() for item in items], label,
    )


@mcp.tool(
    description=(
        "提交知识总结（标题 + Markdown 正文）到待审批批次，不会直接写入总结库。"
        "items 每项是 {title, content}。调用后必须把 approval_url 给用户，等网页审批。"
    ),
)
def stage_summaries(category: str, items: list[SummaryItem], label: str = "") -> dict:
    return _safe(
        client.stage_summaries, category,
        [item.model_dump() for item in items], label,
    )


@mcp.tool(
    description="查看待审批批次的状态和条目计数；只有网页审批通过后内容才会真正入库。",
    annotations=ToolAnnotations(read_only_hint=True),
)
def get_import_status(import_id: int) -> dict:
    return _safe(client.import_status, import_id)


@mcp.tool(
    description="按题干关键词搜索已有题目；需要确认是否已收录时使用。",
    annotations=ToolAnnotations(read_only_hint=True),
)
def search_questions(query: str = "", category: str = "", limit: int = 20) -> dict:
    return _safe(client.search_questions, query, category, limit)


@mcp.tool(
    description="读取一道题目的详情和已有回答。",
    annotations=ToolAnnotations(read_only_hint=True),
)
def get_question(question_id: int) -> dict:
    return _safe(client.get_question, question_id)


@mcp.tool(
    description="按标题/正文关键词搜索已有知识总结；需要确认是否已收录时使用。",
    annotations=ToolAnnotations(read_only_hint=True),
)
def search_summaries(query: str = "", category: str = "", limit: int = 20) -> dict:
    return _safe(client.search_summaries, query, category, limit)


@mcp.tool(
    description="读取一篇知识总结的完整正文。",
    annotations=ToolAnnotations(read_only_hint=True),
)
def get_summary(summary_id: int) -> dict:
    return _safe(client.get_summary, summary_id)


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    return JSONResponse({"ok": True})