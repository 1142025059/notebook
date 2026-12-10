"""AI 参考答案辩论：用户对参考答案提问或质疑，AI 判定该怎么回应。

三种结论（verdict）与评审辩论同构：
- explain：用户只是没看懂 → 只解释，不动参考答案；
- accept ：质疑成立 → 同意用户，并给出改写后的完整参考答案（落库覆盖）；
- reject ：质疑不成立 → 不动参考答案，说明理由。

只有 accept 会改内容，而且改写内容必须非空；模型说 accept 却没给出答案时抛
AIError，这一轮整体作废、不落库，宁可让用户重试一次，也不写进一份空答案。

提示词在「AI 配置 → AI 参考答案辩论」页维护（存数据库，可多份、一份激活）。
思考模式按轮开关：开启后请求带 enable_thinking，思考段以 reasoning 事件单独
外发并随记录落库，只做折叠展示，不参与结论解析。
"""

import json
from dataclasses import dataclass

from .llm import (AIError, ReasoningDelta, chat_messages_stream, extract_json_object,
                  load_active_prompt)
from .resume_quiz import _strip_think
from .review_debate import (VERDICTS, VERDICT_LABELS, ReplyExtractor,  # noqa: F401
                            _normalize_verdict, _text)

MAX_USER_CHARS = 4000
MAX_HISTORY_CHARS = 40_000


def debate_schema() -> dict:
    """一轮辩论的回复结构（strict 约束解码）。

    与评审辩论的差别只在第三项：accept 时返回的是**整份**参考答案字符串，
    explain / reject 时为 null；没有分数、没有评价字段。
    """
    return {
        "title": "reference_debate_turn",
        "type": "object",
        "additionalProperties": False,
        "required": ["verdict", "reply", "reference_answer"],
        "properties": {
            "verdict": {"type": "string", "enum": list(VERDICTS)},
            "reply": {"type": "string", "description": "直接展示给用户的回应，Markdown"},
            "reference_answer": {
                "description": "accept 时给出改写后的完整参考答案；explain / reject 时为 null",
                "anyOf": [{"type": "null"}, {"type": "string"}],
            },
        },
    }


def load_prompt() -> str:
    return load_active_prompt("reference_answer_debate")


@dataclass
class DebateResult:
    verdict: str                      # explain / accept / reject
    reply: str
    content: str = ""                 # 仅 accept 有值：改写后的完整参考答案
    model: str = ""
    reasoning: str = ""               # 思考模式的思考过程；没开思考时为空

    @property
    def changed(self) -> bool:
        return self.verdict == "accept"


def _reference_context(content: str) -> str:
    return json.dumps({"reference_answer": content or ""}, ensure_ascii=False, indent=2)


def build_messages(question_title: str, category_name: str, answer_content: str,
                   reference_content: str, history: list[dict],
                   user_message: str) -> list[dict]:
    """组装一轮辩论的完整上下文。

    背景（题目 / 用户回答 / 当前参考答案）放在第一条 user 消息里，之后是历史
    辩论（严格 user/assistant 交替），最后是用户本轮发言。参考答案每轮都取库里
    最新的一份——上一轮被接受修改过，这轮看到的就已是改写后的内容。
    """
    context = (
        "【题目分类】" + (category_name or "未分类")
        + "\n\n【题目】\n" + question_title
        + "\n\n【用户回答】\n" + (answer_content or "（用户还没有写回答）")
        + "\n\n【当前参考答案】\n" + _reference_context(reference_content)
    )
    kept: list[dict] = []
    budget = MAX_HISTORY_CHARS
    for msg in reversed(history):
        content = msg.get("content") or ""
        verdict = _text(msg.get("verdict"))
        if verdict:
            content += f"\n\n（本轮结论：{VERDICT_LABELS.get(verdict, verdict)}）"
        if len(content) > budget:
            break
        budget -= len(content)
        kept.append({"role": msg["role"], "content": content})
    kept.reverse()
    return (
        [{"role": "system", "content": load_prompt()},
         {"role": "user", "content": context}]
        + kept
        + [{"role": "user", "content": user_message}]
    )


def parse_reply(raw: str) -> DebateResult:
    """解析模型本轮回复；协议不对或改写内容为空时抛 AIError。"""
    data = extract_json_object(_strip_think(raw))
    reply = _text(data.get("reply"))
    if not reply:
        raise AIError("模型没有返回回应内容，请重试")
    verdict = _normalize_verdict(data.get("verdict"))
    if verdict != "accept":
        return DebateResult(verdict=verdict, reply=reply)
    content = _text(data.get("reference_answer"))
    if not content:
        raise AIError("模型判定质疑成立，但没有给出修改后的参考答案，请重试")
    return DebateResult(verdict="accept", reply=reply, content=content)


def stream_turn(messages: list[dict], cfgs: list[tuple[str, str, str]],
                thinking: bool = False, attempts: int = 2):
    """流式完成一轮辩论（生成器）：yield {"type": ..., "text": ...}，return DebateResult。

    结构与 review_debate.stream_turn 相同：模型偶尔漂移成纯文本，界面上什么都没
    下发过时干净重试一次；已下发过增量或思考段就直接报错，不做半吊子降级。
    """
    used: dict = {}
    last_err: AIError | None = None
    schema = debate_schema()
    for attempt in range(1, attempts + 1):
        extractor = ReplyExtractor()
        chunks: list[str] = []
        thoughts: list[str] = []
        streamed = False
        used = {}
        for delta in chat_messages_stream(messages, cfgs, used_out=used,
                                          thinking=thinking, schema=schema,
                                          capability="reference_answer_debate"):
            if isinstance(delta, ReasoningDelta):
                if thinking:
                    thoughts.append(str(delta))
                    yield {"type": "reasoning", "text": str(delta)}
                continue
            chunks.append(delta)
            text = extractor.feed(delta)
            if text:
                streamed = True
                yield {"type": "delta", "text": text}
        try:
            result = parse_reply("".join(chunks))
        except AIError as exc:
            last_err = exc
            if streamed or thoughts or attempt == attempts:
                raise
            continue
        result.model = used.get("model", "")
        result.reasoning = "".join(thoughts).strip()
        return result
    raise last_err or AIError("模型没有返回有效回复，请重试")
