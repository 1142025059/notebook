"""简历页「询问 AI」：以某份简历全文为上下文的多轮问答（独立能力）。

此前与知识问答（qa_chat）共用能力配置和提示词，现拆分为独立的 resume_ask
能力：调用配置（接口地址 / API Key / 模型）在「AI 配置」页单独设置，提示
词也在「AI 配置」页维护（存数据库，可多份、一份激活）。

消息组装与截断策略和 qa_chat 共用同一实现（build_chat_messages）；流式
协议、解析、漂移重试 / 降级复用 resume_quiz 的实现，本模块只提供提示词
与消息组装。
"""

from .llm import load_active_prompt
from .qa_chat import build_chat_messages


def load_prompt() -> str:
    return load_active_prompt("resume_ask")


def build_messages(history: list[dict], resume_text: str,
                   budget_tokens: int = 0) -> list[dict]:
    """重建完整上下文：system(resume_ask 提示词 + 简历全文) + 预算内的历史消息。"""
    return build_chat_messages(load_prompt(), history, resume_text,
                               budget_tokens=budget_tokens)
