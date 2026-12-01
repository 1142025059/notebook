"""面经/笔记文本 → 面试题拆分（AI 一键导入）。

流程：用户粘贴文本或上传图片（图片先由 importer_vision 用视觉模型转录为
文本），调用 LLM 把里面的知识点拆成一道道独立题目，并从现有分类中挑选
归属；结果进入批量创建页，人工微调后入库。

耗时：文本不长时是一次 LLM 调用；文本很长时按段落切块并发调用，耗时取决于
最慢的那一块（而不是所有块串行相加）。
"""

import json
import re
from concurrent.futures import ThreadPoolExecutor

from .llm import AIError, chat, extract_json_array, load_active_prompt

MAX_QUESTIONS = 30
CHUNK_THRESHOLD = 12000   # 字符；超过这个长度才切块并发
CHUNK_SIZE = 4000         # 每块目标大小（字符）
MAX_WORKERS = 4           # 并发调用的最大线程数


def load_prompt() -> str:
    return load_active_prompt("importer")


def _split_text(text: str, size: int = CHUNK_SIZE) -> list[str]:
    """按行贪心切块：尽量不切断段落，单行超长（整段没换行）时硬切。"""
    chunks: list[str] = []
    buf: list[str] = []
    length = 0
    for line in text.splitlines():
        if length + len(line) + 1 > size and buf:
            chunks.append("\n".join(buf))
            buf, length = [], 0
        if len(line) > size:
            for start in range(0, len(line), size):
                chunks.append(line[start:start + size])
            continue
        buf.append(line)
        length += len(line) + 1
    if buf:
        chunks.append("\n".join(buf))
    return chunks


def _norm_title(title: str) -> str:
    """标题归一化（去空白与标点、转小写），用来判重。"""
    return re.sub(r"[\s\W_]+", "", title, flags=re.UNICODE).lower()


def _map_items(items: list, categories: list[tuple[int, str]]) -> list[dict]:
    """把模型返回的 {category, title} 映射到现有分类 id。"""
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
    return rows


def _parse_chunk(chunk: str, categories: list[tuple[int, str]],
                 cfgs: list[tuple[str, str, str]] | None, system: str,
                 index: int = 0, total: int = 1) -> list[dict]:
    """一块文本的拆题：一次 LLM 调用。"""
    user = (
        "现有分类列表：" + json.dumps([name for _, name in categories], ensure_ascii=False)
        + "\n\n待整理文本：\n" + chunk
    )
    if total > 1:
        user += f"\n\n（以上是长文本的第 {index + 1}/{total} 段，只整理这一段里的知识点。）"
    raw = chat(system, user, cfgs=cfgs)
    return _map_items(extract_json_array(raw), categories)


def parse_questions(text: str, categories: list[tuple[int, str]],
                    cfgs: list[tuple[str, str, str]] | None = None) -> list[dict]:
    """调用 LLM 拆题，返回 [{"category_id": 现有分类id, "title": 题干}, ...]。

    categories 是 [(分类id, 分类名), ...]；分类只映射到现有分类（LLM 从
    分类列表里挑），挑不准时归到第一个分类，由人工在批量创建页调整。
    cfgs 是「AI 导入拆题」能力解析出的有序配置列表（按顺序降级）；
    解析不出题目抛 AIError。
    """
    if not categories:
        raise AIError("没有可用分类，无法导入题目")

    system = load_prompt()
    chunks = _split_text(text) if len(text) > CHUNK_THRESHOLD else [text]

    if len(chunks) == 1:
        rows = _parse_chunk(text, categories, cfgs, system)
    else:
        rows = _parse_in_parallel(chunks, categories, cfgs, system)

    if not rows:
        raise AIError("AI 没有从文本中解析出题目，试试换一段更完整、更具体的文本")
    return rows[:MAX_QUESTIONS]


def _parse_in_parallel(chunks: list[str], categories: list[tuple[int, str]],
                       cfgs: list[tuple[str, str, str]] | None,
                       system: str) -> list[dict]:
    """多块并发拆题：耗时取决于最慢的一块；合并后按标题去重、保序。

    某块失败不影响其它块；所有块都失败才抛错。
    """
    total = len(chunks)
    workers = min(MAX_WORKERS, total)

    def task(pair: tuple[int, str]) -> list[dict]:
        index, chunk = pair
        return _parse_chunk(chunk, categories, cfgs, system, index, total)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(task, list(enumerate(chunks))))

    rows: list[dict] = []
    seen: set[str] = set()
    for part in results:
        for row in part:
            key = _norm_title(row["title"])
            if key and key in seen:
                continue
            seen.add(key)
            rows.append(row)
    return rows
