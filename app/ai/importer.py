"""面经/笔记文本 → 面试题拆分（AI 一键导入）。

流程：用户粘贴文本或上传图片（图片先由 importer_vision 用视觉模型转录为
文本），一次 LLM 调用把里面的知识点完整拆成一道道独立题目，并从现有分类
中挑选归属；结果进入批量创建页，人工微调后入库。

**一次性解析，不分块、不并发。** 早期版本为了解决长文本耗时做过按段落切块
+ 多线程并发，但切点是按字符数贪心算的，会把「题干」和「答案」劈到两段：
后一块开头成了没有题干的白给答案，模型要么跳过（漏题）要么补个题干（与上
一块重复）。现在整段交给模型一次拆完，从根上没有重复/漏题的来源。

代价是耗时随文本增长：183 道题约 1 万输出 token，非流式调用会撞 90 秒超时，
所以走流式接收（仍是单次请求），耗时取决于模型生成速度，通常 1-3 分钟。
"""

import json
import re

from .context import estimate_tokens
from .llm import (AIError, ReasoningDelta, chat_messages_stream, extract_json_array,
                  load_active_prompt)

MAX_INPUT_CHARS = 60000     # 单次解析的原文上限（与 importer_url 的正文上限对齐）
MAX_QUESTIONS = 1000        # 纯防御：模型失控时不撑爆页面，超了报错而不是静默截断
BASE_MAX_TOKENS = 8192      # 输出预算下限（多数模型的原生上限）
MAX_OUTPUT_TOKENS = 32768   # 输出预算上限；超过模型上限时 llm 层会自动去掉重试
OUTPUT_BUDGET_RATIO = 1.2   # 输出预算按输入规模估：知识点数量与原文长度大致成正比
STREAM_TIMEOUT = 300        # 流式接收的空闲超时（秒）；连续吐字时不会触发


def load_prompt() -> str:
    return load_active_prompt("importer")


def _norm_title(title: str) -> str:
    """标题归一化（去空白与标点、转小写），用来判重。"""
    return re.sub(r"[\s\W_]+", "", title, flags=re.UNICODE).lower()


def _map_items(items: list, categories: list[tuple[int, str]]) -> list[dict]:
    """把模型返回的 {category, title} 映射到现有分类 id，并按题干去重。"""
    by_name = {name: cid for cid, name in categories}
    fallback_id = categories[0][0]

    def match_category(given: str) -> int:
        given = (given or "").strip()
        if given in by_name:
            return by_name[given]
        # 宽松匹配：模型可能带前后缀（如「Redis 基础」→「Redis」）
        for name, cid in by_name.items():
            if name and (name in given or given in name):
                return cid
        return fallback_id

    rows: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()
        if not title:
            continue
        key = _norm_title(title)
        if key and key in seen:
            continue
        seen.add(key)
        rows.append({
            "category_id": match_category(str(item.get("category", ""))),
            "title": title[:2000],
        })
    return rows


def _output_budget(text: str) -> int:
    """按原文规模给输出留预算：知识点数量与输入长度大致成正比。"""
    guess = int(estimate_tokens(text) * OUTPUT_BUDGET_RATIO)
    return min(MAX_OUTPUT_TOKENS, max(BASE_MAX_TOKENS, guess))


def _salvage_items(raw: str) -> list:
    """从被截断的 JSON 里捞出已经完整的 {...} 对象。

    输出撞到模型长度上限时数组不会闭合，extract_json_array 会直接报错；
    这里按括号配平逐条取，最后那个半截对象丢掉，前面的都能救回来。
    """
    items: list = []
    depth = 0
    start = 0
    in_str = False
    esc = False
    for i, ch in enumerate(raw):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth == 0:
                continue
            depth -= 1
            if depth == 0:
                try:
                    items.append(json.loads(raw[start:i + 1]))
                except ValueError:
                    pass
    return items


def parse_questions(text: str, categories: list[tuple[int, str]],
                    cfgs: list[tuple[str, str, str]] | None = None) -> tuple[list[dict], str]:
    """调用 LLM 一次性拆题，返回 ([{"category_id": 现有分类id, "title": 题干}, ...], 警告)。

    categories 是 [(分类id, 分类名), ...]；分类只映射到现有分类（LLM 从
    分类列表里挑），挑不准时归到第一个分类，由人工在批量创建页调整。
    cfgs 是「AI 导入拆题」能力解析出的有序配置列表（按顺序降级）；
    解析不出题目抛 AIError。

    第二个返回值是给用户看的警告：空字符串表示一切正常，非空表示输出被模型
    长度上限截断、只解析出前 N 道——绝不静默丢题。
    """
    if not categories:
        raise AIError("没有可用分类，无法导入题目")
    if len(text) > MAX_INPUT_CHARS:
        raise AIError(
            f"文本约 {len(text)} 字，超过单次解析上限 {MAX_INPUT_CHARS} 字；"
            f"请分成几段分别导入")

    system = load_prompt()
    user = (
        "现有分类列表：" + json.dumps([name for _, name in categories], ensure_ascii=False)
        + "\n\n待整理文本：\n" + text
    )
    parts: list[str] = []
    for delta in chat_messages_stream(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        cfgs,
        timeout=STREAM_TIMEOUT,
        max_tokens=_output_budget(text),
        capability="importer",
    ):
        # 拆题不开思考；万一网关仍回思考段（ReasoningDelta），不能混进 JSON 正文
        if isinstance(delta, ReasoningDelta):
            continue
        parts.append(delta)
    raw = "".join(parts)

    warning = ""
    try:
        items = extract_json_array(raw)
    except AIError:
        items = _salvage_items(raw)
        if not items:
            raise AIError("AI 没有从文本中解析出题目，试试换一段更完整、更具体的文本")
        warning = (f"输出达到模型长度上限，只解析出前 {len(items)} 道；"
                   f"建议减少一次导入的内容量，或换输出上限更大的模型")

    rows = _map_items(items, categories)
    if not rows:
        raise AIError("AI 没有从文本中解析出题目，试试换一段更完整、更具体的文本")
    if len(rows) > MAX_QUESTIONS:
        raise AIError(
            f"解析出 {len(rows)} 道题目，超过单次导入上限 {MAX_QUESTIONS} 道；请分段导入")
    return rows, warning
