"""题目相似度：按分类检索「和这道题像不像」的其他题。

两套索引，互相独立、各自维护：

- 关键词索引：只依赖题干文本，纯本地计算，随时可重建，不花钱；
- 语义索引：依赖本页配置的向量模型（/embeddings，全局配置复用「AI 配置」里已有的），
  一次调用生成一批向量，结果按题缓存在库里。

检索范围按分类隔离：Redis 的题只在 Redis 里找相似的，不会跨到 MySQL。
分类本身就是一个强先验——同一个分类下的题天然共享术语，跨分类比相似度
噪声太大（实测「MySQL 和 Redis 的区别」会同时命中两边）。

关键词这一路不是简单比字面，而是先把题干拆成三样东西再比：

- 实体（entity）：MCP / Redis / Function Calling 这类技术名词；
- 修饰词（modifier）：主从 / 同步 / 持久化 这类限定范围的词；
- 问法（aspect）：是什么 / 原理 / 如何 / 区别 / 场景 这类考察角度。

这么拆是为了解决「同一道题换个问法」的问题：「MCP 协议是什么？底层原理是
什么？」和「对 MCP 有哪些了解？」字面只共用一个 MCP，但后者问的是前者的
上位——实体相同、问法更宽，答案范围天然包含前者。只比字面余弦会把这种
关系判成两道无关的题。

索引只做缓存用，不是唯一真相：关键词索引里缺失或题干已改动的题，检索时
现场补算（本地分词，毫秒级），所以搜索结果永远是对的；「已维护」数字只表示
哪些题已经预计算好、不用现场算。语义索引没法现场补（要先调模型），
所以未覆盖的题在语义这一路上直接缺席——这正是配置页要显示覆盖率的原因。
"""

import hashlib
import json
import math
import re
import threading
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

# 问法（aspect）：题干里问的是哪个角度。命中即从文本里摘掉，只留下主题词。
# 顺序有意义：越具体的写法越靠前，先命中先摘（否则「底层原理」会被「原理」
# 之外更泛的规则先吃掉）。
_ASPECT_RULES = [
    (re.compile(r"底层原理|工作原理|实现原理|底层实现|基本原理"), "principle"),
    (re.compile(r"原理|机制|源码|架构|底层|实现"), "principle"),
    (re.compile(r"有什么区别|的区别|区别|差异|不同点|不同|对比|异同|比较|相比"), "diff"),
    (re.compile(r"优缺点|优点|缺点|优势|劣势|好处|坏处|局限|风险|坑"), "proscons"),
    (re.compile(r"应用场景|使用场景|场景|用途|用法|适用|什么时候用|作用"), "usage"),
    (re.compile(r"为什么|为何|原因|怎么会|凭什么"), "why"),
    (re.compile(r"如何|怎么|怎样|步骤|方法|方案|流程|处理|解决|方式|办法"), "how"),
    (re.compile(r"有哪些了解|有什么了解|了解多少|了解|理解|认识|熟悉|掌握|看法"), "concept"),
    (re.compile(r"是什么|什么是|什么叫|什么意思|含义|定义|概念|指的是"), "concept"),
    (re.compile(r"有哪些|包括|包含|列举|分为|种类|类型"), "list"),
    (re.compile(r"是否|有没有|能不能|可以吗"), "yesno"),
]

# 「宽问法」：问的是整体认知，不限定角度，答案范围天然覆盖具体问法。
# 「对 MCP 有哪些了解」覆盖「MCP 是什么」「MCP 原理是什么」，
# 但「MCP 与 Function Calling 的区别」它覆盖不了——那是并列实体的对比。
WIDE_ASPECTS = {"concept", "list"}


