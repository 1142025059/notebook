"""MCP 工具定义。

写操作只有 stage_*：创建待审批批次。审批入库只发生在网页，MCP 没有 commit 工具。
"""
import os
from typing import Annotated

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from .client import NotebookAPIError, NotebookClient

MODEL_ENV = "NOTEBOOK_MCP_MODEL"
MAX_PROVENANCE = 80

mcp = MCPServer(
    "notebook",
    instructions=(
        "Notebook 的题目和知识总结入口。写操作只能调用 stage_questions 或 "
        "stage_summaries 创建待审批批次；调用后必须把返回的 approval_url 给用户，"
        "由用户在网页逐条审批入库。审批完成前不要声称内容已经加入题库。"
        "调用 stage_* 时请带上 model 参数（你当前使用的模型名，如 gpt-6.2-sol）；"
        "agent 留空会自动记录 MCP 握手里的客户端名称，填了则优先用你填的。"
    ),
)
client = NotebookClient()


class QuestionItem(BaseModel):
    title: str = Field(..., description="题干，支持 Markdown")
    answer: str = Field("", description="可选回答，支持 Markdown")
    reference: str = Field(
        "", description="可选参考答案（这道题该怎么答），支持 Markdown；入库时写成该题的参考答案")


class SummaryItem(BaseModel):
    title: str = Field(..., description="知识总结标题")
    content: str = Field(..., description="Markdown 正文")


def _one_line(value) -> str:
    """压成一行并截断：客户端名/模型名只是展示标签，不能让它把批次撑坏。"""
    return " ".join(str(value or "").split())[:MAX_PROVENANCE]


def _client_info(ctx: Context | None) -> tuple[str, str]:
    """MCP 握手里客户端自报的名字与版本；取不到就返回空串。"""
    if ctx is None:
        return "", ""
    try:
        params = ctx.session.client_params
    except (ValueError, AttributeError):
        return "", ""
    info = getattr(params, "client_info", None) if params is not None else None
    return (_one_line(getattr(info, "name", "")),
            _one_line(getattr(info, "version", "")))


def _provenance(ctx: Context | None, agent: str, model: str) -> tuple[str, str]:
    """提交方信息：工具参数优先，agent 回退到握手 clientInfo，model 回退到环境变量。

    模型名不在 MCP 协议里，客户端不主动传就只能记「未记录」；环境变量
    NOTEBOOK_MCP_MODEL 是给「固定用一个模型」的客户端兜底用的。
    """
    agent = _one_line(agent)
    model = _one_line(model)
    if not agent:
        name, version = _client_info(ctx)
        # 有些客户端把版本写进 name（codex/0.5.0），不重复追加
        agent = f"{name} {version}".strip() if version and version not in name else name
    if not model:
        model = _one_line(os.environ.get(MODEL_ENV, ""))
    return agent, model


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
        "提交题目到待审批批次，不会直接写入题库。items 每项是 "
        "{title, answer?, reference?}：answer 是用户自己的回答，reference 是参考答案"
        "（这道题该怎么答），两者都可省略。"
        "调用后必须把返回的 approval_url 展示给用户，等用户在网页审批；"
        "审批前不得声称题目已加入。model 请填你当前使用的模型名，方便网页显示来源。"
    ),
)
def stage_questions(
    category: str,
    items: list[QuestionItem],
    label: str = "",
    agent: Annotated[str, Field(description="提交方 Agent 名称（如 codex）；留空自动取 MCP 握手的客户端名")] = "",
    model: Annotated[str, Field(description="生成内容所用的模型名（如 gpt-6.2-sol）；留空则回退到 NOTEBOOK_MCP_MODEL 环境变量")] = "",
    ctx: Context = None,
) -> dict:
    agent, model = _provenance(ctx, agent, model)
    return _safe(
        client.stage_questions, category,
        [item.model_dump() for item in items], label, agent, model,
    )


@mcp.tool(
    description=(
        "提交知识总结（标题 + Markdown 正文）到待审批批次，不会直接写入总结库。"
        "items 每项是 {title, content}。调用后必须把 approval_url 给用户，等网页审批。"
        "model 请填你当前使用的模型名，方便网页显示来源。"
    ),
)
def stage_summaries(
    category: str,
    items: list[SummaryItem],
    label: str = "",
    agent: Annotated[str, Field(description="提交方 Agent 名称（如 codex）；留空自动取 MCP 握手的客户端名")] = "",
    model: Annotated[str, Field(description="生成内容所用的模型名（如 gpt-6.2-sol）；留空则回退到 NOTEBOOK_MCP_MODEL 环境变量")] = "",
    ctx: Context = None,
) -> dict:
    agent, model = _provenance(ctx, agent, model)
    return _safe(
        client.stage_summaries, category,
        [item.model_dump() for item in items], label, agent, model,
    )


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    return JSONResponse({"ok": True})