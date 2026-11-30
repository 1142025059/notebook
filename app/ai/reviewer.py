"""AI 评审智能体。

原则：AI 调用花钱，所以只在用户显式点击"AI 填入"时触发。
录入题目、保存作答等任何流程都不得自动调用 AI。

评审提示词在「AI 配置」页维护（存数据库，可多份、一份激活）：输出 JSON
协议、评分标准、评价和标准回答的要求都记录在提示词里，调整评审口径只需
要改提示词。

调用分两条路径，输出协议相同：
- review_answer 同步单次调用，无 JS 时的表单提交回调用；
- stream_review 流式调用，逐段外发模型增量，前端弹层实时展示，
  调用方累积完整文本后用 parse_review 解析，两条路径解析口径一致。
"""

from dataclasses import dataclass
from urllib.parse import urlsplit

from .llm import (AIError, chat, chat_messages_stream, extract_json_object,
                  load_active_prompt, resolve_configs)


@dataclass
class ReviewResult:
    score: int  # 0-5，评分标准见提示词
    comment: str  # 评价：回答得怎么样，有哪些关键错误、表达不当或缺漏
    standard_answer: str  # 标准回答：面试参考答案，答到要点即可
    provider: str = ""
    model: str = ""


def load_prompt() -> str:
    """读取评审智能体当前激活的提示词。"""
    return load_active_prompt("reviewer")


def _user_message(question_title: str, answer_content: str, module_name: str) -> str:
    return (
        "题目分类：" + (module_name or "未分类")
        + "\n\n题目：" + question_title
        + "\n\n用户的回答：\n" + answer_content
    )


def provider_of(base_url: str) -> str:
    """记入评审的提供方标识：取接口地址的域名。"""
    return urlsplit(base_url).hostname or ""


def parse_review(raw: str, provider: str = "", model: str = "") -> ReviewResult:
    """解析模型的完整回复（JSON 协议见 prompts/reviewer.md），不符合约定抛 AIError。"""
    data = extract_json_object(raw)
    try:
        score = int(round(float(data.get("score"))))
    except (TypeError, ValueError):
        raise AIError("模型没有返回 0-5 的整数评分，请重试")
    if not 0 <= score <= 5:
        raise AIError(f"模型返回的评分 {score} 不在 0-5 范围内，请重试")
    comment = str(data.get("comment", "")).strip()
    standard_answer = str(data.get("standard_answer", "")).strip()
    if not comment and not standard_answer:
        raise AIError("模型没有返回评价和标准回答，请重试")
    return ReviewResult(score=score, comment=comment, standard_answer=standard_answer,
                        provider=provider, model=model)


def review_answer(question_title: str, answer_content: str, module_name: str = "") -> ReviewResult:
    """同步版评审：按配置顺序逐条调用，返回实际成功那条的评审结果。

    能力未配置或全部配置调用失败抛 AIError；模型返回内容不符合协议
    （parse_review 失败）直接抛出，不再尝试下一条配置。
    """
    last_err: AIError | None = None
    for base, api_key, model in resolve_configs("reviewer"):
        try:
            raw = chat(load_prompt(), _user_message(question_title, answer_content, module_name),
                       cfgs=[(base, api_key, model)])
        except AIError as exc:
            last_err = exc
            continue
        return parse_review(raw, provider=provider_of(base), model=model)
    raise last_err or AIError("AI 评审调用失败")


def stream_review(question_title: str, answer_content: str, module_name: str = "",
                  cfgs=None, used_out: dict | None = None):
    """流式版评审：逐段 yield 模型增量文本，能力未配置或建连失败抛 AIError。

    调用方自行累积增量，收完后用 parse_review 解析并校验；used_out 写入
    实际成功的配置（base_url / model），用于记录评审来源。
    """
    yield from chat_messages_stream(
        [
            {"role": "system", "content": load_prompt()},
            {"role": "user", "content": _user_message(question_title, answer_content, module_name)},
        ],
        cfgs=cfgs,
        used_out=used_out,
    )
