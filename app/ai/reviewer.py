"""AI 评审工作流：参考生成 → 逐点判定 → 规则算分。

为什么不单次调用：单次调用会把评分拆成“整体印象 + 评语 + 标准回答”三个
并列字段，模型先写分数，评语再为分数找理由。这里改成两步：

1. 参考生成（reference）：只看题目，生成标准回答、速记用的核心思路和要点
   清单（每条带 core/minor 权重和判定标准），按题目缓存；同一题重复评审时
   复用。
2. 逐点评审（evaluate）：把参考 JSON 作为 assistant 消息、用户回答作为
   最后一条 user 消息，要求模型逐点输出 covered/partial/wrong/missing
   和原文引用；评语也从这份逐点判定生成。

核心思路（core_idea）是给「记不住整段标准回答」的人用的速记：3-5 行短句，
只留答题骨架和因果链，先记住这几条再往外扩，答不全也不至于像什么都没答。
它不参与评分——判定仍只看 key_points，所以发参考给 evaluate 时不带它。

分数不交给模型：compute_score 只根据逐点判定和表达判定按固定规则计算，
因此“评语说核心缺失但给 4 分”在结构上不会发生。

原则：AI 调用花钱，只在用户显式点击“AI 填入”时触发。
"""

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit

from ..db import db, now
from .llm import (AIError, ReasoningDelta, chat, chat_messages, chat_messages_stream,
                  extract_json_object, get_active_scheme, load_active_prompt,
                  resolve_configs)

STATUSES = ("covered", "partial", "wrong", "missing")
STATUS_LABELS = {
    "covered": "已覆盖",
    "partial": "部分覆盖",
    "wrong": "答错",
    "missing": "缺失",
}
REFERENCE_VERSION = "review-reference-v2"
# 核心思路是速记，不是第二份标准回答：超过这个字数就按行截断，只留骨架
CORE_IDEA_MAX_CHARS = 200


# ---------- 结构化输出（JSON Schema 约束解码）----------
#
# 评审全链路都是 JSON 协议，只靠提示词时模型偶尔会漂移成纯文本（整段回复里
# 一个 { 都没有，extract_json_object 只能报「模型没有返回预期的 JSON 对象」），
# 或者把 status 写成「已覆盖」、把 judgments 写成 items。这里把字段名、枚举、
# 必填项交给服务端做约束解码，从源头消掉这类失败。
#
# schema 按 strict 模式写：每个 object 都要 additionalProperties=false 且所有
# 属性都在 required 里（缺省值用空字符串 / 空数组表达）。不支持 response_format
# 的服务端由 llm 层自动摘掉参数、退回纯提示词约束，解析层校验照旧保留——
# 「引用必须来自原文」「要点必须覆盖全」这类约束 schema 表达不了。
#
# 不用 minItems/maxItems 这类可选关键字：不是所有网关都实现，而条数约束在
# 解析层已经校验过（要点 3-7 条、核心要点至少 2 条）。

REFERENCE_SCHEMA = {
    "title": "review_reference",
    "type": "object",
    "additionalProperties": False,
    "required": ["standard_answer", "core_idea", "key_points"],
    "properties": {
        "standard_answer": {
            "type": "string",
            "description": "面试口述场景的标准回答，Markdown 文本",
        },
        "core_idea": {
            "type": "string",
            "description": "标准回答的速记骨架，3-5 行、每行以「1. 」开头；写不出时为空字符串",
        },
        "key_points": {
            "type": "array",
            "description": "要点清单，3-7 条，其中至少 2 条 weight 为 core",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "point", "weight", "criteria", "common_mistakes"],
                "properties": {
                    "id": {"type": "string", "description": "kp1、kp2……，唯一"},
                    "point": {"type": "string", "description": "这条要点要求回答说清什么"},
                    "weight": {"type": "string", "enum": ["core", "minor"]},
                    "criteria": {
                        "type": "string",
                        "description": "判定标准：什么算 covered / partial / wrong",
                    },
                    "common_mistakes": {
                        "type": "string",
                        "description": "常见混淆或错误说法，没有就为空字符串",
                    },
                },
            },
        },
    },
}

