"""面经 / 笔记 / 文章素材 → 一篇结构化知识总结（AI 导入）。

流程和题库的「AI 导入拆题」一致：用户给链接、粘贴文本或上传截图
（截图先交给 importer_vision 转录），这里调用 summary_importer 能力，
把原始素材整理成一篇带标题、分类和 Markdown 正文的知识总结初稿；
页面先展示可编辑的草稿，用户确认后再落库，不会直接写入。
"""

import json
import re

from .context import estimate_tokens
from .llm import (AIError, ReasoningDelta, chat_messages, chat_messages_stream,
                  extract_json_object, load_active_prompt)

CLASSIFY_PROMPT = (
    "你是知识分类助手。请从用户给出的「现有分类列表」里选出最贴切的一个分类。"
    '只输出一个 JSON 对象，格式：{"category": "分类名"}，不要输出任何其他内容。'
)

MAX_INPUT_CHARS = 60000      # 与 importer_url 的正文上限对齐
BASE_MAX_TOKENS = 8192       # 输出预算下限
MAX_OUTPUT_TOKENS = 32768    # 输出预算上限
OUTPUT_BUDGET_RATIO = 1.0    # 知识总结通常比原文短或接近，按输入规模留预算
STREAM_TIMEOUT = 300         # 流式接收的空闲超时（秒）


def load_prompt() -> str:
    return load_active_prompt("summary_importer")


def _output_budget(text: str) -> int:
    guess = int(estimate_tokens(text) * OUTPUT_BUDGET_RATIO)
    return min(MAX_OUTPUT_TOKENS, max(BASE_MAX_TOKENS, guess))


def _match_category(given: str, categories: list[tuple[int, str]],
                    fixed_id: int = 0) -> int:
    by_id = {cid: name for cid, name in categories}
    if fixed_id and fixed_id in by_id:
        return fixed_id
    given = (given or "").strip()
    by_name = {name: cid for cid, name in categories}
    if given in by_name:
        return by_name[given]
    for name, cid in by_name.items():
        if name and (name in given or given in name):
            return cid
    return categories[0][0]


def _extract_string(raw: str, key: str, partial: bool = False) -> str:
    """从 JSON 文本里手工取一个字符串字段，用于模型输出被截断时的兜底。"""
    match = re.search(r'"%s"\s*:\s*"' % re.escape(key), raw)
    if not match:
        return ""
    out: list[str] = []
    i = match.end()
    escaped_map = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f",
                   '"': '"', "\\": "\\", "/": "/"}
    closed = False
    while i < len(raw):
        ch = raw[i]
        if ch == "\\":
            if i + 1 >= len(raw):
                break
            nxt = raw[i + 1]
            if nxt in escaped_map:
                out.append(escaped_map[nxt])
                i += 2
                continue
            if nxt == "u":
                hex4 = raw[i + 2:i + 6]
                if len(hex4) < 4 or not re.fullmatch(r"[0-9a-fA-F]{4}", hex4):
                    break
                code = int(hex4, 16)
                i += 6
                if 0xD800 <= code <= 0xDBFF and raw[i:i + 2] == "\\u":
                    hex2 = raw[i + 2:i + 6]
                    if len(hex2) == 4 and re.fullmatch(r"[0-9a-fA-F]{4}", hex2):
                        low = int(hex2, 16)
                        if 0xDC00 <= low <= 0xDFFF:
                            code = 0x10000 + (code - 0xD800) * 0x400 + (low - 0xDC00)
                            i += 6
                out.append(chr(code))
                continue
            out.append(nxt)
            i += 2
            continue
        if ch == '"':
            closed = True
            break
        out.append(ch)
        i += 1
    if not partial and not closed:
        return ""
    return "".join(out)


def _salvage_summary(raw: str) -> dict:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return {
        "title": _extract_string(text, "title", partial=True),
        "category": _extract_string(text, "category", partial=True),
        "content": _extract_string(text, "content", partial=True),
    }


def _title_from_content(content: str) -> str:
    match = re.search(r"^\s*#\s+(.+?)\s*$", content, re.M)
    return match.group(1).strip() if match else ""


def _clean_title(title: str) -> str:
    title = re.sub(r"^\s*#+\s*", "", (title or "").strip())
    return re.sub(r"\s+", " ", title).strip()[:2000]


