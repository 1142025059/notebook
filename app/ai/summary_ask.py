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
RAG_CONTEXT_LABEL = "知识总结全文（检索模式：仅召回以下题目，不是全文）"
RAG_NOTE_HEAD = (
    "## 检索模式说明（重要）\n\n"
    "本次不是全文模式：系统只提供了从这篇文章中检索到的相关题目，"
    "不是整篇文章。回答只依据下面提供的题目内容；题目里没有直接讲到时，按上面的规则先说明"
    "「这篇里没有直接讲」，再补充通用知识，不要假设你看到了文章的其他章节。"
)


def _rag_note(count: int) -> str:
    return (f"{RAG_NOTE_HEAD}\n\n本次共召回 {count} 道最相关的题目（TOP{count}）。")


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


def build_rag_messages(history: list[dict], title: str, units,
                       budget_tokens: int = 0) -> list[dict]:
    """RAG 模式上下文：system(提示词 + 检索模式说明 + 召回的 TOP-K 题目) + 历史消息。

    units 是 summary_rag.retrieve_top 返回的题目列表（每项含 title / section /
    content）；兼容旧调用传入单个 dict。只把召回的题目放进上下文，而不是整篇正文；
    提示词后追加检索模式说明，避免模型误以为自己看到了全文。
    """
    if isinstance(units, dict):
        units = [units]
    units = [u for u in (units or []) if isinstance(u, dict)]
    blocks = []
    for i, unit in enumerate(units, 1):
        heading = unit.get("title") or ""
        section = unit.get("section") or ""
        content = unit.get("content") or ""
        label = f"{section} > {heading}" if section else heading
        block = f"### 题目 {i}：{label}\n\n{content}" if content else f"### 题目 {i}：{label}"
        blocks.append(block)
    body = "\n\n".join(blocks)
    context_text = f"《{title}》\n\n{body}" if title else body
    prompt = load_prompt() + "\n\n" + _rag_note(len(units))
    return build_chat_messages(prompt, history, context_text,
                               budget_tokens=budget_tokens,
                               context_label=RAG_CONTEXT_LABEL)