LEGACY_SCHEMA = {
    "title": "legacy_review",
    "type": "object",
    "additionalProperties": False,
    "required": ["standard_answer", "core_idea", "score", "comment"],
    "properties": {
        "standard_answer": {"type": "string", "description": "Markdown 格式的标准回答"},
        "core_idea": {
            "type": "string",
            "description": "标准回答的速记骨架，3-5 行；写不出时为空字符串",
        },
        "score": {"type": "integer", "description": "0-5 的整数评分"},
        "comment": {"type": "string", "description": "Markdown 格式的评价"},
    },
}


def evaluation_schema(point_ids: list[str]) -> dict:
    """逐点判定的 schema：point_id 直接枚举成参考里的 id。

    枚举是这里最值钱的一条——模型不可能再编出清单外的 point_id，也不会因为
    抄错 id（kp1 写成 kp01）让整轮评审白跑；漏判仍然可能，解析层会拦。
    """
    return {
        "title": "review_evaluation",
        "type": "object",
        "additionalProperties": False,
        "required": ["judgments", "expression", "comment"],
        "properties": {
            "judgments": {
                "type": "array",
                "description": "对参考里每一个 point_id 各给一条判定，不能跳过、不能重复",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["point_id", "status", "quote", "reason"],
                    "properties": {
                        "point_id": {"type": "string", "enum": list(point_ids)},
                        "status": {"type": "string", "enum": list(STATUSES)},
                        "quote": {
                            "type": "string",
                            "description": "用户回答中的原文，逐字复制；status 为 missing 时为空字符串",
                        },
                        "reason": {"type": "string", "description": "一句话说明为什么判这个状态"},
                    },
                },
            },
            "expression": {"type": "string", "enum": ["good", "poor"]},
            "comment": {"type": "string", "description": "Markdown 格式的评语"},
        },
    }


@dataclass
class KeyPoint:
    id: str
    point: str
    weight: str  # core / minor
    criteria: str = ""
    common_mistakes: str = ""


@dataclass
class Reference:
    standard_answer: str
    key_points: list[KeyPoint]
    core_idea: str = ""   # 速记骨架（3-5 行短句）；旧缓存或自定义提示词可能为空
    provider: str = ""
    model: str = ""

    def payload(self) -> dict:
        # 只发评分要用的字段：核心思路只给人看，不进判定上下文，省 token 也避免干扰
        return {
            "standard_answer": self.standard_answer,
            "key_points": [asdict(point) for point in self.key_points],
        }

    def key_points_json(self) -> str:
        return json.dumps([asdict(point) for point in self.key_points], ensure_ascii=False)


@dataclass
class Judgment:
    point_id: str
    status: str
    quote: str = ""
    reason: str = ""


@dataclass
class Evaluation:
    judgments: list[Judgment]
    expression: str  # good / poor
    comment: str
    provider: str = ""
    model: str = ""


@dataclass
class ReviewResult:
    score: int  # 0-5，由 compute_score 按规则计算
    comment: str
    standard_answer: str
    key_points: list[KeyPoint]
    judgments: list[Judgment]
    score_reason: str
    expression: str
    core_idea: str = ""  # 速记骨架，随评审一起落库；legacy 方案或人工评审可为空
    provider: str = ""
    model: str = ""
    scheme: str = ""  # point / legacy；人工评审为空
    reasoning: str = ""  # 思考模式的思考过程；没开思考时为空，只用于折叠展示

    def key_points_json(self) -> str:
        return json.dumps([asdict(point) for point in self.key_points], ensure_ascii=False)

    def judgments_json(self) -> str:
        return json.dumps([asdict(judgment) for judgment in self.judgments], ensure_ascii=False)


def provider_of(base_url: str) -> str:
    """记入评审的提供方标识：取接口地址的域名。"""
    return urlsplit(base_url).hostname or ""


def load_reference_prompt() -> str:
    return load_active_prompt("reviewer", "reference", "point")


def load_evaluate_prompt() -> str:
    return load_active_prompt("reviewer", "evaluate", "point")


def load_legacy_prompt() -> str:
    return load_active_prompt("reviewer", "default", "legacy")


def _text(value) -> str:
    return str(value or "").strip()


def _loads(raw, default):
    try:
        return json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default


def _normalize_weight(value) -> str:
    text = _text(value).lower()
    if text in ("minor", "次要", "补充", "加分"):
        return "minor"
    # 缺省按 core，避免模型漏写 weight 时把要点悄悄降级
    return "core"


