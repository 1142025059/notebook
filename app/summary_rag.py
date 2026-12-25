"""知识总结 RAG：题目级切块 + BM25 关键词召回 + bge-m3 本地向量召回 + 混合召回。

- 切块以总结正文里的标题为单位：优先用 ### 题目条目（不足时退回 ## 章节），
  无标题的文档按段落切；每块带所属章节（section）与原始正文（content）。
- BM25 纯本地计算（jieba 分词，标题加权），不依赖外部服务。
- 向量召回用本地 bge-m3（transformers + torch，CPU 可跑），按篇缓存到
  summary_rag_index 表，正文 hash 或模型变化时重算，不调用任何 API。
- 混合召回用 RRF 融合 BM25 与向量两路排名；支持按 TOP-K 返回多道召回题目。
"""

import hashlib
import logging
import math
import os
import pickle
import re
import threading
from collections import Counter
from pathlib import Path

import numpy as np

from . import db as _db_module
from .db import ROOT, db, now

logger = logging.getLogger(__name__)

try:  # 可选：没装 jieba 时退回拉丁整词 + 中文 bigram 分词
    import jieba

    jieba.setLogLevel(logging.WARNING)
except Exception:  # noqa: BLE001
    jieba = None

RETRIEVAL_MODES = [
    ("full", "全文召回"),
    ("vector", "向量召回"),
    ("keyword", "BM25 关键词"),
    ("hybrid", "混合召回"),
]
NO_RECALL_MODE = "none"
# 问答模式的策略比检索模式多两个选择：全文召回（带整篇正文）与不召回（只带对话历史）
QA_MODES = RETRIEVAL_MODES + [(NO_RECALL_MODE, "不召回")]
MODE_LABELS = dict(QA_MODES)
RAG_MODES = {"vector", "keyword", "hybrid"}
QA_MODE_KEYS = {key for key, _ in QA_MODES}
# 检索模式只允许这三种（不调模型）；问答模式支持全部策略（含全文召回 / 不召回）
RETRIEVAL_STRATEGIES = [item for item in RETRIEVAL_MODES if item[0] in RAG_MODES]
DEFAULT_RETRIEVAL_MODE = "hybrid"
DEFAULT_QA_MODE = "full"
# 前端可选的「检索题目数量」，默认 TOP5；接口侧统一夹在 1..MAX_TOP_K
TOP_K_CHOICES = (1, 3, 5)
MAX_TOP_K = 10
DEFAULT_TOP_K = 5


def normalize_top_k(raw) -> int:
    """把请求里的 top_k 夹到 1..MAX_TOP_K；非法值一律回到默认 TOP5。"""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_TOP_K
    return max(1, min(MAX_TOP_K, value))

MODEL_KEY = "bge-m3#cls-v4"
MODEL_DIR_DEFAULT = ROOT / "data" / "models" / "bge-m3"
# 题目召回按标题编码即可区分题目（标题本身就是问句时只编码标题；主题式标题
# 才补开头正文）。短输入 + 64 token 上限，让 115 道题的首次索引约 14s（CPU），
# 查询命中缓存后约 0.3s；预热过的文章直接走缓存。
EMBED_MAX_LENGTH = 64
EMBED_TEXT_CHARS = 100
EMBED_BATCH = 16
RRF_K = 60.0
MAX_CACHE = 16


class RagError(RuntimeError):
    """召回失败（模型缺失 / 内容为空等），消息可直接展示给用户。"""


# ---------- 题目级切块 ----------

_FENCE_RE = re.compile(r"^\s*(```+|~~~+)")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped
    return ""


def _paragraph_units(content: str) -> list[dict]:
    """无标题文档的兜底：按空行分段，合并成约 700 字一块。"""
    text = (content or "").strip()
    if not text:
        return []
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    units: list[dict] = []
    buf: list[str] = []
    size = 0

    def flush():
        nonlocal buf, size
        if not buf:
            return
        body = "\n\n".join(buf).strip()
        title = (_first_line(body) or f"正文片段 {len(units) + 1}")[:80]
        units.append({"index": len(units), "title": title,
                      "section": "", "content": body})
        buf, size = [], 0

    for para in paragraphs:
        if buf and size + len(para) > 700:
            flush()
        buf.append(para)
        size += len(para)
    flush()
    return units


def _scan_headings(lines: list[str]) -> list[tuple[int, int, str]]:
    """扫描正文标题，忽略代码围栏里的 #；返回 (行号, 级别, 标题文本)。"""
    headings: list[tuple[int, int, str]] = []
    in_fence = False
    for idx, line in enumerate(lines):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _HEADING_RE.match(line)
        if match:
            title = match.group(2).strip()
            if title:
                headings.append((idx, len(match.group(1)), title))
    return headings


