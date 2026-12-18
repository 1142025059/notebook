"""简历 AI 面试官：以多轮聊天的方式逐题提问（简历 AI 出题）。

交互：对话由候选人主动开场（没有预置的招呼语消息，序列以 user 开头、
严格 user/assistant 交替）；候选人每发一条消息，服务端把「面试官提示词
+ 简历全文 + 全部历史消息」整体发给模型，以 SSE 流式回传：say 字段的内
容经 SayExtractor 增量解出逐段下发，流结束后按约定 JSON 解析出题目
（question）存为该简历下的草稿，沿用简历页的编辑 / 删除 / 加入题库流。

上下文策略：对话 API 无状态，每轮用 system(提示词+简历全文) + 数据库里
的全部历史消息重建完整上下文——简历是稳定的锚，本地单用户一场对话几十
轮、总上下文只有几 k token，全量带上比滑窗 / 摘要更可靠（不会忘掉问过
什么）；超出上下文预算时先截简历、再从最旧开始丢弃历史消息。

模型看到的简历 = 上传时解析出的纯文本（resumes.content，PDF 用 pypdf
抽取、HTML 抽可见文本），不传原始文件：当前 OpenAI 兼容对话接口是纯文
本的，扫描件抽不出文本会在对话页直接拦截。

提示词在「AI 配置」页维护（存数据库，可多份、一份激活）。
"""

import re

from .context import estimate_tokens, fit_history, truncate_to_tokens, usable_budget
from .llm import (AIError, ReasoningDelta, chat_messages_stream, extract_json_object,
                  load_active_prompt)

MAX_HISTORY_CHARS = 60_000  # 历史消息总长兜底上限，超出从最旧截断
MAX_USER_CHARS = 4000       # 单条候选人消息长度上限
# 只限制「沉淀成题库草稿的题干」长度；回答正文（say）绝不截断——知识问答 /
# 总结问答复用本模块的 stream_turn，长回答超过 2000 字很常见，截断会导致
# 流式时显示完整、done 收尾时被截短的正文覆盖（尾部凭空消失）。
MAX_QUESTION_CHARS = 2000

# 本轮回复的结构（strict 约束解码）：字段名、类型、必填都由 schema 保证，模型
# 不可能再自编字段（裸提示词时确实出现过把 say 写成 answer 的情况）。不支持
# response_format 的服务端会在 llm 层自动退回纯提示词约束，SayExtractor 与
# 宽容解析照旧兜底，所以这里不需要判断服务端能力。
TURN_SCHEMA = {
    "title": "qa_turn",
    "type": "object",
    "properties": {
        "say": {
            "type": "string",
            "description": "本轮给用户的回答正文，Markdown 文本",
        },
        "question": {
            "type": "string",
            "description": "把用户本轮的问题整理成的题库题干问句；没有值得沉淀的问题时为空字符串",
        },
        "done": {
            "type": "boolean",
            "description": "面试是否结束；知识问答与简历询问场景恒为 false",
        },
    },
    "required": ["say", "question", "done"],
    "additionalProperties": False,
}


def load_prompt() -> str:
    return load_active_prompt("resume_quiz")


def build_messages(resume_text: str, history: list[dict],
                   budget_tokens: int = 0) -> list[dict]:
    """重建完整上下文：system(提示词 + 简历全文) + 预算内的历史消息。

    budget_tokens > 0 时按 token 预算截断：先保证提示词，简历过长截简历，
    再按剩余预算从最新往回保留历史；<=0 时退回旧的字符数截断。
    history 是 [{role, content}, ...]，按时间序、不含 system、user 开头。
    """
    prompt = load_prompt()
    system = prompt + "\n\n## 简历全文\n\n" + resume_text
    if budget_tokens > 0:
        usable = usable_budget(budget_tokens)
        if estimate_tokens(system) > usable:
            room = max(0, usable - estimate_tokens(prompt) - 128)
            resume_text = truncate_to_tokens(resume_text, room)
            system = prompt + "\n\n## 简历全文\n\n" + resume_text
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


def parse_reply(raw: str) -> dict:
    """把模型的本轮完整回复解析成 {"say", "question", "done"}。

    不按协议返回时抛 AIError。say 为空时用题干顶替，保证气泡不空。
    """
    data = extract_json_object(_strip_think(raw))
    say = str(data.get("say", "")).strip()
    question = str(data.get("question", "")).strip()
    done_raw = data.get("done", False)
    done = done_raw is True or str(done_raw).strip().lower() in ("true", "1", "yes")
    if not say and not question:
        raise AIError("模型这轮没有返回有效内容，请重试一次")
    if not say:
        say = question  # 只有题干没有 say 时，题干就是本轮要说的话
    return {"say": say, "question": question[:MAX_QUESTION_CHARS], "done": done}


_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)


def _strip_think(text: str) -> str:
    """去掉思考模型偶发混进 content 的 <think> 段落（含未闭合的尾部）。"""
    text = _THINK_RE.sub("", text)
    open_idx = text.lower().rfind("<think>")
    if open_idx != -1:
        text = text[:open_idx]
    return text


_JSON_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f",
                 '"': '"', "\\": "\\", "/": "/"}


