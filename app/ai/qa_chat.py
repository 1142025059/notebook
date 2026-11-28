"""知识问答：用户提问、AI 解答的多轮会话（复用简历面试的流式协议）。

交互：进入会话页先落库一条固定招呼语（GREETING，写死、不过模型）；用户
每发一条消息，服务端把「助手提示词 + 全部历史消息」整体发给模型，以 SSE
流式回传：say 字段（回答正文，Markdown）经 SayExtractor 增量解出逐段下发，
流结束后按约定 JSON 解析出 question——把用户本轮的问题整理成干净题干，存为
该会话下的问题草稿，沿用会话页的编辑 / 删除 / 加入题库流。

上下文策略与简历面试一致：对话 API 无状态，每轮用 system(提示词) + 数据库
里的全部历史消息重建完整上下文——仅在超出 MAX_HISTORY_CHARS 时从最旧开始
截断兜底；会话可随时「重新开始」换主题，历史规模天然可控。

协议解析、流式抽取、漂移重试 / 降级直接复用 resume_quiz 的实现，不重复造。
提示词维护在 app/prompts/qa_chat.md，调整回答口径只需要改那个文件。
"""

from pathlib import Path

from .resume_quiz import MAX_HISTORY_CHARS

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "qa_chat.md"

# 进入会话页时固定落库的开场招呼语（写死，不经过模型）
GREETING = (
    "你好，我是这个会话里的答题助手，概念、原理、对比、实践都可以直接问，"
    "我会尽量把问题讲透。你提出的每个问题都会自动整理成题干，沉淀到本会话"
    "下方的「问题草稿」里，觉得有价值就可以编辑后加入题库复习。"
    "现在就问第一个问题吧。"
)

# 简历页「询问 AI」会话的开场招呼语：以该简历为上下文
ASK_GREETING = (
    "你好，我已经仔细读过这份简历。你可以针对简历里的任何经历、项目、技术点"
    "向我提问——深挖原理、预演可能的追问、检查表述都可以；讨论中出现的值得"
    "复习的知识性问题，我会整理成题干存到简历页的「面试题草稿」。直接问吧。"
)


def load_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def build_messages(history: list[dict], resume_text: str = "") -> list[dict]:
    """重建完整上下文：system(提示词，可附简历全文) + 历史消息（含招呼语）。

    history 是 [{role, content}, ...]，按时间序、不含 system；超出总长
    上限时保住第一条（招呼语），从最新往回收其余消息，与 resume_quiz
    的截断策略一致。resume_text 非空时附加到 system——简历页的「询问
    AI」会话以简历为上下文，普通知识问答会话不带。
    """
    system = load_prompt()
    if resume_text:
        system += "\n\n## 简历全文\n\n" + resume_text
    if sum(len(m["content"]) for m in history) <= MAX_HISTORY_CHARS:
        kept = list(history)
    else:
        kept = [history[0]] if history else []
        budget = MAX_HISTORY_CHARS - sum(len(m["content"]) for m in kept)
        tail: list[dict] = []
        for msg in reversed(history[1:]):
            if len(msg["content"]) > budget:
                break
            budget -= len(msg["content"])
            tail.append(msg)
        kept += list(reversed(tail))
    return [{"role": "system", "content": system}] + kept
