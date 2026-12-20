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


# ---------- 不召回：只带对话历史，不带文章与召回题目 ----------

NO_RECALL_NOTE = (
    "## 不召回模式说明（重要）\n\n"
    "本轮不进行任何新的检索：系统没有提供新的总结正文，也没有新的召回题目；"
    "你只能依据上面的对话历史回答，其中可能保留了之前检索模式召回过的题目与参考正文，可以据此作答。"
    "历史中没有提到的内容直接说明当前对话里没有相关信息，不要假装看过总结原文，也不要编造依据；"
    "如需要原文依据，可以提示用户切换「全文召回 / 向量召回 / BM25 关键词 / 混合召回」。"
)


def build_no_recall_messages(history: list[dict],
                             budget_tokens: int = 0) -> list[dict]:
    """不召回模式上下文：system(提示词 + 不召回说明) + 预算内的历史消息。

    单篇 / 分类 / 全局共用：不塞任何总结正文或召回题目，模型仅凭之前的对话上下文回答。
    """
    prompt = load_prompt() + "\n\n" + NO_RECALL_NOTE
    return build_chat_messages(prompt, history, "",
                               budget_tokens=budget_tokens)


# ---------- 分类 / 全局范围：提示词与上下文按范围整体拼装 ----------

SCOPE_CONTEXT_LABEL = "知识总结范围全文"
SCOPE_RAG_CONTEXT_LABEL = "知识总结范围全文（检索模式：仅召回以下题目，不是全文）"
SCOPE_RAG_NOTE_HEAD = (
    "## 检索模式说明（重要）\n\n"
    "本次不是全文模式：系统只提供了从当前知识总结范围中检索到的相关题目，"
    "不是范围内的全部内容。每道题目标明了来源总结；回答只依据下面提供的题目内容，"
    "并在依据某篇总结时注明《总结标题》。题目里没有直接讲到时，按上面的规则先说明"
    "「在当前范围内没有直接讲到」，再补充通用知识，不要假设你看到了其他总结或章节。"
)


def _scope_note(scope_label: str, count: int) -> str:
    return (
        "## 范围说明（重要）\n\n"
        f"你正在回答「{scope_label}」范围内共 {count} 篇知识总结的问题。"
        "下面提供了该范围内的总结全文；跨多篇回答时请注明依据来自哪篇总结（用《总结标题》）。"
        "如果材料里没有提到，请明确说明该范围内没有相关内容，再补充通用知识。"
        "若上下文超出预算被截断，请提醒用户改用检索策略（向量 / BM25 / 混合召回）。"
    )


def _scope_rag_note(scope_label: str, count: int) -> str:
    return (
        f"{SCOPE_RAG_NOTE_HEAD}\n\n"
        f"检索范围：{scope_label}；本次共召回 {count} 道最相关的题目（TOP{count}）。"
    )


def _summary_source(row) -> str:
    if isinstance(row, dict):
        return row.get("category_name") or ""
    try:
        return row["category_name"] or ""
    except Exception:  # noqa: BLE001
        return ""


def build_scope_messages(history: list[dict], scope_label: str, summaries,
                         budget_tokens: int = 0) -> list[dict]:
    """分类 / 全局的全文模式上下文：范围内全部总结标题 + 正文。"""
    sections = []
    for row in summaries or []:
        if isinstance(row, dict):
            title = row.get("title") or ""
            content = row.get("content") or ""
        else:
            title = row["title"] or ""
            content = row["content"] or ""
        head = f"## 《{title}》" if title else "## （未命名总结）"
        category = _summary_source(row)
        if category:
            head += f"（分类：{category}）"
        sections.append(head + "\n\n" + content)
    context_text = "\n\n---\n\n".join(sections)
    prompt = load_prompt() + "\n\n" + _scope_note(scope_label, len(sections))
    return build_chat_messages(prompt, history, context_text,
                               budget_tokens=budget_tokens,
                               context_label=SCOPE_CONTEXT_LABEL)


def build_scope_rag_messages(history: list[dict], scope_label: str, units,
                             budget_tokens: int = 0) -> list[dict]:
    """分类 / 全局的 RAG 模式上下文：每道题标明来源总结，避免跨篇混淆。"""
    if isinstance(units, dict):
        units = [units]
    units = [u for u in (units or []) if isinstance(u, dict)]
    blocks = []
    for i, unit in enumerate(units, 1):
        heading = unit.get("title") or ""
        section = unit.get("section") or ""
        source = unit.get("summary_title") or ""
        content = unit.get("content") or ""
        label = f"{section} > {heading}" if section else heading
        if source:
            label = f"《{source}》{label}"
        block = f"### 题目 {i}：{label}\n\n{content}" if content else f"### 题目 {i}：{label}"
        blocks.append(block)
    body = "\n\n".join(blocks)
    context_text = f"检索范围：{scope_label}\n\n{body}" if scope_label else body
    prompt = load_prompt() + "\n\n" + _scope_rag_note(scope_label, len(units))
    return build_chat_messages(prompt, history, context_text,
                               budget_tokens=budget_tokens,
                               context_label=SCOPE_RAG_CONTEXT_LABEL)
