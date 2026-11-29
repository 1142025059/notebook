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

协议解析、流式抽取、漂移重试 / 降级直接复用 resume_quiz 的实现，不重复造。
提示词维护在 app/prompts/qa_chat.md，调整回答口径只需要改那个文件。
"""

from pathlib import Path

from .resume_quiz import MAX_HISTORY_CHARS

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "qa_chat.md"


def load_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def build_messages(history: list[dict], resume_text: str = "") -> list[dict]:
    """重建完整上下文：system(提示词，可附简历全文) + 历史消息。

    history 是 [{role, content}, ...]，按时间序、不含 system、user 开头；
    超出总长上限时从最新往回收，放得下才保留，与 resume_quiz 的截断策略
    一致。resume_text 非空时附加到 system——简历页的「询问 AI」会话以
    简历为上下文，普通知识问答会话不带。
    """
    system = load_prompt()
    if resume_text:
        system += "\n\n## 简历全文\n\n" + resume_text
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