def _pick_target_level(headings: list[tuple[int, int, str]]) -> int | None:
    """按全篇标题分布选择切分标题级别；没有可用标题（只有 h1）返回 None。"""
    if not headings:
        return None
    h2 = sum(1 for _, level, _ in headings if level == 2)
    h3 = sum(1 for _, level, _ in headings if level == 3)
    if h3 >= 3 and h3 >= h2:
        return 3
    if h2 >= 2:
        return 2
    if h3:
        return 3
    if h2:
        return 2
    counts: dict[int, int] = {}
    for _, level, _ in headings:
        counts[level] = counts.get(level, 0) + 1
    levels = [level for level in counts if level >= 2]
    if not levels:
        return None
    return max(levels, key=lambda level: (counts[level], -level))


def split_rule(content: str) -> dict:
    """说明当前正文实际使用的切分方式（供「查看分块」等预览展示）。"""
    headings = _scan_headings((content or "").splitlines())
    target = _pick_target_level(headings)
    if target is None:
        return {"mode": "paragraph", "level": 0,
                "label": "按空行段落合并（约 700 字/块）"}
    return {"mode": "heading", "level": target,
            "label": f"按 {'#' * target} 标题切分"}


def parse_units(content: str) -> list[dict]:
    """把总结正文切成「题目」单位（标题 + 该标题下的正文 + 所属章节）。

    标题层级选择：有足够多的 ### 时按 ###（面试题条目）切；否则按 ## 章节切；
    都没有就按段落兜底。代码围栏里的 # 不当作标题。
    """
    lines = (content or "").splitlines()
    headings = _scan_headings(lines)
    target = _pick_target_level(headings)
    if target is None:
        return _paragraph_units(content)

    units: list[dict] = []
    section = ""
    current = None

    def flush(end_idx: int):
        nonlocal current
        if current is None:
            return
        body = "\n".join(lines[current["start"]:end_idx]).strip()
        body = re.sub(r"\n{3,}", "\n\n", body)
        units.append({
            "index": len(units),
            "title": current["title"],
            "section": current["section"],
            "content": body,
        })
        current = None

    for h_idx, level, title in headings:
        if level < target:
            flush(h_idx)
            section = title if level >= 2 else ""
            continue
        if level == target:
            flush(h_idx)
            current = {"title": title, "section": section, "start": h_idx + 1}
    flush(len(lines))
    return units or _paragraph_units(content)


# ---------- BM25 关键词召回 ----------

_TOKEN_OK = re.compile(r"[a-z0-9\u4e00-\u9fff]")
_LATIN_OR_CJK = re.compile(r"[a-z0-9][a-z0-9+#._-]*|[\u4e00-\u9fff]+")

_STOPWORDS = {
    "的", "了", "和", "是", "在", "有", "与", "及", "或", "而", "把", "被", "对", "为",
    "等", "中", "上", "下", "里", "后", "前", "时", "时候", "个", "种", "次",
    "什么", "怎么", "如何", "为什么", "哪些", "哪个", "是否", "请问", "一下", "说一下",
    "讲一下", "介绍一下", "吗", "呢", "啊", "吧", "呀", "一个", "一种", "可以", "能", "会",
    "要", "就", "都", "也", "很", "这", "那", "这个", "那个", "以及", "或者", "如果",
    "那么", "因为", "所以", "但是", "不过", "然后", "进行", "关于", "对于", "通过",
    "使用", "比如", "例如", "其", "之", "于", "以", "并", "且", "但", "the", "a", "an",
    "of", "to", "in", "on", "for", "and", "or", "is", "are", "what", "how", "why",
}


def tokenize(text: str) -> list[str]:
    """中英文分词：jieba 优先；没装时拉丁整词 + 中文 bigram 兜底。"""
    text = (text or "").lower()
    if not text.strip():
        return []
    if jieba is not None:
        raw = jieba.lcut(text)
    else:
        raw = []
        for match in _LATIN_OR_CJK.finditer(text):
            token = match.group(0)
            if re.match(r"[a-z0-9]", token):
                raw.append(token)
            elif len(token) == 1:
                raw.append(token)
            else:
                raw.extend(token[i:i + 2] for i in range(len(token) - 1))
    out: list[str] = []
    for token in raw:
        token = token.strip()
        if not token or not _TOKEN_OK.search(token) or token in _STOPWORDS:
            continue
        out.append(token)
    return out


