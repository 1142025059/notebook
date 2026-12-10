"""AI 评审辩论：用户对已有评审提问或质疑，AI 判定该怎么回应。

三种结论（verdict）：
- explain：用户只是没看懂 → 只解释，不动评审；
- accept ：质疑成立 → 同意用户，并给出修改后的完整评审（落库覆盖）；
- reject ：质疑不成立 → 不动评审，说明理由。

只有 accept 会改评审，而且改之前必须过一遍和人工保存同一套校验（分数 0-5、
评价非空）。模型说 accept 但修订内容不合法时抛 AIError，这一轮整体作废、
不落库，宁可让用户重试一次，也不把一份没校验过的评审写进去。

提示词在「AI 配置 → AI 评审辩论」页维护（存数据库，可多份、一份激活）。

思考模式按轮开关：开启后请求带 enable_thinking，思考段以 reasoning 事件单独
外发并随记录落库，只做折叠展示，不参与结论解析。
"""

import json
from dataclasses import dataclass

from .llm import (AIError, ReasoningDelta, chat_messages_stream, extract_json_object,
                  load_active_prompt)
from .resume_quiz import SayExtractor, _strip_think
from .reviewer import _text

VERDICTS = ("explain", "accept", "reject")
VERDICT_LABELS = {
    "explain": "解释",
    "accept": "质疑成立",
    "reject": "质疑不成立",
}
MAX_USER_CHARS = 4000
MAX_HISTORY_CHARS = 40_000   # 历史辩论总长兜底，超出从最旧截断


def debate_schema() -> dict:
    """一轮辩论的回复结构（strict 约束解码）。

    辩论是全 JSON 协议：只靠提示词时模型会漂移成纯文本（reply 一个字都解不出，
    整轮白跑）。这里把 verdict 收成枚举，review 允许 null（explain / reject
    不改评审）。
    """
    return {
        "title": "review_debate_turn",
        "type": "object",
        "additionalProperties": False,
        "required": ["verdict", "reply", "review"],
        "properties": {
            "verdict": {"type": "string", "enum": list(VERDICTS)},
            "reply": {"type": "string", "description": "直接展示给用户的回应，Markdown"},
            "review": {
                "description": "accept 时给出修改后的完整评审；explain / reject 时为 null",
                "anyOf": [
                    {"type": "null"},
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["score", "comment", "standard_answer"],
                        "properties": {
                            "score": {"type": "integer", "description": "0-5 的整数评分"},
                            "comment": {"type": "string", "description": "修改后的完整评价"},
                            "standard_answer": {"type": "string", "description": "修改后的完整标准回答"},
                        },
                    },
                ],
            },
        },
    }


def load_prompt() -> str:
    return load_active_prompt("review_debate")


class ReplyExtractor(SayExtractor):
    """流式增量抽取 reply 字段（协议与 SayExtractor 相同，只换字段名）。"""

    _KEY = '"reply"'


@dataclass
class DebateResult:
    verdict: str                      # explain / accept / reject
    reply: str
    score: int | None = None          # 仅 accept 有值
    comment: str = ""
    standard_answer: str = ""
    core_idea: str = ""               # 速记骨架；accept 里模型没给就沿用原值
    model: str = ""
    reasoning: str = ""               # 思考模式的思考过程；没开思考时为空

    @property
    def changed(self) -> bool:
        return self.verdict == "accept"


def _normalize_verdict(value) -> str:
    text = _text(value).lower().replace(" ", "").replace("_", "-")
    aliases = {
        "explain": "explain", "clarify": "explain", "question": "explain",
        "解释": "explain", "疑问": "explain", "提问": "explain", "没看懂": "explain",
        "accept": "accept", "agree": "accept", "valid": "accept",
        "质疑成立": "accept", "成立": "accept", "同意": "accept", "采纳": "accept",
        "reject": "reject", "disagree": "reject", "invalid": "reject",
        "质疑不成立": "reject", "不成立": "reject", "拒绝": "reject", "维持": "reject",
    }
    verdict = aliases.get(text)
    if verdict is None:
        raise AIError(f"模型返回了无法识别的辩论结论：{value}")
    return verdict


