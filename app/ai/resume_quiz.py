"""简历 AI 面试官：以多轮聊天的方式逐题提问（简历 AI 出题）。

交互：进入对话页先落库一条固定招呼语（GREETING，写死、不过模型）；
候选人每发一条消息，服务端把「面试官提示词 + 简历全文 + 全部历史消息」
整体发给模型，按约定的 JSON 解析出本轮要说的话（say）和提出的题目
（question）；题目存为该简历下的草稿，沿用简历页的编辑 / 删除 / 加入
题库流。

上下文策略：对话 API 无状态，每轮用 system(提示词+简历全文) + 数据库里
的全部历史消息重建完整上下文——简历是稳定的锚，本地单用户一场对话几十
轮、总上下文只有几 k token，全量带上比滑窗 / 摘要更可靠（不会忘掉问过
什么）；仅在超出 MAX_HISTORY_CHARS 时从最旧开始截断兜底。

模型看到的简历 = 上传时解析出的纯文本（resumes.content，PDF 用 pypdf
抽取、HTML 抽可见文本），不传原始文件：当前 OpenAI 兼容对话接口是纯文
本的，扫描件抽不出文本会在对话页直接拦截。

提示词维护在 app/prompts/resume_quiz.md，调整面试口径只需要改那个文件。
"""

from pathlib import Path

from .llm import AIError, chat_messages, extract_json_object

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "resume_quiz.md"

MAX_HISTORY_CHARS = 60_000  # 历史消息总长兜底上限，超出从最旧截断
MAX_USER_CHARS = 4000       # 单条候选人消息长度上限

# 进入对话页时固定落库的开场招呼语（写死，不经过模型）
GREETING = (
    "你好，我是今天负责你这场面试的面试官，已经仔细看过你的简历。"
    "接下来我会围绕简历里的经历、项目和技术点逐个提问，一次只问一个问题，"
    "考察真实的理解深度——回答尽量像真实面试一样，答不上来也可以直接说「跳过」。"
    "准备好了就回复「好的」，我们开始。"
)


def load_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def build_messages(resume_text: str, history: list[dict]) -> list[dict]:
    """重建完整上下文：system(提示词 + 简历全文) + 历史消息（含招呼语）。

    history 是 [{role, content}, ...]，按时间序、不含 system；超出总长
    上限时保住第一条（招呼语），从最新往回收其余消息。
    """
    system = load_prompt() + "\n\n## 简历全文\n\n" + resume_text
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


def next_turn(resume_text: str, history: list[dict],
              cfg: tuple[str, str, str]) -> dict:
    """进行一轮面试对话，返回 {"say", "question", "done"}。

    history 是含招呼语在内的全部历史消息，最后一条应是候选人刚发的消息；
    模型不按协议返回时抛 AIError。
    """
    # 对话场景把 temperature 稍微调高，口吻更自然；协议约束靠提示词保证
    raw = chat_messages(build_messages(resume_text, history), cfg, temperature=0.4)
    data = extract_json_object(raw)
    say = str(data.get("say", "")).strip()
    question = str(data.get("question", "")).strip()
    done = bool(data.get("done", False))
    if not say and not question:
        raise AIError("模型这轮没有返回有效内容，请重试一次")
    if not say:
        say = question  # 只有题干没有 say 时，题干就是本轮要说的话
    return {"say": say[:2000], "question": question[:2000], "done": done}
