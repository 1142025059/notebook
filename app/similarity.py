"""题目相似度：按分类检索「和这道题像不像」的其他题。

两套索引，互相独立、各自维护：

- 关键词索引：只依赖题干文本，纯本地计算，随时可重建，不花钱；
- 语义索引：依赖「AI 配置」里配好的向量模型（/embeddings），
  一次调用生成一批向量，结果按题缓存在库里。

检索范围按分类隔离：Redis 的题只在 Redis 里找相似的，不会跨到 MySQL。
分类本身就是一个强先验——同一个分类下的题天然共享术语，跨分类比相似度
噪声太大（实测「MySQL 和 Redis 的区别」会同时命中两边）。

索引只做缓存用，不是唯一真相：关键词索引里缺失或题干已改动的题，检索时
现场补算（本地分词，毫秒级），所以搜索结果永远是对的；「已维护」数字只表示
哪些题已经预计算好、不用现场算。语义索引没法现场补（要先调模型），
所以未覆盖的题在语义这一路上直接缺席——这正是配置页要显示覆盖率的原因。
"""

import hashlib
import math
import re
from array import array

from .db import db, now

# ---------- 分词 ----------

_LATIN = re.compile(r"[a-z][a-z0-9+#._-]*")
_CJK = re.compile(r"[\u4e00-\u9fff]")

# 题干里的疑问壳：切词前先摘掉。不摘的话「如何处理」会被切成 如何/何处/处理，
# 「何处」这种跨词碎片会把两道无关的题拉近；而「如何」「有什么」这类词几乎
# 每道题都有，留着只会稀释真正的区分词。
_SHELL = sorted({
    "是什么", "有什么", "有哪些", "为什么", "怎么样", "怎么回事", "什么样",
    "什么是", "什么叫", "什么",
    "如何", "怎么", "哪些", "哪个", "是否", "请问",
    "简述", "说一下", "讲一下", "讲讲", "介绍一下", "介绍下", "谈谈", "聊聊",
    "有什么区别", "的区别", "区别", "异同",
    "吗", "呢", "的", "和", "与", "及",
}, key=len, reverse=True)


def tokenize(title: str) -> list:
    """题干 → 词表。中文按字符 bigram，拉丁串（Redis / B+ / AOF）整词保留。

    拉丁串必须整词保留：拆成 re/ed/di/is 之后既丢了语义，又会和别的词撞碎片。
    """
    text = (title or "").lower()
    for phrase in _SHELL:
        if phrase in text:
            text = text.replace(phrase, " ")
    latin = _LATIN.findall(text)
    cjk = "".join(_CJK.findall(text))
    grams = [cjk[i:i + 2] for i in range(len(cjk) - 1)]
    return latin + grams


def title_hash(title: str) -> str:
    """题干指纹：索引里存一份，和当前题干对不上就说明这条索引过期了。"""
    return hashlib.sha1((title or "").strip().encode("utf-8")).hexdigest()[:16]


# ---------- 打分 ----------

# 两路信号各自有阈值，因为它们的量纲不一样：字面余弦撞到 0.65 已经基本是
# 同一道题换个说法，而向量余弦 0.75 往往只是同一主题。混合成一个分数会
# 把两套量纲糊在一起，所以分别判档，取更确定的那个结论。
DUP_KEYWORD = 0.65
RELATED_KEYWORD = 0.40
DUP_VECTOR = 0.90
RELATED_VECTOR = 0.72

# 一次请求带几道题去生成向量：太小浪费往返，太大容易撞到接口的批量上限
EMBED_BATCH = 8

LABEL_DUPLICATE = "duplicate"
LABEL_RELATED = "related"
LABEL_WEAK = "weak"

LABELS = {
    LABEL_DUPLICATE: "疑似重复",
    LABEL_RELATED: "同知识点",
    LABEL_WEAK: "弱相关",
}


def _tfidf(tokens: list, df: dict, n: int) -> dict:
    """词频 × 逆文档频率；tf 取 1+log，压一下重复词的主导作用。"""
    tf = {}
    for token in tokens:
        tf[token] = tf.get(token, 0) + 1
    return {
        token: (1 + math.log(count)) * math.log((n + 1) / (df.get(token, 0) + 0.5))
        for token, count in tf.items()
    }


