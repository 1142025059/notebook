"""知识总结详情页「AI 问答」：以当前这篇总结的正文为上下文的多轮问答。

和「简历询问 AI」是同一套形态：独立能力（调用配置与提示词都在「AI 配置」
页单独维护）、每篇总结一条会话（qa_sessions.summary_id）、多轮对话全部
重放给模型。消息组装与截断复用 qa_chat.build_chat_messages，只把附加材料
换成这篇总结的正文（小标题「知识总结全文」），流式协议与漂移重试沿用
resume_quiz.stream_turn。

与知识问答的区别是沉淀行为：这里的问答只用于读懂这篇文章，模型被要求
把 question 恒置空，因此不会往题库里塞草稿。
"""

from .llm import load_active_prompt
from .qa_chat import build_chat_messages

CONTEXT_LABEL = "知识总结全文"


def load_prompt() -> str:
    return load_active_prompt("summary_ask")


def build_messages(history: list[dict], title: str, content: str,
                   budget_tokens: int = 0) -> list[dict]:
    """重建完整上下文：system(提示词 + 这篇总结的标题与全文) + 预算内的历史消息。

    标题单独给一行：正文里的 Markdown 标题不一定是文章名，模型需要知道
    自己正在讲哪一篇。
    """
    summary_text = f"《{title}》\n\n{content}" if title else content
    return build_chat_messages(load_prompt(), history, summary_text,
                               budget_tokens=budget_tokens,
                               context_label=CONTEXT_LABEL)