class BM25Index:
    """多字段加权 BM25：标题权重高、章节名权重低、正文权重 1。"""

    def __init__(self, docs: list[list[tuple[list[str], float]]],
                 k1: float = 1.5, b: float = 0.75):
        self.n = len(docs)
        self.k1 = k1
        self.b = b
        self.tfs: list[Counter] = []
        self.doc_lens: list[float] = []
        self.df: Counter = Counter()
        for fields in docs:
            tf: Counter = Counter()
            length = 0.0
            for tokens, weight in fields:
                length += len(tokens) * weight
                for token in tokens:
                    tf[token] += weight
            self.tfs.append(tf)
            self.doc_lens.append(length)
            for token in tf:
                self.df[token] += 1
        self.avgdl = (sum(self.doc_lens) / self.n) if self.n else 0.0

    def scores(self, query_tokens: list[str]) -> list[float]:
        out = [0.0] * self.n
        if not self.n or not query_tokens:
            return out
        query = Counter(query_tokens)
        avgdl = self.avgdl or 1.0
        for term, qtf in query.items():
            df = self.df.get(term, 0)
            if not df:
                continue
            idf = math.log(1 + (self.n - df + 0.5) / (df + 0.5))
            for i, tf in enumerate(self.tfs):
                freq = tf.get(term, 0.0)
                if not freq:
                    continue
                dl = self.doc_lens[i] or 1.0
                denom = freq + self.k1 * (1 - self.b + self.b * dl / avgdl)
                out[i] += idf * qtf * (freq * (self.k1 + 1) / denom)
        return out


_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[list[dict], BM25Index]] = {}
_CACHE_ORDER: list[str] = []
# 分类 / 全局范围的切块索引缓存：值与单篇不同，多存一份「每篇的题目」用于聚合向量。
_SCOPE_CACHE: dict[str, tuple[list[dict], BM25Index, list[dict]]] = {}
_SCOPE_CACHE_ORDER: list[str] = []

# ---------- 分词结果磁盘缓存 ----------
# jieba 切 90 篇总结（约 80 万 token）要 9 秒上下，且进程重启后内存索引全部丢失。
# 按每篇正文 hash 把题目 / 正文 / 章节的 token 列表落到 data/cache，重启后直接读盘
# （约 0.13s），再按缓存 token 重建 BM25（约 0.6s），正文改动只重切改动的那篇。
TOKEN_CACHE_VERSION = 1
_TOKEN_LOCK = threading.Lock()
_TOKEN_CACHE: dict[str, list[tuple[list[str], list[str], list[str]]]] | None = None
_TOKEN_DIRTY = False


def _token_cache_path() -> Path:
    kind = "jieba" if jieba is not None else "bigram"
    # 跟着当前数据库走：正式库落在 data/cache，测试的临时库落在各自临时目录，互不污染
    try:
        cache_dir = Path(_db_module.DB_PATH).parent / "cache"
    except Exception:  # noqa: BLE001
        cache_dir = ROOT / "data" / "cache"
    return cache_dir / f"rag_tokens_v{TOKEN_CACHE_VERSION}_{kind}.pkl"


def _content_hash(content: str) -> str:
    return hashlib.sha1((content or "").encode("utf-8")).hexdigest()


def _load_token_cache() -> dict[str, list[tuple[list[str], list[str], list[str]]]]:
    """懒加载磁盘分词缓存；文件缺失 / 版本不符 / 损坏时退回空字典（下次重切并重写）。"""
    global _TOKEN_CACHE
    if _TOKEN_CACHE is not None:
        return _TOKEN_CACHE
    with _TOKEN_LOCK:
        if _TOKEN_CACHE is not None:
            return _TOKEN_CACHE
        entries: dict = {}
        path = _token_cache_path()
        try:
            if path.exists():
                with open(path, "rb") as fh:
                    raw = pickle.load(fh)
                if (isinstance(raw, dict) and raw.get("v") == TOKEN_CACHE_VERSION
                        and isinstance(raw.get("entries"), dict)):
                    entries = raw["entries"]
        except Exception:  # noqa: BLE001
            logger.warning("读取 RAG 分词缓存失败，将重新建立：%s", path, exc_info=True)
        _TOKEN_CACHE = entries
        return _TOKEN_CACHE