def _decode_json_string_body(body: str) -> str:
    """解码 JSON 字符串引号内的内容（不含外围引号）。

    用于流式展示：转义序列被截断在半路（如 \\u 只到了两位）时，先把已
    解出的部分返回，剩余部分等下一段数据补齐后自然接上。
    """
    out: list[str] = []
    i = 0
    while i < len(body):
        c = body[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        if i + 1 >= len(body):
            break  # 反斜杠悬在末尾，等下一段
        n = body[i + 1]
        if n == "u":
            if i + 6 > len(body):
                break  # \\uXXXX 不完整，等下一段
            try:
                out.append(chr(int(body[i + 2:i + 6], 16)))
            except ValueError:
                out.append(body[i:i + 6])
            i += 6
            continue
        out.append(_JSON_ESCAPES.get(n, n))
        i += 2
    return "".join(out)


class SayExtractor:
    """从流式返回的协议 JSON 里增量抽取 say 字段的解码文本。

    每喂一段新到的原始文本就整体重扫一遍缓冲，返回相较上次新解出的
    say 增量（天然无重复、无乱序）；say 闭合后不再产出。完整回复的
    权威解析仍由 parse_reply 负责，这里只为流式展示服务。
    """

    _KEY = '"say"'

    def __init__(self) -> None:
        self.raw = ""
        self.emitted = 0
        self.closed = False
        self._text = ""

    def feed(self, chunk: str) -> str:
        if self.closed:
            return ""
        self.raw += chunk
        key = self.raw.find(self._KEY)
        if key == -1:
            return ""
        i = key + len(self._KEY)
        while i < len(self.raw) and self.raw[i] in " \t\r\n:":
            i += 1
        if i >= len(self.raw):
            return ""
        if self.raw[i] != '"':
            self.closed = True  # say 的值不是字符串，协议跑偏，放弃流式展示
            return ""
        i += 1  # 越过开引号
        j = i
        closed = False
        while j < len(self.raw):
            c = self.raw[j]
            if c == "\\":
                j += 2  # 转义对整体跳过（悬在末尾时越界切片由下一步兜住）
                continue
            if c == '"':
                closed = True
                break
            j += 1
        self._text = _decode_json_string_body(self.raw[i:j])
        self.closed = closed
        delta = self._text[self.emitted:]
        self.emitted = len(self._text)
        return delta

    def snapshot(self) -> str:
        """当前已解出的 say 文本（未闭合时为可得部分），降级时用作回复。"""
        return self._text


def stream_turn(messages: list[dict], cfgs: list[tuple[str, str, str]], attempts: int = 2,
                temperature: float = 0.2, thinking: bool = False,
                capability: str = "resume_quiz"):
    """流式完成一轮对话（生成器）：yield (kind, 文本)，return 回复字典。

    kind = "say"（回答正文）或 "reasoning"（思考过程，只有开了思考模式才有）。

    模型偶尔会漂移成纯文本回复——整段流里没有 JSON，say 一个字都解不出
    （界面停在「正在输入」，没有任何增量下发过），此时干净重试一次；仍
    漂移、或已下发过增量但 JSON 残缺时，把已解出的 say（或原文）降级为
    本轮回复，保证对话不中断、界面不再弹「没有返回预期 JSON」的错误。

    返回字典带 drifted 标记：True 表示本轮协议漂移走了降级路径（question
    大概率丢失），调用方可据此用用户原话兜底提取题目草稿；reasoning 是本轮
    思考过程全文，供调用方落库展示；model / base_url 是实际连上的那条配置，
    供本轮计费快照使用。

    temperature 由调用方按能力给：面试出题要提问路线多样化，调高采样
    温度；问答类保持低温求稳。capability 只用于用量流水的归属（知识问答 /
    简历询问 / 知识总结问答共用本函数，不传时按 resume_quiz 记）。
    """
    reply = None
    usage: dict = {}
    used: dict = {}
    reasoning_parts: list[str] = []
    for attempt in range(1, attempts + 1):
        extractor = SayExtractor()
        chunks: list[str] = []
        streamed = False
        usage = {}
        used = {}
        for delta in chat_messages_stream(messages, cfgs, temperature=temperature,
                                          usage_out=usage, used_out=used,
                                          schema=TURN_SCHEMA, thinking=thinking,
                                          capability=capability):
            if isinstance(delta, ReasoningDelta):
                # 思考段先流出来：已展示给用户的内容不能再撤回，所以也算「已下发」
                streamed = True
                reasoning_parts.append(delta)
                yield ("reasoning", str(delta))
                continue
            chunks.append(delta)
            text = extractor.feed(delta)
            if text:
                streamed = True
                yield ("say", text)
        raw = "".join(chunks)
        try:
            reply = parse_reply(raw)
            break
        except AIError:
            # 只有没下发过任何增量时才能安全重试（界面上没有半截气泡）
            if streamed or attempt == attempts:
                break
    if reply is None:
        say = (extractor.snapshot() or _strip_think(raw)).strip()
        reply = {"say": say, "question": "", "done": False, "drifted": True}
    else:
        reply["drifted"] = False
    reply["usage"] = usage or None
    reply["reasoning"] = "".join(reasoning_parts)
    reply["model"] = used.get("model") or (cfgs[0][2] if cfgs else "")
    reply["base_url"] = used.get("base_url") or (cfgs[0][0] if cfgs else "")
    return reply