def tokenize(title: str) -> list:
    """题干 → 词表。中文按字符 bigram，拉丁串（Redis / B+ / AOF）整词保留。

    拉丁串必须整词保留：拆成 re/ed/di/is 之后既丢了语义，又会和别的词撞碎片。
    这是最基础的切法，检索用的是下面的 analyze()（会按全库统计滤掉跨词碎片）。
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


def _split(title: str) -> tuple:
    """题干 → (拉丁实体, 连续中文串, 问法列表)。

    问法和疑问壳都在这里摘掉，剩下的才是真正在比较的主题。
    摘的时候换成空格而不是直接删，避免左右两段汉字被拼成新词。
    """
    text = (title or "").lower()
    aspects = []
    for pattern, aspect in _ASPECT_RULES:
        if pattern.search(text):
            aspects.append(aspect)
            text = pattern.sub(" ", text)
    for phrase in _SHELL:
        if phrase in text:
            text = text.replace(phrase, " ")
    entities = [token for token in _LATIN.findall(text) if len(token) >= 2]
    cjk = "".join(_CJK.findall(text))
    return entities, cjk, aspects


# ---------- 语料统计（全库，缓存） ----------

# 中文按 bigram 切，最怕的是跨词边界的碎片：「协议底层原理」会切出
# 议底 / 层原 这种根本不是词的组合。它们在库里几乎不共现，却会占满分母、
# 把余弦拉低。用「内聚度」把它们揪出来：
#
#     cohesion(xy) = 共现次数 / min(左字次数, 右字次数)
#
# 词内的 bigram（协议 / 底层 / 原理）内聚度高，跨词边界的（议底 / 层原）
# 内聚度极低。低于阈值的直接丢弃。
COHESION_MIN = 0.15
# 只在全库出现过一次的组合：统计不可靠，要求内聚度更高才留
COHESION_RARE = 0.35

# 语料统计要按「全库」算，不是只在当前分类里算：分类内题目太少，
# 高频主题词的 IDF 会被压到接近 0——Agent 分类 5 道题里 4 道带 MCP，
# MCP 反而成了最不值钱的词，而它恰恰是最该被看重的。
_CORPUS = {}


def _corpus_key(conn) -> tuple:
    row = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(MAX(updated_at), '') AS t, "
        "COALESCE(SUM(LENGTH(title)), 0) AS s FROM questions"
    ).fetchone()
    return (row["n"], row["t"], row["s"])


def corpus(conn) -> dict:
    """全库统计：bigram 内聚度 + 每个 token 出现在多少道题里（df）。

    按题库指纹缓存，题库变了才重算（纯本地，一次几百道题是毫秒级）。
    """
    key = _corpus_key(conn)
    if _CORPUS.get("key") == key:
        return _CORPUS
    rows = conn.execute("SELECT title FROM questions").fetchall()
    char = {}
    gram = {}
    per_title = []
    for row in rows:
        entities, cjk, _ = _split(row["title"])
        for ch in cjk:
            char[ch] = char.get(ch, 0) + 1
        grams = {cjk[i:i + 2] for i in range(len(cjk) - 1)}
        for g in grams:
            gram[g] = gram.get(g, 0) + 1
        per_title.append((entities, grams))

    cohesion = {
        g: count / min(char.get(g[0], 0), char.get(g[1], 0))
        for g, count in gram.items()
    }
    df = {}
    for entities, grams in per_title:
        for token in set(entities) | {g for g in grams if _keep_gram(g, gram, cohesion)}:
            df[token] = df.get(token, 0) + 1

    _CORPUS.clear()
    _CORPUS.update({"key": key, "n": len(rows), "df": df,
                    "cohesion": cohesion, "gram": gram})
    return _CORPUS


def _keep_gram(g: str, gram: dict, cohesion: dict) -> bool:
    """这个 bigram 是不是一个词。

    只出现一次的组合（议底 / 过等）先看内聚度：内聚度不够高就一定是跨词碎片；
    出现多次的（协议 / 雪崩）哪怕内聚度一般也先留着，题库小的时候
    低频真词的统计本来就不稳，宁可多留一点也不要把真词误删。
    """
    score = cohesion.get(g, 0.0)
    if gram.get(g, 0) >= 2:
        return score >= COHESION_MIN
    return score >= COHESION_RARE


def analyze(title: str, corp: dict | None = None) -> dict:
    """题干 → {entities, modifiers, aspects}。

    没有任何语料时（corp=None）不做碎片过滤，退化成普通 bigram。
    """
    entities, cjk, aspects = _split(title)
    grams = [cjk[i:i + 2] for i in range(len(cjk) - 1)]
    if corp:
        grams = [g for g in grams if _keep_gram(g, corp["gram"], corp["cohesion"])]
    return {
        "entities": sorted(set(entities)),
        "modifiers": sorted(set(grams)),
        "aspects": sorted(set(aspects)),
    }


# 关键词索引里存的是 analyze() 的结果。格式变了就换版本号，
# 旧索引自动作废重建（检索时本来也会现场补算，结果不受影响）。
INDEX_VERSION = 2


def _pack_analysis(analysis: dict) -> str:
    return json.dumps({"v": INDEX_VERSION, **analysis}, ensure_ascii=False)


def _unpack_analysis(raw: str) -> dict | None:
    try:
        data = json.loads(raw or "")
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("v") != INDEX_VERSION:
        return None
    return {
        "entities": list(data.get("entities") or []),
        "modifiers": list(data.get("modifiers") or []),
        "aspects": list(data.get("aspects") or []),
    }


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

# 实体是「考的是哪个技术」，比修饰词更能决定两道题是不是一回事
ENTITY_BOOST = 1.5
IDF_FLOOR = 0.25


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


def _weights(analysis: dict, corp: dict) -> tuple:
    """实体和修饰词各算一份 IDF 权重。"""
    def idf(token: str) -> float:
        return max(IDF_FLOOR, math.log((corp["n"] + 1) / (corp["df"].get(token, 0) + 0.5)))

    entities = {token: idf(token) * ENTITY_BOOST for token in analysis["entities"]}
    modifiers = {token: idf(token) for token in analysis["modifiers"]}
    return entities, modifiers


def _weighted_jaccard(a: dict, b: dict) -> float:
    """加权 Jaccard：两边都完整时看重合度。"""
    if not a and not b:
        return 0.0
    keys = set(a) | set(b)
    num = sum(min(a.get(k, 0.0), b.get(k, 0.0)) for k in keys)
    den = sum(max(a.get(k, 0.0), b.get(k, 0.0)) for k in keys)
    return num / den if den else 0.0


def _weighted_overlap(a: dict, b: dict) -> float:
    """短的那一方被覆盖了多少。一边为空视为完全被覆盖：
    「对 MCP 有哪些了解」没有限定词，它本来就覆盖「MCP 协议 / 底层原理」。"""
    if not a or not b:
        return 1.0
    num = sum(min(a[k], b[k]) for k in set(a) & set(b))
    den = min(sum(a.values()), sum(b.values()))
    return num / den if den else 1.0


def aspect_compat(a: list, b: list) -> float:
    """两种问法兼容吗。

    宽问法（是什么 / 有哪些了解）天然覆盖具体角度，所以它和谁都兼容；
    两个互不相干的具体角度（原理 vs 区别）就要打折。
    """
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 0.9
    if not sa or not sb:
        return 0.75
    if sa == sb:
        return 1.0
    if sa & sb:
        return 0.9
    if sa <= WIDE_ASPECTS or sb <= WIDE_ASPECTS:
        return 0.85
    return 0.6


def _pair(qa: dict, qb: dict, corp: dict) -> dict:
    """两道题的字面相似度，以及「为什么像」的依据。"""
    ea, ma = _weights(qa, corp)
    eb, mb = _weights(qb, corp)
    topic = _weighted_jaccard({**ea, **ma}, {**eb, **mb})
    compat = aspect_compat(qa["aspects"], qb["aspects"])
    cover = _weighted_overlap(ma, mb)

    sa, sb = set(qa["entities"]), set(qb["entities"])
    if sa and sa == sb:
        # 同一个技术、问法兼容：短的一方被完全覆盖就算同一道题
        contain = compat * (0.35 + 0.65 * cover)
        kind = "same_entity"
    elif (sa or sb) and ma and mb:
        # 一方说得出实体、另一方只有中文表述：包含关系要打个折，避免
        # 「缓存雪崩是什么」和「缓存雪崩/穿透/击穿的区别」被当成重复。
        # 两边都得有限定词——有一方完全没有主题词时，覆盖率没有意义。
        contain = 0.55 * compat * (0.35 + 0.65 * cover)
        kind = "loose_contain"
    else:
        # 实体不同（并列的两个技术）不构成包含：「MCP 有哪些了解」
        # 覆盖不了「MCP 与 Function Calling 的区别」
        contain = 0.0
        kind = "different_entity"

    base = topic * compat
    return {
        "score": max(base, contain),
        "base": base,
        "contain": contain,
        "kind": kind,
        "cover": cover,
        "topic": topic,
    }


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
        (question_id, module_id, title_hash(title),
         _pack_analysis(analyze(title, corpus(conn))), now()),
    )


def rebuild_keywords(conn) -> dict:
    """增量补关键词索引：只处理缺失、题干已改动、索引格式过期的题。"""
    indexed = {
        row["question_id"]: (row["title_hash"], row["tokens"])
        for row in conn.execute(
            "SELECT question_id, title_hash, tokens FROM question_keyword_index"
        )
    }
    rows = conn.execute("SELECT id, module_id, title FROM questions").fetchall()
    updated = 0
    for row in rows:
        entry = indexed.get(row["id"])
        if (entry is not None and entry[0] == title_hash(row["title"])
                and _unpack_analysis(entry[1]) is not None):
            continue
        index_keyword(conn, row["id"], row["module_id"], row["title"])
        updated += 1
    conn.execute("DELETE FROM question_keyword_index WHERE question_id NOT IN "
                 "(SELECT id FROM questions)")
    set_setting(conn, SETTING_KW_LAST, f"{now()}|{updated}")
    return {"updated": updated, "total": len(rows)}


# ---------- 语义索引 ----------

# 送去 embedding 的文本不是原题干，而是「题干 + 主题 + 问法」。
# 原题干太短、又全是疑问壳，向量容易只学到「问的是什么句式」；
# 补上主题和问法，换个说法问的同一道题才拉得近。
EMBED_VERSION = 2


def embed_text(title: str, corp: dict) -> str:
    analysis = analyze(title, corp)
    topics = " ".join(analysis["entities"] + analysis["modifiers"])
    aspects = " ".join(analysis["aspects"])
    return f"{title}｜主题：{topics}｜问法：{aspects}"


def vector_key(model: str) -> str:
    """向量索引里存的「模型标识」：模型换了或 embedding 文本格式变了都算过期。"""
    return f"{model}#{EMBED_VERSION}"


def embedding_config() -> dict:
    """当前向量模型的那一条配置（含所引用的全局配置），没配置时返回空 dict。

    相似题只用得到一个向量模型，所以只取优先级最高的第一条。
    """
    from .ai.llm import get_capability_configs

    rows = get_capability_configs("similarity_vector")
    return rows[0] if rows else {}


def embedding_model() -> tuple:
    """当前配置的向量模型；没配好返回 ("", "")。"""
    cfg = embedding_config()
    model = (cfg.get("model") or "").strip()
    base = (cfg.get("base_url") or "").strip()
    key = (cfg.get("api_key") or "").strip()
    if model and base and key:
        return model, cfg.get("provider_name") or ""
    return "", ""


def save_embedding_config(model_id: int) -> None:
    """保存向量模型：模块只维护一个向量模型，旧的几条一并清掉。

    只引用全局配置暴露的向量模型（model_id），接口地址 / API Key / 模型名 /
    上下文窗口都归「AI 配置 · 全局配置」管，这里只记引用。
    """
    with db() as conn:
        conn.execute(
            "DELETE FROM ai_capability_configs WHERE capability = ?", ("similarity_vector",))
        conn.execute(
            "INSERT INTO ai_capability_configs "
            "(capability, scheme, model_id, sort_order, created_at, updated_at) "
            "VALUES (?, 'default', ?, 0, ?, ?)",
            ("similarity_vector", model_id, now(), now()),
        )


# 同一时刻只允许一轮语义索引在跑：单进程（uvicorn 单 worker）下用进程内锁即可。
# 想再严谨就得上库级锁，但本地这套应用没多进程部署，不值得。
_VECTOR_LOCK = threading.Lock()


def index_vectors(conn, limit: int = 400, question_ids: list | None = None) -> dict:
    """增量生成语义索引：只处理缺失、题干改动或换了模型的题。

    幂等靠「按题比对 title_hash + 模型」实现：算过的题不会重算，所以点完一轮
    再点，pending 是 0、一次模型都不调，不会出现「点 N 次就调 N 倍」。
    但两个请求同时进来时都会先读到同一批 pending，于是各调一遍——所以再加
    一把锁，撞上就返回 busy，让页面提示「正在生成中」，不重复花钱。

    传了 question_ids 就只处理这几道题（新建 / 改题干后的即时入库走这条），
    不受 limit 截断——否则积压的旧题会把这批新题挤出窗口，新题永远轮不上。
    """
    if not _VECTOR_LOCK.acquire(blocking=False):
        return {"busy": True, "updated": 0, "pending": 0, "model": embedding_model()[0]}
    try:
        return _index_vectors_locked(conn, limit, question_ids)
    finally:
        _VECTOR_LOCK.release()


def _index_vectors_locked(conn, limit: int, question_ids: list | None = None) -> dict:
    """真正的生成流程，调用方必须已经拿到 _VECTOR_LOCK。"""
    from .ai.llm import AIError, embed_texts, resolve_configs

    model, _ = embedding_model()
    if not model:
        return {"error": "还没有配置向量模型，请先到全局配置暴露一个向量模型，再回到本页引用"}

    vkey = vector_key(model)
    stored = {
        row["question_id"]: (row["title_hash"], row["model"])
        for row in conn.execute("SELECT question_id, title_hash, model FROM question_vector_index")
    }
    if question_ids is not None:
        # 显式指定题号：只认这几道，不按 limit 截断（limit 是给「全库增量」用的）
        ids = [int(qid) for qid in question_ids if qid]
        if not ids:
            return {"updated": 0, "pending": 0, "model": model}
        marks = ",".join("?" * len(ids))
        candidates = conn.execute(
            f"SELECT id, module_id, title FROM questions WHERE id IN ({marks}) ORDER BY id",
            ids,
        ).fetchall()
    else:
        candidates = conn.execute(
            "SELECT id, module_id, title FROM questions ORDER BY id").fetchall()
    pending = [
        row for row in candidates
        if stored.get(row["id"]) != (title_hash(row["title"]), vkey)
    ]
    if limit and question_ids is None:
        pending = pending[:limit]
    if not pending:
        return {"updated": 0, "pending": 0, "model": model}

    updated = 0
    try:
        corp = corpus(conn)
        cfgs = resolve_configs("similarity_vector")
        for start in range(0, len(pending), EMBED_BATCH):
            chunk = pending[start:start + EMBED_BATCH]
            vectors = embed_texts([embed_text(row["title"], corp) for row in chunk], cfgs)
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
                    (row["id"], row["module_id"], title_hash(row["title"]), vkey,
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
        row["question_id"]: (row["title_hash"], row["tokens"])
        for row in conn.execute("SELECT question_id, title_hash, tokens FROM question_keyword_index")
    }
    vectors = {
        row["question_id"]: (row["title_hash"], row["model"])
        for row in conn.execute("SELECT question_id, title_hash, model FROM question_vector_index")
    }
    model, provider = embedding_model()
    vkey = vector_key(model) if model else ""
    keyword_ok = vector_ok = 0
    for row in rows:
        digest = title_hash(row["title"])
        entry = keyword.get(row["id"])
        if (entry is not None and entry[0] == digest
                and _unpack_analysis(entry[1]) is not None):
            keyword_ok += 1
        if vkey and vectors.get(row["id"]) == (digest, vkey):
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


def _reason(pair: dict, qa: dict, qb: dict) -> str:
    """给前端一句人话：这两道题为什么像。"""
    entity = " / ".join(qa["entities"][:2]) or " / ".join(qb["entities"][:2])
    if pair["contain"] >= pair["base"] and pair["contain"] > 0:
        if pair["kind"] == "same_entity":
            if not qa["modifiers"] or not qb["modifiers"]:
                return f"同一主题（{entity}），对方问得更宽，范围覆盖这道题"
            if pair["cover"] >= 0.99:
                return f"同一主题（{entity}），主题词完全覆盖"
            return f"同一主题（{entity}），限定词部分重合"
        if pair["kind"] == "loose_contain" and pair["cover"] >= 0.5:
            return "限定词被覆盖，但没有共同的实体名，可能是同一知识点的不同问法"
    if pair["topic"] >= 0.6:
        return "主题词高度重合"
    if entity and pair["kind"] == "different_entity" and pair["topic"] >= 0.2:
        return f"都提到 {entity}，但考的是不同技术"
    return ""


def search(conn, question_id: int, limit: int = 5) -> dict:
    """同分类内找最像的 limit 道题；返回分数、档位、两路子分和相似原因。"""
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

    corp = corpus(conn)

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
        cached = None
        if entry is not None and entry["title_hash"] == title_hash(row["title"]):
            cached = _unpack_analysis(entry["tokens"])
        if cached is not None:
            docs.append((row, cached))
            keyword_covered += 1
        else:
            docs.append((row, analyze(row["title"], corp)))

    query = analyze(question["title"], corp)
    pairs = {row["id"]: _pair(query, analysis, corp) for row, analysis in docs}

    # ---- 语义 ----
    model, _ = embedding_model()
    vector_scores = {}
    vector_covered = 0
    if model:
        vkey = vector_key(model)
        own = conn.execute(
            "SELECT title_hash, model, vec FROM question_vector_index WHERE question_id = ?",
            (question_id,),
        ).fetchone()
        if own is not None and own["model"] == vkey \
                and own["title_hash"] == title_hash(question["title"]):
            own_vec = _unpack(own["vec"])
            titles = {row["id"]: row["title"] for row in pool}
            for row in conn.execute(
                "SELECT question_id, title_hash, vec FROM question_vector_index "
                "WHERE module_id = ? AND model = ?",
                (question["module_id"], vkey),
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
    for row, analysis in docs:
        pair = pairs[row["id"]]
        keyword = pair["score"]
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
            "reason": _reason(pair, query, analysis),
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


# ---------- 题目检索：搜索词 × 题干向量 ----------

SEARCH_DEFAULT_LIMIT = 10
SEARCH_MAX_LIMIT = 50


def _scope_questions(conn, module_id: int = 0) -> list:
    """题目检索的范围：按分类过滤（0 = 全部分类），带分类名。"""
    sql = (
        "SELECT q.id, q.module_id, q.title, q.status, "
        "COALESCE(m.name, '未分类') AS category_name "
        "FROM questions q LEFT JOIN modules m ON m.id = q.module_id"
    )
    args = []
    if module_id:
        sql += " WHERE q.module_id = ?"
        args.append(module_id)
    return conn.execute(sql + " ORDER BY q.id", args).fetchall()


def _valid_vectors(conn, rows: list, model: str) -> list:
    """挑出这批题里「当前模型 + 题干没改过 + 长度自洽」的有效向量：[(row, array), ...]。"""
    if not rows or not model:
        return []
    vkey = vector_key(model)
    stored = {
        entry["question_id"]: entry
        for entry in conn.execute(
            "SELECT question_id, title_hash, model, dim, vec FROM question_vector_index"
        )
    }
    valid = []
    for row in rows:
        entry = stored.get(row["id"])
        if entry is None or entry["model"] != vkey:
            continue
        # 题干改过但还没来得及重算的向量不能用，否则比的是旧题干
        if entry["title_hash"] != title_hash(row["title"]):
            continue
        if entry["dim"] <= 0 or len(entry["vec"]) != entry["dim"] * 4:
            continue
        valid.append((row, _unpack(entry["vec"])))
    return valid


def search_coverage(conn, module_id: int = 0) -> dict:
    """题目检索的索引覆盖情况：当前范围总题数、已有有效题干向量的题数。"""
    rows = _scope_questions(conn, module_id)
    model, _ = embedding_model()
    indexed = 0
    if model:
        vkey = vector_key(model)
        stored = {
            entry["question_id"]: entry
            for entry in conn.execute(
                "SELECT question_id, title_hash, model, dim, LENGTH(vec) AS size "
                "FROM question_vector_index"
            )
        }
        for row in rows:
            entry = stored.get(row["id"])
            if (entry is not None and entry["model"] == vkey
                    and entry["title_hash"] == title_hash(row["title"])
                    and entry["dim"] > 0 and entry["size"] == entry["dim"] * 4):
                indexed += 1
    return {"total": len(rows), "indexed": indexed, "missing": len(rows) - indexed,
            "model": model}


def search_questions(conn, query: str, limit: int = SEARCH_DEFAULT_LIMIT,
                     module_id: int = 0) -> dict:
    """按用户的搜索词做题干向量检索。

    搜索词和语义索引里的题干走同一套编码格式（embed_text：题干｜主题｜问法），
    搜索词编码成向量后和每道题的题干向量算余弦相似度，按分数从高到低返回。
    题干改过还没重算、或还没生成向量的题不参与排序，返回里带覆盖情况提醒去维护。
    """
    from .ai.llm import AIError, embed_texts, resolve_configs

    text = (query or "").strip()
    rows = _scope_questions(conn, module_id)
    model, provider = embedding_model()
    base = {
        "ok": False,
        "error": "",
        "items": [],
        "total": len(rows),
        "indexed": 0,
        "missing": len(rows),
        "model": model,
        "provider": provider,
    }
    if not text:
        return {**base, "error": "请输入要检索的内容"}
    if not model:
        return {**base, "error": "还没有配置向量模型，请先到「相似题检索」页引用一个向量模型"}

    valid = _valid_vectors(conn, rows, model)
    base.update(indexed=len(valid), missing=len(rows) - len(valid))
    if not valid:
        return {**base,
                "error": "当前范围还没有可用的题干向量索引，请先到「相似题检索」页生成语义索引"}

    limit = max(1, min(int(limit or SEARCH_DEFAULT_LIMIT), SEARCH_MAX_LIMIT))
    try:
        vectors = embed_texts([embed_text(text, corpus(conn))],
                              resolve_configs("similarity_vector"))
    except AIError as exc:
        return {**base, "error": str(exc)}
    if not vectors or not vectors[0]:
        return {**base, "error": "搜索词向量化结果为空，请稍后重试"}
    query_vec = array("f", [float(x) for x in vectors[0]])

    scored = []
    for row, vec in valid:
        if len(query_vec) != len(vec):
            continue
        scored.append((row, max(0.0, _cosine_f32(query_vec, vec))))
    scored.sort(key=lambda pair: (-pair[1], pair[0]["id"]))
    items = [
        {
            "id": row["id"],
            "module_id": row["module_id"],
            "title": row["title"],
            "status": row["status"],
            "category_name": row["category_name"],
            "score": round(score, 4),
        }
        for row, score in scored[:limit]
    ]
    return {**base, "ok": True, "items": items}


# ---------- 新建题目时的自动入库 ----------

def on_questions_saved(question_ids: list) -> None:
    """新建 / 改题干后的自动维护：按配置开关决定要不要立刻写进两套索引。

    用独立连接、在调用方事务提交之后执行——语义入库要调模型，不能把写锁
    一直攥在手里。任何失败都只记日志，绝不影响题目本身已经建好这件事；
    但日志要带上题号，否则「开关开着却没生成」这种问题只能靠翻库猜。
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
        if not want_vector:
            return
        model, _ = embedding_model()
        if not model:
            return
        # 语义入库只针对这一批题：不能顺手把历史积压一起算（那是在替用户花钱）
        with db() as conn:
            result = index_vectors(conn, question_ids=ids)
        if result.get("error"):
            import logging

            logging.getLogger(__name__).warning(
                "新建题目后生成向量失败（题号 %s）：%s", ids, result["error"])
        elif result.get("busy"):
            import logging

            logging.getLogger(__name__).info(
                "上一轮语义索引还在跑，题号 %s 留待下次增量生成", ids)
    except Exception:  # noqa: BLE001 - 索引失败不该让新建题目失败
        import logging

        logging.getLogger(__name__).exception("新建题目后自动维护相似索引失败（题号 %s）", ids)