def _cosine(a: dict, b: dict) -> float:
    if not a or not b:
        return 0.0
    dot = sum(weight * b.get(token, 0.0) for token, weight in a.items())
    na = math.sqrt(sum(weight * weight for weight in a.values()))
    nb = math.sqrt(sum(weight * weight for weight in b.values()))
    return dot / (na * nb) if na and nb else 0.0


def _pack(vec) -> bytes:
    """float32 连续存储：同样的题量只占 float64 的一半，精度对余弦足够。"""
    return array("f", [float(x) for x in vec]).tobytes()


def _unpack(blob: bytes) -> array:
    arr = array("f")
    arr.frombytes(blob)
    return arr


def _cosine_f32(a: array, b: array) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = math.fsum(x * y for x, y in zip(a, b))
    na = math.sqrt(math.fsum(x * x for x in a))
    nb = math.sqrt(math.fsum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


# ---------- 设置 ----------

SETTING_AUTO_KEYWORD = "similarity.auto_keyword"
SETTING_AUTO_VECTOR = "similarity.auto_vector"
SETTING_KW_LAST = "similarity.keyword_last_run"
SETTING_VEC_LAST = "similarity.vector_last_run"

DEFAULT_SETTINGS = {
    SETTING_AUTO_KEYWORD: "1",   # 关键词入库是本地计算，默认开着不花钱
    SETTING_AUTO_VECTOR: "0",    # 语义入库要调模型，默认关，由用户显式打开
}


def get_setting(conn, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return DEFAULT_SETTINGS.get(key, default)
    return row["value"]


def set_setting(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def auto_keyword_enabled(conn) -> bool:
    return get_setting(conn, SETTING_AUTO_KEYWORD) == "1"


def auto_vector_enabled(conn) -> bool:
    return get_setting(conn, SETTING_AUTO_VECTOR) == "1"


# ---------- 关键词索引 ----------

def index_keyword(conn, question_id: int, module_id: int, title: str) -> None:
    """写入 / 刷新一题的关键词索引（同一事务内即可，纯本地计算）。"""
    conn.execute(
        "INSERT INTO question_keyword_index "
        "(question_id, module_id, title_hash, tokens, updated_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(question_id) DO UPDATE SET "
        "module_id = excluded.module_id, title_hash = excluded.title_hash, "
        "tokens = excluded.tokens, updated_at = excluded.updated_at",
        (question_id, module_id, title_hash(title), " ".join(tokenize(title)), now()),
    )


def rebuild_keywords(conn) -> dict:
    """增量补关键词索引：只处理缺失和题干已改动的题。"""
    indexed = {
        row["question_id"]: row["title_hash"]
        for row in conn.execute(
            "SELECT question_id, title_hash FROM question_keyword_index"
        )
    }
    rows = conn.execute("SELECT id, module_id, title FROM questions").fetchall()
    updated = 0
    for row in rows:
        if indexed.get(row["id"]) == title_hash(row["title"]):
            continue
        index_keyword(conn, row["id"], row["module_id"], row["title"])
        updated += 1
    conn.execute("DELETE FROM question_keyword_index WHERE question_id NOT IN "
                 "(SELECT id FROM questions)")
    set_setting(conn, SETTING_KW_LAST, f"{now()}|{updated}")
    return {"updated": updated, "total": len(rows)}


# ---------- 语义索引 ----------

def embedding_model() -> tuple:
    """当前配置的向量模型；没配好返回 ("", "")。"""
    from .ai.llm import get_capability_configs

    for item in get_capability_configs("similarity_vector"):
        model = (item.get("model") or "").strip()
        base = (item.get("base_url") or "").strip()
        key = (item.get("api_key") or "").strip()
        if model and base and key:
            return model, item["provider_name"]
    return "", ""


def index_vectors(conn, limit: int = 400) -> dict:
    """增量生成语义索引：只处理缺失、题干改动或换了模型的题。

    一次请求带多道题（见 EMBED_BATCH），失败整批跳过并记下原因，
    不中断后面的题目——索引可以分几次慢慢补。
    """
    from .ai.llm import AIError, embed_texts, resolve_configs

    model, _ = embedding_model()
    if not model:
        return {"error": "还没有配置向量模型，请先到「AI 配置」完成「相似题向量模型」"}

    stored = {
        row["question_id"]: (row["title_hash"], row["model"])
        for row in conn.execute("SELECT question_id, title_hash, model FROM question_vector_index")
    }
    pending = [
        row for row in conn.execute("SELECT id, module_id, title FROM questions ORDER BY id")
        if stored.get(row["id"]) != (title_hash(row["title"]), model)
    ]
    if limit:
        pending = pending[:limit]
    if not pending:
        return {"updated": 0, "pending": 0, "model": model}

    updated = 0
    try:
        cfgs = resolve_configs("similarity_vector")
        for start in range(0, len(pending), EMBED_BATCH):
            chunk = pending[start:start + EMBED_BATCH]
            vectors = embed_texts([row["title"] for row in chunk], cfgs)
            ts = now()
            for row, vec in zip(chunk, vectors):
                conn.execute(
                    "INSERT INTO question_vector_index "
                    "(question_id, module_id, title_hash, model, dim, vec, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(question_id) DO UPDATE SET "
                    "module_id = excluded.module_id, title_hash = excluded.title_hash, "
                    "model = excluded.model, dim = excluded.dim, "
                    "vec = excluded.vec, updated_at = excluded.updated_at",
                    (row["id"], row["module_id"], title_hash(row["title"]), model,
                     len(vec), _pack(vec), ts),
                )
                updated += 1
            conn.commit()
    except AIError as exc:
        conn.execute("DELETE FROM question_vector_index WHERE question_id NOT IN "
                     "(SELECT id FROM questions)")
        set_setting(conn, SETTING_VEC_LAST, f"{now()}|{updated}")
        return {"error": str(exc), "updated": updated, "pending": len(pending), "model": model}

    conn.execute("DELETE FROM question_vector_index WHERE question_id NOT IN "
                 "(SELECT id FROM questions)")
    set_setting(conn, SETTING_VEC_LAST, f"{now()}|{updated}")
    return {"updated": updated, "pending": len(pending), "model": model}


# ---------- 状态统计 ----------

def _run_info(raw: str) -> dict:
    """把「时间|更新题数」拆成配置页要展示的两段。"""
    at, _, count = (raw or "").partition("|")
    return {"at": at, "count": count}


def stats(conn) -> dict:
    """总题数 + 两套索引各自覆盖了多少题（按「题干没变、模型没换」判定）。"""
    rows = conn.execute("SELECT id, title FROM questions").fetchall()
    keyword = {
        row["question_id"]: row["title_hash"]
        for row in conn.execute("SELECT question_id, title_hash FROM question_keyword_index")
    }
    vectors = {
        row["question_id"]: (row["title_hash"], row["model"])
        for row in conn.execute("SELECT question_id, title_hash, model FROM question_vector_index")
    }
    model, provider = embedding_model()
    keyword_ok = vector_ok = 0
    for row in rows:
        digest = title_hash(row["title"])
        if keyword.get(row["id"]) == digest:
            keyword_ok += 1
        if model and vectors.get(row["id"]) == (digest, model):
            vector_ok += 1
    return {
        "total": len(rows),
        "keyword_done": keyword_ok,
        "keyword_missing": len(rows) - keyword_ok,
        "vector_done": vector_ok,
        "vector_missing": len(rows) - vector_ok,
        "model": model,
        "provider": provider,
        "auto_keyword": auto_keyword_enabled(conn),
        "auto_vector": auto_vector_enabled(conn),
        "keyword_run": _run_info(get_setting(conn, SETTING_KW_LAST)),
        "vector_run": _run_info(get_setting(conn, SETTING_VEC_LAST)),
    }


# ---------- 检索 ----------

def _judge(keyword: float, vector: float | None) -> str:
    """按两路信号各自的阈值定档，取更确定的那个结论。"""
    if keyword >= DUP_KEYWORD:
        return LABEL_DUPLICATE
    if vector is not None and vector >= DUP_VECTOR:
        return LABEL_DUPLICATE
    if keyword >= RELATED_KEYWORD or (vector is not None and vector >= RELATED_VECTOR):
        return LABEL_RELATED
    return LABEL_WEAK


def search(conn, question_id: int, limit: int = 5) -> dict:
    """同分类内找最像的 limit 道题；返回分数、档位和两路子分。"""
    question = conn.execute(
        "SELECT id, module_id, title FROM questions WHERE id = ?", (question_id,)
    ).fetchone()
    if question is None:
        return {"ok": False, "error": "题目不存在"}

    pool = conn.execute(
        "SELECT id, title, status FROM questions "
        "WHERE module_id = ? AND id != ? ORDER BY id",
        (question["module_id"], question_id),
    ).fetchall()
    if not pool:
        return {"ok": True, "items": [], "candidates": 0, "keyword_covered": 0,
                "vector_covered": 0, "vector_model": "", "empty_reason": "分类里只有这一道题"}

    # ---- 字面 ----
    indexed = {
        row["question_id"]: row
        for row in conn.execute(
            "SELECT question_id, title_hash, tokens FROM question_keyword_index "
            "WHERE module_id = ?", (question["module_id"],)
        )
    }
    docs = []
    keyword_covered = 0
    for row in pool:
        entry = indexed.get(row["id"])
        if entry is not None and entry["title_hash"] == title_hash(row["title"]):
            docs.append((row, entry["tokens"].split()))
            keyword_covered += 1
        else:
            docs.append((row, tokenize(row["title"])))

    query_tokens = tokenize(question["title"])
    n = len(docs) + 1
    df = {}
    for _, tokens in docs:
        for token in set(tokens):
            df[token] = df.get(token, 0) + 1
    for token in set(query_tokens):
        df[token] = df.get(token, 0) + 1
    query_vec = _tfidf(query_tokens, df, n)
    keyword_scores = {
        row["id"]: _cosine(query_vec, _tfidf(tokens, df, n)) for row, tokens in docs
    }

    # ---- 语义 ----
    model, _ = embedding_model()
    vector_scores = {}
    vector_covered = 0
    if model:
        own = conn.execute(
            "SELECT title_hash, model, vec FROM question_vector_index WHERE question_id = ?",
            (question_id,),
        ).fetchone()
        if own is not None and own["model"] == model and own["title_hash"] == title_hash(question["title"]):
            own_vec = _unpack(own["vec"])
            titles = {row["id"]: row["title"] for row in pool}
            for row in conn.execute(
                "SELECT question_id, title_hash, vec FROM question_vector_index "
                "WHERE module_id = ? AND model = ?",
                (question["module_id"], model),
            ):
                candidate_id = row["question_id"]
                if candidate_id == question_id:
                    continue
                # 题干改过但还没来得及重算的向量不能用，否则比的是旧题干
                if row["title_hash"] != title_hash(titles.get(candidate_id, "")):
                    continue
                vector_scores[candidate_id] = max(0.0, _cosine_f32(own_vec, _unpack(row["vec"])))
        vector_covered = len(vector_scores)

    items = []
    for row, _ in docs:
        keyword = keyword_scores.get(row["id"], 0.0)
        vector = vector_scores.get(row["id"])
        score = max(keyword, vector) if vector is not None else keyword
        label = _judge(keyword, vector)
        items.append({
            "id": row["id"],
            "title": row["title"],
            "status": row["status"],
            "score": round(score, 3),
            "keyword": round(keyword, 3),
            "vector": round(vector, 3) if vector is not None else None,
            "label": label,
            "label_text": LABELS[label],
        })
    items.sort(key=lambda item: (-item["score"], item["id"]))
    items = items[:max(1, limit)]

    return {
        "ok": True,
        "items": items,
        "candidates": len(pool),
        "keyword_covered": keyword_covered,
        "vector_covered": vector_covered,
        "vector_model": model,
        "semantic_ready": bool(vector_scores),
    }


# ---------- 新建题目时的自动入库 ----------

def on_questions_saved(question_ids: list) -> None:
    """新建题目后的自动维护：按配置开关决定要不要立刻写进两套索引。

    用独立连接、在调用方事务提交之后执行——语义入库要调模型，不能把写锁
    一直攥在手里。任何失败都只记日志，绝不影响题目本身已经建好这件事。
    """
    ids = [int(qid) for qid in question_ids if qid]
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    want_vector = False
    try:
        with db() as conn:
            rows = conn.execute(
                f"SELECT id, module_id, title FROM questions WHERE id IN ({marks})", ids
            ).fetchall()
            if not rows:
                return
            if auto_keyword_enabled(conn):
                for row in rows:
                    index_keyword(conn, row["id"], row["module_id"], row["title"])
                set_setting(conn, SETTING_KW_LAST, f"{now()}|{len(rows)}")
            want_vector = auto_vector_enabled(conn)
        if want_vector and embedding_model()[0]:
            index_vectors(limit=len(ids))
    except Exception:  # noqa: BLE001 - 索引失败不该让新建题目失败
        import logging

        logging.getLogger(__name__).exception("新建题目后自动维护相似索引失败")