def _normalize_core_idea(value) -> str:
    """把模型给的核心思路整理成「一行一个骨架句」的短文本。

    允许为空（旧缓存、用户自定义提示词没要求这个字段）：此时只退化成一个
    没有速记的评审，不影响其它字段。超长时按行截断而不是报错——宁可给一段
    稍长的骨架，也不要让整次参考生成白花一次调用；单行本身就超长的保留整行，
    截半句比超一点更难读。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    kept: list[str] = []
    used = 0
    for line in lines:
        cost = len(re.sub(r"\s+", "", line))
        if kept and used + cost > CORE_IDEA_MAX_CHARS:
            break
        kept.append(line)
        used += cost
    return "\n".join(kept)


def _parse_key_points(points_raw) -> list[KeyPoint]:
    if not isinstance(points_raw, list) or not points_raw:
        raise AIError("模型没有返回要点清单（key_points）")
    if len(points_raw) < 3:
        raise AIError("要点清单至少需要 3 条要点，请重试")
    if len(points_raw) > 10:
        raise AIError("模型返回的要点超过 10 条，无法可靠逐点评分，请重试")
    points: list[KeyPoint] = []
    seen: set[str] = set()
    for index, item in enumerate(points_raw):
        if not isinstance(item, dict):
            raise AIError("要点清单格式不对，请重试")
        point_id = _text(item.get("id")) or f"kp{index + 1}"
        point = _text(item.get("point"))
        if not point:
            raise AIError(f"要点 {point_id} 缺少要点内容，请重试")
        if point_id in seen:
            raise AIError(f"要点 id 重复：{point_id}，请重试")
        seen.add(point_id)
        weight = _normalize_weight(item.get("weight"))
        criteria = _text(item.get("criteria"))
        if weight == "core" and not criteria:
            raise AIError(f"核心要点 {point_id} 缺少判定标准（criteria），请重试")
        points.append(KeyPoint(
            id=point_id,
            point=point,
            weight=weight,
            criteria=criteria or f"能准确讲清：{point}",
            common_mistakes=_text(item.get("common_mistakes")),
        ))
    if sum(1 for point in points if point.weight == "core") < 2:
        raise AIError("要点清单至少需要 2 个核心要点，请重试")
    return points


def parse_reference(raw: str, provider: str = "", model: str = "") -> Reference:
    """解析参考生成结果（JSON 协议见 prompts/reviewer_reference.md）。"""
    data = extract_json_object(raw)
    standard_answer = _text(data.get("standard_answer"))
    if not standard_answer:
        raise AIError("模型没有返回标准回答（standard_answer），请重试")
    points = _parse_key_points(data.get("key_points"))
    return Reference(standard_answer=standard_answer, key_points=points,
                     core_idea=_normalize_core_idea(data.get("core_idea")),
                     provider=provider, model=model)


def _reference_from_row(row) -> Reference:
    standard_answer = _text(row["standard_answer"])
    if not standard_answer:
        raise AIError("参考缓存缺少标准回答")
    points = _parse_key_points(_loads(row["key_points"], []))
    return Reference(standard_answer=standard_answer, key_points=points,
                     core_idea=_text(row["core_idea"]),
                     provider=row["provider"] or "", model=row["model"] or "")


def _normalize_status(value) -> str:
    text = _text(value).lower()
    text = re.split(r"[（(]", text)[0].strip().replace(" ", "").replace("_", "-")
    aliases = {
        "covered": "covered", "cover": "covered", "full": "covered",
        "fully-covered": "covered", "fullycovered": "covered",
        "覆盖": "covered", "已覆盖": "covered", "准确覆盖": "covered",
        "partial": "partial", "partially-covered": "partial",
        "partiallycovered": "partial", "部分": "partial", "部分覆盖": "partial",
        "wrong": "wrong", "incorrect": "wrong", "错误": "wrong", "答错": "wrong",
        "missing": "missing", "absent": "missing", "not-covered": "missing",
        "缺失": "missing", "未提及": "missing", "未覆盖": "missing",
    }
    status = aliases.get(text)
    if status is None:
        raise AIError(f"模型返回了无法识别的判定状态：{value}")
    return status


def _normalize_expression(value) -> str:
    text = _text(value).lower()
    if text in ("poor", "bad", "差", "较差", "混乱"):
        return "poor"
    return "good"


def _match_text(text: str) -> str:
    """引用校验只忽略空白，避免模型改写/拼接原文后仍被当成有效引用。"""
    return re.sub(r"\s+", "", text or "")


def _quote_in_answer(quote: str, answer: str) -> bool:
    """引用校验：允许模型用省略号拼接多段原文，但每一段都必须能在回答里找到。"""
    normalized_answer = _match_text(answer)
    parts = [_match_text(part) for part in re.split(r"\.{3,}|…+", quote)]
    parts = [part for part in parts if len(part) >= 2]
    return bool(parts) and all(part in normalized_answer for part in parts)


def parse_evaluation(raw: str, reference: Reference, answer: str,
                     provider: str = "", model: str = "") -> Evaluation:
    """解析逐点评审结果，并校验每个要点都有判定、引用来自回答原文。"""
    data = extract_json_object(raw)
    judgments_raw = data.get("judgments")
    if not isinstance(judgments_raw, list) or not judgments_raw:
        raise AIError("模型没有返回逐点判定（judgments），请重试")

    point_ids = [point.id for point in reference.key_points]
    valid_ids = set(point_ids)
    seen: set[str] = set()
    judgments: list[Judgment] = []
    for item in judgments_raw:
        if not isinstance(item, dict):
            raise AIError("逐点判定格式不对，请重试")
        point_id = _text(item.get("point_id"))
        if point_id not in valid_ids:
            # 清单外的判定忽略，不让模型凭空增加评分项
            continue
        if point_id in seen:
            raise AIError(f"要点 {point_id} 被重复判定，请重试")
        seen.add(point_id)
        status = _normalize_status(item.get("status"))
        quote = _text(item.get("quote"))
        reason = _text(item.get("reason"))
        if status in ("covered", "partial", "wrong"):
            if not quote:
                raise AIError(f"要点 {point_id} 判为 {status} 但没有引用原文，请重试")
            if not _quote_in_answer(quote, answer):
                raise AIError(f"要点 {point_id} 的引用在回答原文中找不到，请重试")
        else:
            quote = ""
        judgments.append(Judgment(point_id=point_id, status=status,
                                  quote=quote, reason=reason))

    missing_ids = [point_id for point_id in point_ids if point_id not in seen]
    if missing_ids:
        raise AIError("模型漏判了要点：" + "、".join(missing_ids) + "，请重试")

    comment = _text(data.get("comment"))
    if not comment:
        raise AIError("模型没有返回评语（comment），请重试")
    return Evaluation(
        judgments=judgments,
        expression=_normalize_expression(data.get("expression")),
        comment=comment,
        provider=provider,
        model=model,
    )


def compute_score(reference: Reference, evaluation: Evaluation) -> tuple[int, str]:
    """按逐点判定计算 0-5 分，并返回可展示的算分理由。

    规则：
    - 没有任何要点被覆盖/部分覆盖 → 0；
    - 核心要点有答错 → 1；
    - 核心要点缺失 ≥2，或一个核心点都没完整覆盖（全是 partial）→ 2；
    - 核心要点有缺失/部分覆盖，但至少有一个核心点完整覆盖 → 3；
    - 核心要点全部完整覆盖，但次要要点有缺 / 表达欠佳 → 4；
    - 核心和次要要点全部覆盖且表达良好 → 5。
    """
    status = {judgment.point_id: judgment.status for judgment in evaluation.judgments}
    core = [point for point in reference.key_points if point.weight == "core"]
    minor = [point for point in reference.key_points if point.weight == "minor"]
    core_counts = {name: sum(1 for point in core if status.get(point.id) == name)
                   for name in STATUSES}
    minor_counts = {name: sum(1 for point in minor if status.get(point.id) == name)
                    for name in STATUSES}
    core_missing = core_counts["missing"]
    core_partial = core_counts["partial"]
    core_wrong = core_counts["wrong"]
    core_covered = core_counts["covered"]
    minor_bad = (minor_counts["missing"] + minor_counts["partial"]
                 + minor_counts["wrong"])
    any_good = any(status.get(point.id) in ("covered", "partial")
                   for point in reference.key_points)

    if not any_good:
        score, rule = 0, "没有任何要点被覆盖或部分覆盖"
    elif core_wrong:
        score, rule = 1, f"核心要点有 {core_wrong} 个答错"
    elif core_missing >= 2:
        score, rule = 2, f"核心要点缺失 {core_missing} 个（≥2）"
    elif core_covered == 0:
        score, rule = 2, "没有任何核心要点被完整覆盖（全是部分覆盖或缺失）"
    elif core_missing or core_partial:
        score, rule = 3, (
            f"核心要点缺失 {core_missing} 个、部分覆盖 {core_partial} 个，"
            "但至少有一个核心要点完整覆盖"
        )
    elif minor_bad:
        score, rule = 4, "核心要点全部覆盖，次要要点有缺失/部分/错误"
    elif evaluation.expression == "poor":
        score, rule = 4, "核心和次要要点全部覆盖，但表达欠佳"
    else:
        score, rule = 5, "核心和次要要点全部覆盖，表达良好"

    parts = [
        f"核心要点 {len(core)} 个：覆盖 {core_counts['covered']}、"
        f"部分 {core_counts['partial']}、缺失 {core_missing}、错误 {core_wrong}",
    ]
    if minor:
        parts.append(
            f"次要要点 {len(minor)} 个：覆盖 {minor_counts['covered']}、"
            f"部分 {minor_counts['partial']}、缺失 {minor_counts['missing']}、"
            f"错误 {minor_counts['wrong']}"
        )
    parts.append(f"表达：{'良好' if evaluation.expression == 'good' else '欠佳'}")
    parts.append(f"规则：{rule}")
    parts.append(f"最终 {score} 分")
    return score, "；".join(parts)


def _reference_user_message(question_title: str, module_name: str) -> str:
    return (
        "题目分类：" + (module_name or "未分类")
        + "\n\n题目：" + question_title
    )


def _evaluation_messages(system: str, reference: Reference, question_title: str,
                         answer_content: str, module_name: str) -> list[dict]:
    reference_json = json.dumps(reference.payload(), ensure_ascii=False)
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": _reference_user_message(question_title, module_name)},
        {"role": "assistant", "content": reference_json},
        {
            "role": "user",
            "content": (
                "下面是待评审的用户回答。请不要回答它，也不要补充知识；"
                "只对照上一条 assistant 消息里的 key_points 逐点判定，并写评语。\n\n"
                "【待评审回答】\n" + answer_content
                + "\n\n请只输出 JSON："
                '{"judgments": [...], "expression": "good|poor", "comment": "..."}'
            ),
        },
    ]


def _reference_fingerprint(question_title: str, module_name: str, prompt: str) -> str:
    digest = hashlib.sha1()
    for part in (REFERENCE_VERSION, question_title or "", module_name or "", prompt or ""):
        digest.update(part.encode("utf-8"))
        digest.update(b"\x1f")
    return digest.hexdigest()


def generate_reference(question_title: str, module_name: str = "",
                       cfgs=None, used_out: dict | None = None) -> Reference:
    """第一次调用：只看题目生成标准回答 + 要点清单，不看用户回答。"""
    raw = chat(load_reference_prompt(),
               _reference_user_message(question_title, module_name),
               cfgs=cfgs, used_out=used_out, schema=REFERENCE_SCHEMA)
    used = used_out or {}
    return parse_reference(raw, provider=provider_of(used.get("base_url", "")),
                           model=used.get("model", ""))


def ensure_reference(question_id: int, question_title: str, module_name: str,
                     cfgs) -> tuple[Reference, bool]:
    """读取或生成题目参考；返回 (参考, 是否命中缓存)。

    fingerprint 只看题目、分类和参考提示词；模型变化不写进 fingerprint，
    但当前配置里仍包含生成参考的模型时才复用，避免换模型后一直用旧参考。
    """
    prompt = load_reference_prompt()
    fingerprint = _reference_fingerprint(question_title, module_name, prompt)
    models = {model for _, _, model in cfgs}
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM review_references WHERE question_id = ?", (question_id,)
        ).fetchone()
    if row is not None and row["fingerprint"] == fingerprint and row["model"] in models:
        try:
            return _reference_from_row(row), True
        except AIError:
            pass   # 缓存损坏或协议升级，重新生成

    used: dict = {}
    reference = generate_reference(question_title, module_name, cfgs=cfgs, used_out=used)
    with db() as conn:
        conn.execute(
            """
            INSERT INTO review_references
                (question_id, standard_answer, key_points, core_idea, fingerprint,
                 provider, model, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(question_id) DO UPDATE SET
                standard_answer = excluded.standard_answer,
                key_points = excluded.key_points,
                core_idea = excluded.core_idea,
                fingerprint = excluded.fingerprint,
                provider = excluded.provider,
                model = excluded.model,
                updated_at = excluded.updated_at
            """,
            (question_id, reference.standard_answer, reference.key_points_json(),
             reference.core_idea, fingerprint, reference.provider, reference.model,
             now(), now()),
        )
    return reference, False


def evaluate_answer(reference: Reference, question_title: str, answer_content: str,
                    module_name: str = "", cfgs=None,
                    used_out: dict | None = None) -> Evaluation:
    """第二次调用（同步）：拿参考逐点判定用户回答，并生成评语。"""
    raw = chat_messages(
        _evaluation_messages(load_evaluate_prompt(), reference, question_title,
                             answer_content, module_name),
        cfgs=cfgs,
        used_out=used_out,
        schema=evaluation_schema([point.id for point in reference.key_points]),
    )
    used = used_out or {}
    return parse_evaluation(raw, reference, answer_content,
                            provider=provider_of(used.get("base_url", "")),
                            model=used.get("model", ""))


def stream_evaluation(reference: Reference, question_title: str, answer_content: str,
                      module_name: str = "", cfgs=None, used_out: dict | None = None,
                      thinking: bool = False):
    """第二次调用（流式）：逐段外发模型输出的判定 JSON 文本。

    thinking=True 时请求带 enable_thinking，模型的思考段以 reasoning 事件单独
    外发（前端折叠展示），绝不混进判定 JSON——混进去解析必然失败。
    """
    for delta in chat_messages_stream(
        _evaluation_messages(load_evaluate_prompt(), reference, question_title,
                             answer_content, module_name),
        cfgs=cfgs,
        used_out=used_out,
        thinking=thinking,
        schema=evaluation_schema([point.id for point in reference.key_points]),
    ):
        kind = "reasoning" if isinstance(delta, ReasoningDelta) else "delta"
        yield {"type": kind, "text": str(delta)}


def build_result(reference: Reference, evaluation: Evaluation) -> ReviewResult:
    score, score_reason = compute_score(reference, evaluation)
    return ReviewResult(
        score=score,
        comment=evaluation.comment,
        standard_answer=reference.standard_answer,
        key_points=reference.key_points,
        judgments=evaluation.judgments,
        score_reason=score_reason,
        expression=evaluation.expression,
        core_idea=reference.core_idea,
        provider=evaluation.provider,
        model=evaluation.model,
        scheme="point",
    )


def parse_legacy_review(raw: str, provider: str = "", model: str = "") -> ReviewResult:
    """解析旧方案（先生成答案再打分）的单次调用结果。"""
    data = extract_json_object(raw)
    standard_answer = _text(data.get("standard_answer"))
    if not standard_answer:
        raise AIError("模型没有返回标准回答（standard_answer），请重试")
    try:
        score = int(round(float(data.get("score"))))
    except (TypeError, ValueError):
        raise AIError("模型没有返回 0-5 的整数评分，请重试")
    if not 0 <= score <= 5:
        raise AIError(f"模型返回的评分 {score} 不在 0-5 范围内，请重试")
    comment = _text(data.get("comment"))
    if not comment:
        raise AIError("模型没有返回评语（comment），请重试")
    return ReviewResult(
        score=score,
        comment=comment,
        standard_answer=standard_answer,
        key_points=[],
        judgments=[],
        # 旧方案是整体打分，没有逐点判定可展示；不再塞一句方案说明当“评分依据”，
        # 页面上的方案名已经标出来了，重复展示只是噪音。
        score_reason="",
        expression="",
        core_idea=_normalize_core_idea(data.get("core_idea")),
        provider=provider,
        model=model,
        scheme="legacy",
    )


def _legacy_messages(question_title: str, answer_content: str,
                     module_name: str) -> list[dict]:
    return [
        {"role": "system", "content": load_legacy_prompt()},
        {
            "role": "user",
            "content": (
                "题目分类：" + (module_name or "未分类")
                + "\n\n题目：" + question_title
                + "\n\n用户的回答：\n" + answer_content
            ),
        },
    ]


def legacy_answer(question_title: str, answer_content: str, module_name: str = "",
                  cfgs=None, used_out: dict | None = None) -> ReviewResult:
    """旧方案同步评审：单次调用，先写标准回答再打分。"""
    cfgs = cfgs or resolve_configs("reviewer", "legacy")
    raw = chat_messages(
        _legacy_messages(question_title, answer_content, module_name),
        cfgs=cfgs,
        used_out=used_out,
        schema=LEGACY_SCHEMA,
    )
    used = used_out or {}
    return parse_legacy_review(raw, provider=provider_of(used.get("base_url", "")),
                               model=used.get("model", ""))


def stream_legacy_review(question_title: str, answer_content: str,
                         module_name: str = "", cfgs=None,
                         thinking: bool = False):
    """旧方案流式评审：单次调用，逐段外发模型输出的 JSON 文本。

    thinking=True 时思考段作为 reasoning 事件单独外发，不计入正文。
    """
    yield {"type": "status", "text": "正在生成标准回答并打分…"}
    cfgs = cfgs or resolve_configs("reviewer", "legacy")
    used: dict = {}
    text = ""
    reasoning = ""
    for delta in chat_messages_stream(
        _legacy_messages(question_title, answer_content, module_name),
        cfgs=cfgs,
        used_out=used,
        thinking=thinking,
        schema=LEGACY_SCHEMA,
    ):
        if isinstance(delta, ReasoningDelta):
            reasoning += delta
            yield {"type": "reasoning", "text": str(delta)}
            continue
        text += delta
        yield {"type": "delta", "text": delta}
    result = parse_legacy_review(
        text,
        provider=provider_of(used.get("base_url", "")),
        model=used.get("model", ""),
    )
    # 思考过程随结果带回去落库：单次调用方案也要能回看「它当时怎么想的」
    result.reasoning = reasoning.strip()
    yield {"type": "result", "result": result}


def review_answer(question_id: int, question_title: str, answer_content: str,
                  module_name: str = "") -> ReviewResult:
    """同步版评审：按当前方案走两步逐点评分或先生成答案再打分。"""
    if get_active_scheme("reviewer") == "legacy":
        return legacy_answer(question_title, answer_content, module_name,
                             cfgs=resolve_configs("reviewer", "legacy"))
    cfgs = resolve_configs("reviewer", "point")
    reference, _ = ensure_reference(question_id, question_title, module_name, cfgs)
    used: dict = {}
    evaluation = evaluate_answer(reference, question_title, answer_content,
                                 module_name, cfgs=cfgs, used_out=used)
    return build_result(reference, evaluation)


def stream_review(question_id: int, question_title: str, answer_content: str,
                  module_name: str = "", cfgs=None, thinking: bool = False):
    """流式版评审，按当前方案产出事件，供 SSE 端点转发。

    point 方案事件：status → meta → (reasoning|delta) → result；
    legacy 方案事件：status → (reasoning|delta) → result（单次调用，先写答案再打分）。
    reasoning 只在前端开了「思考模式」时出现；思考内容合并进 result，随评审一起落库。
    """
    if get_active_scheme("reviewer") == "legacy":
        for event in stream_legacy_review(question_title, answer_content, module_name,
                                          cfgs=cfgs, thinking=thinking):
            yield event
        return

    cfgs = cfgs or resolve_configs("reviewer", "point")
    yield {"type": "status", "text": "正在准备参考要点…"}
    reference, cached = ensure_reference(question_id, question_title, module_name, cfgs)
    yield {
        "type": "meta",
        "standard_answer": reference.standard_answer,
        "core_idea": reference.core_idea,
        "key_points": [asdict(point) for point in reference.key_points],
        "cached": cached,
    }
    yield {"type": "status", "text": "参考要点已就绪，正在逐点评审…"}

    used: dict = {}
    text = ""
    reasoning = ""
    for event in stream_evaluation(reference, question_title, answer_content,
                                   module_name, cfgs=cfgs, used_out=used,
                                   thinking=thinking):
        if event["type"] == "reasoning":
            reasoning += event["text"]
        else:
            text += event["text"]
        yield event

    result = build_result(reference, parse_evaluation(
        text, reference, answer_content,
        provider=provider_of(used.get("base_url", "")),
        model=used.get("model", ""),
    ))
    result.reasoning = reasoning.strip()
    yield {"type": "result", "result": result}