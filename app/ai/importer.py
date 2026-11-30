"""面经/笔记文本 → 面试题拆分（AI 一键导入）。

流程：用户粘贴文本或上传图片（图片先由 importer_vision 用视觉模型转录为
文本），调用 LLM 把里面的知识点拆成一道道独立题目，并从现有分类中挑选
归属；结果进入批量创建页，人工微调后入库。
"""

import json
from pathlib import Path

from .llm import AIError, chat, extract_json_array

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "importer.md"

MAX_QUESTIONS = 30


def load_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def parse_questions(text: str, categories: list[tuple[int, str]],
                    cfg: tuple[str, str, str] | None = None) -> list[dict]:
    """调用 LLM 拆题，返回 [{"category_id": 现有分类id, "title": 题干}, ...]。

    categories 是 [(分类id, 分类名), ...]；分类只映射到现有分类（LLM 从
    分类列表里挑），挑不准时归到第一个分类，由人工在批量创建页调整。
    cfg 是「AI 导入拆题」能力解析出的 LLM 配置；解析不出题目抛 AIError。
    """
    system = load_prompt()
    user = (
        "现有分类列表：" + json.dumps([name for _, name in categories], ensure_ascii=False)
        + "\n\n待整理文本：\n" + text
    )
    raw = chat(system, user, cfg=cfg)
    items = extract_json_array(raw)[:MAX_QUESTIONS]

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

    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()
        if not title:
            continue
        rows.append({
            "category_id": match_category(str(item.get("category", ""))),
            "title": title[:2000],
        })
    if not rows:
        raise AIError("AI 没有从文本中解析出题目，试试换一段更完整、更具体的文本")
    return rows