def _save_token_cache() -> None:
    """把新增的分词结果写回磁盘（先写临时文件再原子替换，失败不影响检索）。"""
    global _TOKEN_DIRTY
    with _TOKEN_LOCK:
        if not _TOKEN_DIRTY or _TOKEN_CACHE is None:
            return
        snapshot = dict(_TOKEN_CACHE)
        _TOKEN_DIRTY = False
    path = _token_cache_path()
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "wb") as fh:
            pickle.dump({"v": TOKEN_CACHE_VERSION, "entries": snapshot}, fh,
                        protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        logger.warning("写入 RAG 分词缓存失败：%s", path, exc_info=True)
        with _TOKEN_LOCK:
            _TOKEN_DIRTY = True
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _tokens_for_units(content: str, units: list[dict]) -> list[tuple[list[str], list[str], list[str]]]:
    """取一篇总结各题的 (标题 token, 正文 token, 章节 token)；未命中时切词并记缓存。"""
    global _TOKEN_DIRTY
    digest = _content_hash(content)
    cache = _load_token_cache()
    with _TOKEN_LOCK:
        cached = cache.get(digest)
    if cached is not None and len(cached) == len(units):
        return cached
    rows = [(tokenize(unit.get("title") or ""), tokenize(unit.get("content") or ""),
             tokenize(unit.get("section") or "")) for unit in units]
    with _TOKEN_LOCK:
        cache[digest] = rows
        _TOKEN_DIRTY = True
    return rows


def _unit_fields(unit: dict, include_summary_title: bool = False) -> list:
    fields = [(tokenize(unit["title"]), 2.0), (tokenize(unit["content"]), 1.0)]
    if unit.get("section"):
        fields.append((tokenize(unit["section"]), 0.5))
    if include_summary_title and unit.get("summary_title"):
        # 分类 / 全局检索时把来源总结标题也作为一路弱加权字段，方便按篇名定位。
        fields.append((tokenize(unit["summary_title"]), 1.0))
    return fields


def _fields_from_tokens(row: tuple, unit: dict,
                        include_summary_title: bool = False) -> list:
    title_tokens, content_tokens, section_tokens = row
    fields = [(title_tokens, 2.0), (content_tokens, 1.0)]
    if section_tokens:
        fields.append((section_tokens, 0.5))
    if include_summary_title and unit.get("summary_title"):
        fields.append((tokenize(unit["summary_title"]), 1.0))
    return fields


def analyze(content: str) -> tuple[list[dict], BM25Index]:
    """切块 + 建 BM25 索引；按正文 hash 缓存在进程内（最多 16 篇）。"""
    key = _content_hash(content)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None:
            return cached
    units = parse_units(content)
    token_rows = _tokens_for_units(content, units)
    docs = [_fields_from_tokens(row, unit) for unit, row in zip(units, token_rows)]
    index = BM25Index(docs)
    _save_token_cache()
    with _CACHE_LOCK:
        _CACHE[key] = (units, index)
        _CACHE_ORDER.append(key)
        while len(_CACHE_ORDER) > MAX_CACHE:
            old = _CACHE_ORDER.pop(0)
            _CACHE.pop(old, None)
    return units, index


def _scope_key(corpus: list[dict]) -> str:
    parts = [f"{item.get('id')}:{_content_hash(item.get('content') or '')}" for item in corpus]
    return hashlib.sha1(("scope:" + "|".join(parts)).encode("utf-8")).hexdigest()


def analyze_scope(corpus: list[dict], include_source: bool = True):
    """把范围内多篇总结切成统一的题目列表并建一份跨篇 BM25 索引。

    返回 (units, index, per_summary)：
    - units：跨篇题目的连续列表，每项带 summary_id / summary_title（含来源时）；
    - index：按全部题目建的 BM25；
    - per_summary：[{summary, units}]，供按篇读取 / 聚合向量缓存。
    结果按范围内各篇 id + 正文 hash 缓存在进程内。
    """
    key = _scope_key(corpus)
    with _CACHE_LOCK:
        cached = _SCOPE_CACHE.get(key)
        if cached is not None:
            return cached
    units: list[dict] = []
    per_summary: list[dict] = []
    docs: list[list] = []
    for summary in corpus:
        content = summary.get("content") or ""
        sub_units = parse_units(content)
        token_rows = _tokens_for_units(content, sub_units)
        for unit, row in zip(sub_units, token_rows):
            item = dict(unit)
            if include_source:
                item["summary_id"] = summary.get("id")
                item["summary_title"] = summary.get("title") or ""
                item["category_name"] = summary.get("category_name") or ""
            units.append(item)
            docs.append(_fields_from_tokens(row, item,
                                            include_summary_title=include_source))
        per_summary.append({"summary": summary, "units": sub_units})
    index = BM25Index(docs)
    _save_token_cache()
    with _CACHE_LOCK:
        _SCOPE_CACHE[key] = (units, index, per_summary)
        _SCOPE_CACHE_ORDER.append(key)
        while len(_SCOPE_CACHE_ORDER) > MAX_CACHE:
            old = _SCOPE_CACHE_ORDER.pop(0)
            _SCOPE_CACHE.pop(old, None)
    return units, index, per_summary


def warmup() -> None:
    """服务启动后在后台预热：读入分词磁盘缓存、初始化 jieba、加载本地 bge-m3。

    只做资源准备，不依赖数据库；首次召回仍按需构建 BM25 / 向量矩阵，但不再等
    模型冷加载与整库切词。未安装向量依赖或模型缺失时静默跳过（不影响 BM25）。
    """
    try:
        _load_token_cache()
        if jieba is not None:
            try:
                jieba.initialize()
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        logger.warning("RAG 分词缓存预热失败", exc_info=True)
    try:
        _load_model()
        logger.info("RAG 预热完成：分词缓存与本地 bge-m3 已就绪")
    except RagError as exc:
        logger.info("RAG 预热跳过本地向量模型：%s", exc)
    except Exception:  # noqa: BLE001
        logger.warning("RAG 预热加载本地向量模型失败", exc_info=True)


# ---------- bge-m3 本地向量召回 ----------

_MODEL_LOCK = threading.Lock()
_MODEL = None  # (tokenizer, model)


def model_dir() -> Path:
    raw = (os.environ.get("SUMMARY_RAG_MODEL_DIR") or "").strip()
    return Path(raw) if raw else MODEL_DIR_DEFAULT


def _load_model():
    global _MODEL
    if _MODEL is not None:
        return _MODEL
    with _MODEL_LOCK:
        if _MODEL is not None:
            return _MODEL
        path = model_dir()
        weights = [name for name in ("pytorch_model.bin", "model.safetensors")
                   if (path / name).exists()]
        if not (path / "config.json").exists() or not weights:
            raise RagError(f"本地 bge-m3 模型未就绪：{path} 缺少模型文件")
        try:
            import torch  # noqa: F401
            from transformers import AutoModel, AutoTokenizer
            from transformers.utils import logging as hf_logging
            hf_logging.set_verbosity_error()
            hf_logging.disable_progress_bar()
        except Exception as exc:  # noqa: BLE001
            raise RagError("缺少本地向量依赖（torch / transformers），请先安装") from exc
        try:
            tokenizer = AutoTokenizer.from_pretrained(str(path), local_files_only=True)
            model = AutoModel.from_pretrained(str(path), local_files_only=True)
            model.eval()
        except Exception as exc:  # noqa: BLE001
            raise RagError(f"加载本地 bge-m3 失败：{exc}") from exc
        _MODEL = (tokenizer, model)
        logger.info("本地 bge-m3 已加载：%s", path)
        return _MODEL


def embed_texts(texts: list[str]) -> np.ndarray:
    """本地 bge-m3 编码：CLS 池化 + L2 归一化，返回 (n, dim) float32。"""
    if not texts:
        return np.zeros((0, 0), dtype=np.float32)
    tokenizer, model = _load_model()
    import torch

    rows = []
    with torch.no_grad():
        for start in range(0, len(texts), EMBED_BATCH):
            batch = texts[start:start + EMBED_BATCH]
            encoded = tokenizer(batch, padding=True, truncation=True,
                                max_length=EMBED_MAX_LENGTH, return_tensors="pt")
            output = model(**encoded)
            emb = output.last_hidden_state[:, 0]
            emb = torch.nn.functional.normalize(emb, p=2, dim=1)
            rows.append(emb.cpu().numpy().astype(np.float32))
    return np.vstack(rows) if rows else np.zeros((0, 0), dtype=np.float32)


_QUESTION_HINT = re.compile(
    r"[?？]|什么|怎么|如何|为什么|为何|哪些|哪个|区别|原理|是否|吗|呢|讲讲|讲一讲|说说|"
    r"了解|介绍|对比|优缺点|场景|实现|流程|过程"
)


def _unit_embed_text(unit: dict) -> str:
    """送去 bge-m3 的题目文本：问句式标题只编码标题；主题式标题补开头正文。"""
    title = unit.get("title") or ""
    section = unit.get("section") or ""
    body = unit.get("content") or ""
    if _QUESTION_HINT.search(title):
        return title[:EMBED_TEXT_CHARS]
    head = f"{section} / {title}" if section else title
    return f"{head}\n{body}"[:EMBED_TEXT_CHARS]


def _vectors_for(summary_id: int, content: str, units: list[dict]) -> np.ndarray:
    """取该篇总结的题目向量矩阵：缓存命中直接读，过期或缺失时本地重算并落库。"""
    digest = _content_hash(content)
    with db() as conn:
        row = conn.execute(
            "SELECT content_hash, model, dim, count, vecs FROM summary_rag_index "
            "WHERE summary_id = ?", (summary_id,),
        ).fetchone()
    if (row is not None and row["content_hash"] == digest
            and row["model"] == MODEL_KEY and row["count"] == len(units)):
        matrix = np.frombuffer(row["vecs"], dtype=np.float32)
        if matrix.size == row["count"] * row["dim"] and row["dim"] > 0:
            return matrix.reshape(row["count"], row["dim"]).copy()
    matrix = embed_texts([_unit_embed_text(unit) for unit in units])
    if matrix.ndim != 2 or matrix.shape[0] != len(units):
        raise RagError("本地向量模型返回的向量数量与题目数不一致")
    with db() as conn:
        conn.execute(
            "INSERT INTO summary_rag_index (summary_id, content_hash, model, dim, "
            "count, vecs, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(summary_id) DO UPDATE SET "
            "content_hash = excluded.content_hash, model = excluded.model, "
            "dim = excluded.dim, count = excluded.count, "
            "vecs = excluded.vecs, updated_at = excluded.updated_at",
            (summary_id, digest, MODEL_KEY, int(matrix.shape[1]), len(units),
             matrix.astype(np.float32).tobytes(), now()),
        )
    return matrix


def _vectors_for_scope(per_summary: list[dict]) -> np.ndarray:
    """跨篇题目向量矩阵：每篇仍走自己的 summary_rag_index 缓存。

    缺失 / 过期的篇目先合并成一批送本地编码，再分别切回各篇的矩阵落库，
    这样分类 / 全局检索第一次只加载一次模型、之后逐篇命中缓存。
    """
    if not per_summary:
        return np.zeros((0, 0), dtype=np.float32)
    ids = [item["summary"].get("id") for item in per_summary]
    rows: dict[int, object] = {}
    if ids:
        with db() as conn:
            placeholders = ",".join("?" for _ in ids)
            for row in conn.execute(
                "SELECT summary_id, content_hash, model, dim, count, vecs "
                f"FROM summary_rag_index WHERE summary_id IN ({placeholders})",
                ids,
            ).fetchall():
                rows[row["summary_id"]] = row

    matrices: list = [None] * len(per_summary)
    missing: list[tuple] = []
    missing_texts: list[str] = []
    for idx, item in enumerate(per_summary):
        summary = item["summary"]
        sub_units = item["units"]
        summary_id = summary.get("id")
        content = summary.get("content") or ""
        digest = _content_hash(content)
        row = rows.get(summary_id)
        if (row is not None and row["content_hash"] == digest
                and row["model"] == MODEL_KEY and row["count"] == len(sub_units)):
            matrix = np.frombuffer(row["vecs"], dtype=np.float32)
            if matrix.size == row["count"] * row["dim"] and row["dim"] > 0:
                matrices[idx] = matrix.reshape(row["count"], row["dim"]).copy()
                continue
        start = len(missing_texts)
        texts = [_unit_embed_text(unit) for unit in sub_units]
        missing_texts.extend(texts)
        missing.append((idx, summary_id, digest, start, len(texts)))

    if missing_texts:
        all_matrix = embed_texts(missing_texts)
        if all_matrix.ndim != 2 or all_matrix.shape[0] != len(missing_texts):
            raise RagError("本地向量模型返回的向量数量与题目数不一致")
        with db() as conn:
            for idx, summary_id, digest, start, size in missing:
                mat = all_matrix[start:start + size].astype(np.float32)
                matrices[idx] = mat
                if not size:
                    continue
                conn.execute(
                    "INSERT INTO summary_rag_index (summary_id, content_hash, model, dim, "
                    "count, vecs, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(summary_id) DO UPDATE SET "
                    "content_hash = excluded.content_hash, model = excluded.model, "
                    "dim = excluded.dim, count = excluded.count, "
                    "vecs = excluded.vecs, updated_at = excluded.updated_at",
                    (summary_id, digest, MODEL_KEY, int(mat.shape[1]), size,
                     mat.tobytes(), now()),
                )
    non_empty = [m for m in matrices if m is not None and m.size]
    if not non_empty:
        return np.zeros((0, 0), dtype=np.float32)
    return np.vstack(non_empty)


# ---------- 检索入口 ----------

def _ranked(scores: list[float]) -> list[int]:
    return sorted(range(len(scores)), key=lambda i: (-scores[i], i))


def _retrieve_from_units(units: list[dict], index: BM25Index, query: str, mode: str,
                         top_k: int, vector_matrix_fn,
                         include_source: bool = False) -> list[dict]:
    """在已经切好题的 units + BM25 上执行指定策略，返回 TOP-K 结果。"""
    bm25_scores = None
    vector_scores = None
    if mode in ("keyword", "hybrid"):
        bm25_scores = index.scores(tokenize(query))
    if mode in ("vector", "hybrid"):
        matrix = vector_matrix_fn()
        query_vec = embed_texts([query])[0]
        vector_scores = (matrix @ query_vec).astype(float).tolist()

    if mode == "keyword":
        order = _ranked(bm25_scores)
        score_of = lambda idx: bm25_scores[idx]  # noqa: E731
    elif mode == "vector":
        order = _ranked(vector_scores)
        score_of = lambda idx: vector_scores[idx]  # noqa: E731
    else:
        rank_bm25 = {idx: rank + 1 for rank, idx in enumerate(_ranked(bm25_scores))}
        rank_vec = {idx: rank + 1 for rank, idx in enumerate(_ranked(vector_scores))}
        fused = [1.0 / (RRF_K + rank_bm25[i]) + 1.0 / (RRF_K + rank_vec[i])
                 for i in range(len(units))]
        order = sorted(range(len(units)),
                       key=lambda i: (-fused[i], -vector_scores[i], -bm25_scores[i], i))
        score_of = lambda idx: fused[idx]  # noqa: E731

    results: list[dict] = []
    for rank, idx in enumerate(order[:top_k], 1):
        unit = units[idx]
        item = {
            "mode": mode,
            "mode_label": MODE_LABELS.get(mode, mode),
            "rank": rank,
            "index": unit["index"],
            "title": unit["title"],
            "section": unit.get("section") or "",
            "content": unit.get("content") or "",
            "score": round(float(score_of(idx)), 6),
            "bm25": round(float(bm25_scores[idx]), 4) if bm25_scores is not None else None,
            "vector": round(float(vector_scores[idx]), 4) if vector_scores is not None else None,
            "units_total": len(units),
        }
        if include_source and unit.get("summary_id") is not None:
            item["summary_id"] = unit["summary_id"]
            item["summary_title"] = unit.get("summary_title") or ""
            item["category_name"] = unit.get("category_name") or ""
        results.append(item)
    return results


def retrieve_top(summary_id: int, content: str, query: str, mode: str,
                 top_k: int = DEFAULT_TOP_K) -> list[dict]:
    """单篇总结按指定策略召回 TOP-K 题目；返回按得分排序的完整结果（含正文）。

    结果按相关度从高到低排列，每项带 rank（从 1 开始）；题目不足 K 道时
    只返回实际存在的题目。
    """
    mode = mode if mode in RAG_MODES else "hybrid"
    top_k = normalize_top_k(top_k)
    query = (query or "").strip()
    if not query:
        raise RagError("问题为空，无法召回")
    units, index = analyze(content)
    if not units:
        raise RagError("这篇总结没有可召回的题目内容")
    return _retrieve_from_units(
        units, index, query, mode, top_k,
        lambda: _vectors_for(summary_id, content, units),
    )


def retrieve_scope(corpus: list[dict], query: str, mode: str,
                   top_k: int = DEFAULT_TOP_K,
                   scope_type: str = "category") -> list[dict]:
    """分类 / 全局范围按指定策略召回 TOP-K 题目。

    corpus 是 [{id, title, content, ...}]（范围内全部总结）。每道召回结果带
    summary_id / summary_title 标明来自哪篇总结；向量仍按篇读取 / 回写缓存。
    """
    mode = mode if mode in RAG_MODES else "hybrid"
    top_k = normalize_top_k(top_k)
    query = (query or "").strip()
    if not query:
        raise RagError("问题为空，无法召回")
    if not corpus:
        raise RagError("检索范围内还没有知识总结")
    include_source = scope_type != "summary"
    units, index, per_summary = analyze_scope(corpus, include_source=include_source)
    if not units:
        raise RagError("检索范围内的知识总结没有可召回的题目内容")
    return _retrieve_from_units(
        units, index, query, mode, top_k,
        lambda: _vectors_for_scope(per_summary),
        include_source=include_source,
    )


def retrieve(summary_id: int, content: str, query: str, mode: str) -> dict:
    """按指定策略召回 TOP1 题目；返回含正文的完整结果（旧调用方与测试用）。"""
    return retrieve_top(summary_id, content, query, mode, 1)[0]


def citation(result: dict) -> dict:
    """引用信息（不含正文）：模式、题目、章节、分数等元数据。"""
    cite = {
        "mode": result.get("mode") or "",
        "mode_label": result.get("mode_label") or "",
        "rank": result.get("rank", 1),
        "index": result.get("index", 0),
        "title": result.get("title") or "",
        "section": result.get("section") or "",
        "score": result.get("score", 0),
        "bm25": result.get("bm25"),
        "vector": result.get("vector"),
        "units_total": result.get("units_total", 0),
    }
    if result.get("summary_id") is not None:
        cite["summary_id"] = result["summary_id"]
        cite["summary_title"] = result.get("summary_title") or ""
        cite["category_name"] = result.get("category_name") or ""
    return cite


def retrieval_status(summary_id: int, content: str, mode: str) -> str:
    """给前端「正在思考…」提示用的状态文案：区分命中缓存与首次建向量索引。"""
    if mode == "keyword":
        return "正在用 BM25 关键词召回题目…"
    units, _ = analyze(content)
    digest = _content_hash(content)
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT content_hash, model, count FROM summary_rag_index WHERE summary_id = ?",
                (summary_id,),
            ).fetchone()
    except Exception:  # noqa: BLE001
        row = None
    cached = (row is not None and row["content_hash"] == digest
              and row["model"] == MODEL_KEY and row["count"] == len(units))
    if cached:
        return "正在用本地 bge-m3 向量召回题目…"
    return (f"首次向量召回：正在本地编码本文 {len(units)} 道题"
            "（约 10–20 秒，之后会缓存）…")