def _review_context(review: dict) -> str:
    """当前评审的可读上下文：分数、评价、标准回答、核心思路。"""
    payload = {
        "score": review.get("score"),
        "comment": review.get("comment") or "",
        "standard_answer": review.get("standard_answer") or "",
    }
    if review.get("core_idea"):
        # 速记骨架也放进来：质疑标准回答时，模型该把它一起改，别留下对不上的旧骨架
        payload["core_idea"] = review["core_idea"]
    return json.dumps(payload, ensure_ascii=False, indent=2)


def build_messages(question_title: str, category_name: str, answer_content: str,
                   review: dict, history: list[dict], user_message: str) -> list[dict]:
    """组装一轮辩论的完整上下文。

    背景（题目 / 用户回答 / 当前评审）放在第一条 user 消息里，之后是历史
    辩论（严格 user/assistant 交替），最后是用户本轮发言。评审每轮都取库里
    最新的一份——上一轮被接受修改过，这轮看到的就已是修改后的评审。
    """
    context = (
        "【题目分类】" + (category_name or "未分类")
        + "\n\n【题目】\n" + question_title
        + "\n\n【用户回答】\n" + (answer_content or "（用户还没有写回答）")
        + "\n\n【当前评审】\n" + _review_context(review)
    )
    kept: list[dict] = []
    budget = MAX_HISTORY_CHARS
    for msg in reversed(history):
        content = msg.get("content") or ""
        verdict = _text(msg.get("verdict"))
        if verdict:
            # 让模型知道自己上一轮的结论，避免「上轮已同意改分、这轮又从头争」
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


def _parse_accept(review: dict, data: dict) -> DebateResult:
    """校验并组装 accept 的修订评审；不合法直接抛 AIError，这一轮不落库。"""
    patch = data.get("review")
    if not isinstance(patch, dict):
        raise AIError("模型判定质疑成立，但没有给出修改后的评审内容，请重试")

    comment = _text(patch.get("comment"))
    if not comment:
        raise AIError("模型判定质疑成立，但修改后的评价是空的，请重试")
    standard_answer = _text(patch.get("standard_answer")) or _text(review.get("standard_answer"))
    core_idea = _text(patch.get("core_idea")) or _text(review.get("core_idea"))
    try:
        score = int(round(float(patch.get("score"))))
    except (TypeError, ValueError):
        raise AIError("模型没有给出修改后的 0-5 整数评分，请重试")
    if not 0 <= score <= 5:
        raise AIError(f"模型给出的评分 {score} 不在 0-5 范围内，请重试")
    return DebateResult(verdict="accept", reply=_text(data.get("reply")),
                        score=score, comment=comment, standard_answer=standard_answer,
                        core_idea=core_idea)


def parse_reply(raw: str, review: dict) -> DebateResult:
    """解析模型本轮回复；协议不对或修订内容不合法时抛 AIError。"""
    data = extract_json_object(_strip_think(raw))
    reply = _text(data.get("reply"))
    if not reply:
        raise AIError("模型没有返回回应内容，请重试")
    verdict = _normalize_verdict(data.get("verdict"))
    if verdict != "accept":
        return DebateResult(verdict=verdict, reply=reply)
    result = _parse_accept(review, data)
    result.reply = reply
    return result


def stream_turn(messages: list[dict], cfgs: list[tuple[str, str, str]],
                review: dict, thinking: bool = False, attempts: int = 2):
    """流式完成一轮辩论（生成器）：yield {"type": ..., "text": ...}，return DebateResult。

    type 只有两种：reasoning（思考段）/ delta（reply 增量）。thinking=True 时
    请求带 enable_thinking，思考段单独外发、由前端折叠展示，绝不喂给 reply
    抽取器——混进协议 JSON 必然解析失败；关思考时即使网关回了思考段也丢掉。

    模型偶尔会漂移成纯文本（整段流里没有 JSON，reply 一个字都解不出），此时
    界面上什么都没下发过，干净重试一次；仍漂移或已下发过增量但 JSON 残缺时
    抛 AIError——辩论要么给出明确结论，要么不落库，不做半吊子降级。
    已经下发过思考段就不再重试：用户看到的那段思考撤不回来，重试只会把两次
    思考拼成一段，不如让他手动再问一次。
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
                                          capability="review_debate"):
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
            result = parse_reply("".join(chunks), review)
        except AIError as exc:
            last_err = exc
            if streamed or thoughts or attempt == attempts:
                raise
            continue
        result.model = used.get("model", "")
        result.reasoning = "".join(thoughts).strip()
        return result
    raise last_err or AIError("模型没有返回有效回复，请重试")
