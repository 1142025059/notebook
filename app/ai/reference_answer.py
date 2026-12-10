"""AI 参考答案：只按题目写一份完整、可背的标准答案。

和 AI 评审是两件事：评审是「拿你的回答去对照、打分」，参考答案是「这题该怎么答」，
不需要用户先写回答，也不产出分数。所以这里只调用一次模型，输出一份 Markdown 正文。

原则：AI 调用花钱，只在用户显式点击「生成参考答案」时触发。提示词在
「AI 配置 → AI 参考答案」页维护（存数据库，可多份、一份激活）。
"""

from dataclasses import dataclass
from urllib.parse import urlsplit

from .llm import (AIError, ReasoningDelta, chat_messages, chat_messages_stream,
                  extract_json_object, load_active_prompt, resolve_configs)

# 本轮生成的结构（strict 约束解码）；不支持 response_format 的服务端由 llm 层
# 自动摘掉参数、退回纯提示词约束，解析层照旧兜底。
REFERENCE_SCHEMA = {
    "title": "reference_answer",
    "type": "object",
    "additionalProperties": False,
    "required": ["reference_answer"],
    "properties": {
        "reference_answer": {"type": "string", "description": "Markdown 格式的参考答案"},
    },
}


@dataclass
class ReferenceResult:
    content: str
    provider: str = ""
    model: str = ""
    reasoning: str = ""   # 思考模式的思考过程；没开思考时为空，只用于折叠展示


def provider_of(base_url: str) -> str:
    """记入参考答案的提供方标识：取接口地址的域名。"""
    return urlsplit(base_url).hostname or ""


def load_prompt() -> str:
    return load_active_prompt("reference_answer")


def _text(value) -> str:
    return str(value or "").strip()


def parse_reference(raw: str, provider: str = "", model: str = "") -> ReferenceResult:
    """解析模型的本轮完整回复（JSON 协议见 prompts/reference_answer.md）。"""
    data = extract_json_object(raw)
    content = _text(data.get("reference_answer"))
    if not content:
        raise AIError("模型没有返回参考答案内容，请重试")
    return ReferenceResult(content=content, provider=provider, model=model)


def build_messages(question_title: str, module_name: str) -> list[dict]:
    """生成上下文：只给题目和分类，不给用户回答——参考答案不该被用户的表述带偏。"""
    return [
        {"role": "system", "content": load_prompt()},
        {
            "role": "user",
            "content": (
                "题目分类：" + (module_name or "未分类")
                + "\n\n题目：\n" + question_title
            ),
        },
    ]


def generate_reference(question_title: str, module_name: str = "",
                       cfgs=None) -> ReferenceResult:
    """同步生成：单次调用，返回整份参考答案。"""
    cfgs = cfgs or resolve_configs("reference_answer")
    used: dict = {}
    raw = chat_messages(
        build_messages(question_title, module_name),
        cfgs=cfgs,
        used_out=used,
        schema=REFERENCE_SCHEMA,
        capability="reference_answer",
    )
    return parse_reference(raw, provider=provider_of(used.get("base_url", "")),
                           model=used.get("model", ""))


def stream_reference(question_title: str, module_name: str = "", cfgs=None,
                     thinking: bool = False):
    """流式生成：逐段外发模型输出的 JSON 文本，供 SSE 端点转发。

    thinking=True 时思考段作为 reasoning 事件单独外发，不计入正文，也不参与
    解析；思考内容随结果带回去落库，供页面折叠回看。
    """
    yield {"type": "status", "text": "正在写参考答案…"}
    cfgs = cfgs or resolve_configs("reference_answer")
    used: dict = {}
    text = ""
    reasoning = ""
    for delta in chat_messages_stream(
        build_messages(question_title, module_name),
        cfgs=cfgs,
        used_out=used,
        thinking=thinking,
        schema=REFERENCE_SCHEMA,
        capability="reference_answer",
    ):
        if isinstance(delta, ReasoningDelta):
            reasoning += delta
            yield {"type": "reasoning", "text": str(delta)}
            continue
        text += delta
        yield {"type": "delta", "text": delta}
    result = parse_reference(
        text,
        provider=provider_of(used.get("base_url", "")),
        model=used.get("model", ""),
    )
    result.reasoning = reasoning.strip()
    yield {"type": "result", "result": result}
