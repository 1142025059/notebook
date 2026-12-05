"""知识问答：用户提问、AI 解答的多轮会话（复用简历面试的流式协议）。

交互：对话由用户主动开场（没有预置的招呼语消息，序列以 user 开头、严格
user/assistant 交替）；用户每发一条消息，服务端把「助手提示词 + 全部历史
消息」整体发给模型，以 SSE 流式回传：say 字段（回答正文，Markdown）经
SayExtractor 增量解出逐段下发，流结束后按约定 JSON 解析出 question——把
用户本轮的问题整理成干净题干，存为该会话下的问题草稿，沿用会话页的
编辑 / 删除 / 加入题库流。

上下文策略与简历面试一致：对话 API 无状态，每轮用 system(提示词) + 数据
库里的全部历史消息重建完整上下文——仅在超出 MAX_HISTORY_CHARS 时从最旧
开始截断兜底；会话可随时「重新开始」换主题，历史规模天然可控。

消息组装的共享实现在 build_chat_messages，简历页的「询问 AI」（resume_ask
能力）和知识总结详情页的「AI 问答」（summary_ask 能力）也用它，只换提示词
与附加的材料全文。协议解析、流式抽取、漂移重试 / 降级直接
复用 resume_quiz 的实现，不重复造。提示词在「AI 配置」页维护（存数据库，
可多份、一份激活）。
"""

from .context import estimate_tokens, fit_history, truncate_to_tokens, usable_budget
from .llm import load_active_prompt
from .resume_quiz import MAX_HISTORY_CHARS


def load_prompt() -> str:
    return load_active_prompt("qa_chat")


def build_chat_messages(prompt: str, history: list[dict], context_text: str = "",
                        budget_tokens: int = 0,
                        context_label: str = "简历全文") -> list[dict]:
    """组装多轮上下文（qa_chat / resume_ask / summary_ask 共用）：
    system(prompt，可附一段材料全文) + 预算内的历史消息。

    history 是 [{role, content}, ...]，按时间序、不含 system、user 开头。
    budget_tokens > 0 时按 token 预算截断：先保证提示词，材料过长截材料，
    再按剩余预算从最新往回保留历史；<=0 时退回旧的字符数截断。
    context_text 非空时以 context_label 为小标题附加到 system。
    """
    system = prompt
    if context_text:
        system += f"\n\n## {context_label}\n\n" + context_text
    if budget_tokens > 0:
        usable = usable_budget(budget_tokens)
        if estimate_tokens(system) > usable:
            room = max(0, usable - estimate_tokens(prompt) - 128)
            context_text = truncate_to_tokens(context_text, room)
            system = prompt + (
                f"\n\n## {context_label}\n\n" + context_text if context_text else ""
            )
        remaining = max(0, usable - estimate_tokens(system))
        return [{"role": "system", "content": system}] + fit_history(history, remaining)
    if sum(len(m["content"]) for m in history) <= MAX_HISTORY_CHARS:
        kept = list(history)
    else:
        budget = MAX_HISTORY_CHARS
        tail: list[dict] = []
        for msg in reversed(history):
            if len(msg["content"]) > budget:
                break
            budget -= len(msg["content"])
            tail.append(msg)
        kept = list(reversed(tail))
    return [{"role": "system", "content": system}] + kept


def build_messages(history: list[dict], context_text: str = "",
                   budget_tokens: int = 0) -> list[dict]:
    """用本能力的提示词组装上下文（普通知识问答不带材料全文）。"""
    return build_chat_messages(load_prompt(), history, context_text,
                               budget_tokens=budget_tokens)