def _format_wait(seconds: int) -> str:
    if seconds < 60:
        return f"约 {max(5, seconds)} 秒"
    minutes = max(1, round(seconds / 60))
    return f"约 {minutes} 分钟"


def scope_retrieval_status(corpus: list[dict], mode: str,
                           scope_label: str = "当前范围") -> str:
    """分类 / 全局范围的状态文案：告知涉及多少篇、多少题、是否首次编码。"""
    if mode == "keyword":
        return f"正在用 BM25 关键词召回{scope_label}的题目…"
    units, _, per_summary = analyze_scope(corpus, include_source=True)
    total_units = len(units)
    if not per_summary:
        return f"正在召回{scope_label}的题目…"
    ids = [item["summary"].get("id") for item in per_summary]
    rows: dict = {}
    try:
        with db() as conn:
            placeholders = ",".join("?" for _ in ids)
            for row in conn.execute(
                "SELECT summary_id, content_hash, model, count FROM summary_rag_index "
                f"WHERE summary_id IN ({placeholders})",
                ids,
            ).fetchall():
                rows[row["summary_id"]] = row
    except Exception:  # noqa: BLE001
        rows = {}
    missing_summaries = 0
    missing_units = 0
    for item in per_summary:
        summary = item["summary"]
        sub_units = item["units"]
        if not sub_units:
            continue
        digest = _content_hash(summary.get("content") or "")
        row = rows.get(summary.get("id"))
        cached = (row is not None and row["content_hash"] == digest
                  and row["model"] == MODEL_KEY and row["count"] == len(sub_units))
        if not cached:
            missing_summaries += 1
            missing_units += len(sub_units)
    if not missing_units:
        return (f"正在用本地 bge-m3 向量召回 {len(per_summary)} 篇总结的 "
                f"{total_units} 道题…")
    wait = _format_wait(int(missing_units * 0.12))
    return (f"首次向量召回：正在本地编码 {missing_summaries} 篇总结的 "
            f"{missing_units} 道题（{wait}，之后会按篇缓存）…")


def warm_summary(summary_id: int, content: str) -> int:
    """预热一篇总结的向量索引（本地编码，不调 API）；返回题目数。"""
    units, _ = analyze(content)
    if not units:
        return 0
    _vectors_for(summary_id, content, units)
    return len(units)


def warm_all() -> dict:
    """预热所有知识总结的向量索引，供评测 / 启动前批量准备。"""
    with db() as conn:
        rows = conn.execute("SELECT id, content FROM knowledge_summaries ORDER BY id").fetchall()
    units = 0
    for row in rows:
        units += warm_summary(row["id"], row["content"])
    return {"summaries": len(rows), "units": units}


if __name__ == "__main__":
    import sys

    if "--warm-all" in sys.argv:
        from .db import init_db

        init_db()
        print(warm_all())
