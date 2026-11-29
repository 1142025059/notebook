"""简历页「询问 AI」：以某份简历全文为上下文的多轮问答（独立能力）。

此前与知识问答（qa_chat）共用能力配置和提示词，现拆分为独立的 resume_ask
能力：调用配置（接口地址 / API Key / 模型）在「AI 配置」页单独设置，提示
词维护在 app/prompts/resume_ask.md，调整回答口径只需要改那个文件。

消息组装与截断策略和 qa_chat 共用同一实现（build_chat_messages）；流式
协议、解析、漂移重试 / 降级复用 resume_quiz 的实现，本模块只提供提示词
与消息组装。
"""

from pathlib import Path

from .qa_chat import build_chat_messages

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "resume_ask.md"


def load_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def build_messages(history: list[dict], resume_text: str) -> list[dict]:
    """重建完整上下文：system(resume_ask 提示词 + 简历全文) + 历史消息。"""
    return build_chat_messages(load_prompt(), history, resume_text)
