"""AI 评审：单次调用生成评分、评价、标准回答与核心思路。

模型先写标准回答（顺带给「记不住整段回答」的人一条 3-5 行的速记骨架），
再对照用户回答给出 0-5 分和评语；四个字段一次返回，前端流式展示生成过程。

原则：AI 调用花钱，只在用户显式点击「AI 填入」时触发。提示词在「AI 配置 →
AI 评审填入」页维护（存数据库，可多份、一份激活）。
"""

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from .llm import (AIError, ReasoningDelta, chat_messages, chat_messages_stream,
                  extract_json_object, load_active_prompt, resolve_configs)

# 核心思路是速记，不是第二份标准回答：超过这个字数就按行截断，只留骨架
CORE_IDEA_MAX_CHARS = 200

# 本轮评审的结构（strict 约束解码）：字段名、类型、必填都由 schema 保证，
# 不支持 response_format 的服务端由 llm 层自动摘掉参数、退回纯提示词约束，
# 解析层照旧兜底。
REVIEW_SCHEMA = {
    "title": "review",
    "type": "object",
    "additionalProperties": False,
    "required": ["standard_answer", "core_idea", "score", "comment"],
    "properties": {
        "standard_answer": {"type": "string", "description": "Markdown 格式的标准回答"},
        "core_idea": {
            "type": "string",
            "description": "标准回答的速记骨架，3-5 行；写不出时为空字符串",
        },
        "score": {"type": "integer", "description": "0-5 的整数评分"},
        "comment": {"type": "string", "description": "Markdown 格式的评价"},
    },
}


@dataclass
class ReviewResult:
    score: int  # 0-5，模型给出，人工可再改
    comment: str
    standard_answer: str
    core_idea: str = ""   # 速记骨架；模型没给或人工评审时为空
    provider: str = ""
    model: str = ""
    reasoning: str = ""   # 思考模式的思考过程；没开思考时为空，只用于折叠展示


def provider_of(base_url: str) -> str:
    """记入评审的提供方标识：取接口地址的域名。"""
    return urlsplit(base_url).hostname or ""


def load_prompt() -> str:
    return load_active_prompt("reviewer")


def _text(value) -> str:
    return str(value or "").strip()


def _normalize_core_idea(value) -> str:
    """把模型给的核心思路整理成「一行一个骨架句」的短文本。

    允许为空（用户自定义提示词没要求这个字段）：此时只退化成一个没有速记的
    评审，不影响其它字段。超长时按行截断而不是报错——宁可给一段稍长的骨架，
    也不要让整次评审白花一次调用；单行本身就超长的保留整行，截半句比超一点
    更难读。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    kept: list[str] = []
    used = 0
    for line in lines:
        cost = len(re.sub(r"\s+", "", line))
        if kept and used + cost > CORE_IDEA_MAX_CHARS:
            break
        kept.append(line)
        used += cost
    return "\n".join(kept)


def parse_review(raw: str, provider: str = "", model: str = "") -> ReviewResult:
    """解析模型的本轮完整回复（JSON 协议见 prompts/reviewer.md）。"""
    data = extract_json_object(raw)
    standard_answer = _text(data.get("standard_answer"))
    if not standard_answer:
        raise AIError("模型没有返回标准回答（standard_answer），请重试")
    try:
        score = int(round(float(data.get("score"))))
    except (TypeError, ValueError):
        raise AIError("模型没有返回 0-5 的整数评分，请重试")
    if not 0 <= score <= 5:
        raise AIError(f"模型返回的评分 {score} 不在 0-5 范围内，请重试")
    comment = _text(data.get("comment"))
    if not comment:
        raise AIError("模型没有返回评语（comment），请重试")
    return ReviewResult(
        score=score,
        comment=comment,
        standard_answer=standard_answer,
        core_idea=_normalize_core_idea(data.get("core_idea")),
        provider=provider,
        model=model,
    )


def build_messages(question_title: str, answer_content: str,
                   module_name: str) -> list[dict]:
    """评审上下文：题目 + 分类 + 待评审的回答，一次调用完成。"""
    return [
        {"role": "system", "content": load_prompt()},
        {
            "role": "user",
            "content": (
                "题目分类：" + (module_name or "未分类")
                + "\n\n题目：" + question_title
                + "\n\n用户的回答：\n" + answer_content
            ),
        },
    ]


def review_answer(question_title: str, answer_content: str, module_name: str = "",
                  cfgs=None) -> ReviewResult:
    """同步评审：单次调用，先写标准回答再打分。"""
    cfgs = cfgs or resolve_configs("reviewer")
    used: dict = {}
    raw = chat_messages(
        build_messages(question_title, answer_content, module_name),
        cfgs=cfgs,
        used_out=used,
        schema=REVIEW_SCHEMA,
        capability="reviewer",
    )
    return parse_review(raw, provider=provider_of(used.get("base_url", "")),
                        model=used.get("model", ""))


def stream_review(question_title: str, answer_content: str, module_name: str = "",
                  cfgs=None, thinking: bool = False):
    """流式评审：逐段外发模型输出的 JSON 文本，供 SSE 端点转发。

    thinking=True 时思考段作为 reasoning 事件单独外发，不计入正文，也不参与
    解析；思考内容随结果带回去落库，供页面折叠回看。
    """
    yield {"type": "status", "text": "正在生成标准回答并打分…"}
    cfgs = cfgs or resolve_configs("reviewer")
    used: dict = {}
    text = ""
    reasoning = ""
    for delta in chat_messages_stream(
        build_messages(question_title, answer_content, module_name),
        cfgs=cfgs,
        used_out=used,
        thinking=thinking,
        schema=REVIEW_SCHEMA,
        capability="reviewer",
    ):
        if isinstance(delta, ReasoningDelta):
            reasoning += delta
            yield {"type": "reasoning", "text": str(delta)}
            continue
        text += delta
        yield {"type": "delta", "text": delta}
    result = parse_review(
        text,
        provider=provider_of(used.get("base_url", "")),
        model=used.get("model", ""),
    )
    result.reasoning = reasoning.strip()
    yield {"type": "result", "result": result}