def parse_summary(text: str, categories: list[tuple[int, str]],
                  cfgs: list[tuple[str, str, str]] | None = None,
                  fixed_category_id: int = 0) -> tuple[dict, str]:
    """调用 LLM 生成一篇知识总结初稿。

    返回 ({"category_id": 现有分类 id, "title": 标题, "content": Markdown}, 警告)。
    警告非空表示模型输出不完整（可能撞到输出长度上限），已尽可能保留内容。
    """
    if not categories:
        raise AIError("没有可用分类，无法导入知识总结")
    text = (text or "").strip()
    if not text:
        raise AIError("请粘贴文本、填写链接或上传图片")
    if len(text) > MAX_INPUT_CHARS:
        raise AIError(
            f"素材约 {len(text)} 字，超过单次导入上限 {MAX_INPUT_CHARS} 字；"
            f"请分成几篇分别导入")

    by_id = {cid: name for cid, name in categories}
    fixed_name = by_id.get(fixed_category_id, "")
    system = load_prompt()
    user_lines = ["现有分类列表：" + json.dumps([name for _, name in categories],
                                                 ensure_ascii=False)]
    if fixed_name:
        user_lines.append(f"本次必须归入分类：{fixed_name}（category 字段输出该分类名）")
    user_lines.append("\n待整理素材：\n" + text)
    user = "\n".join(user_lines)

    parts: list[str] = []
    for delta in chat_messages_stream(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        cfgs,
        timeout=STREAM_TIMEOUT,
        max_tokens=_output_budget(text),
        capability="summary_importer",
    ):
        if isinstance(delta, ReasoningDelta):
            continue
        parts.append(delta)
    raw = "".join(parts)

    warning = ""
    try:
        data = extract_json_object(raw)
    except AIError:
        data = _salvage_summary(raw)
        if not (data.get("content") or data.get("title")):
            raise AIError("AI 没有生成可用的知识总结，试试换一段更完整、更具体的素材")
        warning = ("模型输出不完整（可能达到长度上限），已保留能识别的内容；"
                   "请检查正文是否完整，必要时减少一次导入的内容量或换输出上限更大的模型")

    title = _clean_title(str(data.get("title") or ""))
    content = str(data.get("content") or "").strip()
    if not content:
        raise AIError("AI 返回的知识总结正文为空，请重试或换一段素材")
    if not title:
        title = _clean_title(_title_from_content(content))
    if not title:
        title = "未命名知识总结"
    if not re.match(r"^\s*#\s+", content):
        content = f"# {title}\n\n{content}"

    category_id = _match_category(str(data.get("category") or ""), categories,
                                  fixed_category_id)
    return {"category_id": category_id, "title": title, "content": content}, warning


def classify_category(title: str, content: str, categories: list[tuple[int, str]],
                      cfgs: list[tuple[str, str, str]] | None) -> int:
    """只让模型挑一个分类，不改动正文（忠实原文导入用）。"""
    if not categories:
        raise AIError("没有可用分类，无法导入知识总结")
    excerpt = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", content or "")
    excerpt = re.sub(r"\n{2,}", "\n", excerpt).strip()[:1200]
    user = ("现有分类列表：" + json.dumps([name for _, name in categories], ensure_ascii=False)
            + "\n\n标题：" + (title or "") + "\n\n正文节选：\n" + excerpt)
    raw = chat_messages(
        [
            {"role": "system", "content": CLASSIFY_PROMPT},
            {"role": "user", "content": user},
        ],
        cfgs,
        timeout=60,
        capability="summary_importer",
    )
    given = ""
    try:
        given = str(extract_json_object(raw).get("category") or "")
    except AIError:
        given = raw.strip().strip('"\'')
    return _match_category(given, categories, 0)


def choose_category(title: str, content: str, categories: list[tuple[int, str]],
                    cfgs: list[tuple[str, str, str]] | None = None,
                    fixed_category_id: int = 0) -> tuple[int, str]:
    """忠实原文导入挑分类：指定了分类直接用；否则让模型挑，模型不可用时回退第一个分类。

    返回 (category_id, 提示)。忠实原文导入本身不依赖模型，分类挑不了不能阻塞导入。
    """
    if not categories:
        raise AIError("没有可用分类，无法导入知识总结")
    by_id = {cid: name for cid, name in categories}
    if fixed_category_id and fixed_category_id in by_id:
        return fixed_category_id, ""
    if not cfgs:
        return categories[0][0], (
            f"未配置「知识总结 AI 导入」模型，无法自动挑选分类，"
            f"已默认归入「{categories[0][1]}」，保存前可修改")
    try:
        return classify_category(title, content, categories, cfgs), ""
    except AIError as exc:
        return categories[0][0], (
            f"自动选择分类失败（{exc}），已默认归入「{categories[0][1]}」，保存前可修改")