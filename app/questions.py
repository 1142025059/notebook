"""题目/分类/清单的共享读写逻辑。

网页路由、JSON API 和审批入库都调用这里，避免各入口各写一套 SQL。
本模块只依赖 db/render，不导入 FastAPI。
"""
import json
from datetime import datetime

from .db import now
from .render import clean_empty_headings


SOURCE_TYPE_LABELS = {
    "manual": "手动导入",
    "link": "链接",
    "image": "图片",
    "text": "文本",
    "mixed": "混合导入",
}
SOURCE_TYPES = tuple(SOURCE_TYPE_LABELS)


def _safe_source_url(raw) -> str:
    url = str(raw or "").strip()[:2000]
    if url.lower().startswith(("http://", "https://")):
        return url
    return ""


def _source_images(raw) -> list[dict]:
    """来源图片列表：只保留 {filename, name}，filename 必须是安全文件名。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:  # noqa: BLE001
            raw = []
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        filename = str(item.get("filename") or "").strip()
        if (not filename or filename in seen
                or "/" in filename or "\\" in filename or filename.startswith(".")):
            continue
        seen.add(filename)
        name = str(item.get("name") or filename).strip()[:200] or filename
        out.append({"filename": filename, "name": name})
    return out


def normalize_list_source(source) -> dict:
    """把来源入参规整成统一结构；未传来源时按「手动导入」处理。

    返回可直接落库的字段：type / url / text / images（list）/ images_json。
    """
    if not isinstance(source, dict):
        source = {}
    typ = str(source.get("type") or "manual").strip().lower()
    if typ not in SOURCE_TYPES:
        typ = "manual"
    url = _safe_source_url(source.get("url"))
    text = str(source.get("text") or "")
    images = _source_images(source.get("images"))
    # 类型与内容对齐：只有图片/文本时清掉不相关字段，混合导入保留全部
    if typ == "manual":
        url, text, images = "", "", []
    elif typ == "link":
        text, images = "", []
    elif typ == "image":
        url, text = "", ""
    elif typ == "text":
        url, images = "", []
    return {
        "type": typ,
        "url": url,
        "text": text,
        "images": images,
        "images_json": json.dumps(images, ensure_ascii=False),
    }


def list_source_view(row) -> dict:
    """页面展示用的清单来源视图（list / detail 共用）。"""
    def pick(key, default=""):
        try:
            value = row[key]
        except Exception:  # noqa: BLE001
            return default
        return default if value is None else value

    typ = str(pick("source_type") or "")
    url = str(pick("source_url") or "")
    text = str(pick("source_text") or "")
    images = _source_images(pick("source_images", "[]"))
    parts = []
    if url:
        parts.append("链接")
    if images:
        parts.append(f"{len(images)} 张图片")
    if text:
        parts.append("文本")
    label = SOURCE_TYPE_LABELS.get(typ, "未记录" if not typ else typ)
    if typ == "mixed" and parts:
        label = "混合导入（" + " + ".join(parts) + "）"
    display_text = text[:120].replace("\n", " ").strip()
    if len(text) > 120:
        display_text += "…"
    return {
        "type": typ,
        "label": label,
        "url": url,
        "link_ok": url.lower().startswith(("http://", "https://")),
        "text": text,
        "text_len": len(text),
        "text_preview": display_text,
        "images": images,
        "parts": parts,
    }


class QuestionError(ValueError):
    """题目写入的校验错误，消息可直接展示给用户。"""


def normalize_title(raw: str) -> str:
    return clean_empty_headings((raw or "").strip())


def load_categories(conn) -> list:
    """分类（Redis、MySQL、操作系统…）及其题目数量。"""
    return conn.execute(
        """
        SELECT m.*, COUNT(q.id) AS total,
               SUM(CASE WHEN q.status = 'normal' THEN 1 ELSE 0 END) AS normal,
               SUM(CASE WHEN q.status = 'mastered' THEN 1 ELSE 0 END) AS mastered,
               SUM(CASE WHEN q.status = 'wrong' THEN 1 ELSE 0 END) AS wrong
        FROM modules m
        LEFT JOIN questions q ON q.module_id = m.id
        GROUP BY m.id
        ORDER BY m.sort_order, m.id
        """
    ).fetchall()


def get_category(conn, category_id: int):
    return conn.execute("SELECT * FROM modules WHERE id = ?", (category_id,)).fetchone()


def get_question(conn, question_id: int):
    return conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()


def get_question_detail(conn, question_id: int):
    """题目详情：题目、分类、回答、参考答案、清单；题目不存在返回 None。"""
    question = get_question(conn, question_id)
    if question is None:
        return None
    category = get_category(conn, question["module_id"])
    answer = conn.execute(
        "SELECT * FROM answers WHERE question_id = ?", (question_id,)
    ).fetchone()
    reference = get_reference_answer(conn, question_id)
    question_set = None
    if question["set_id"]:
        question_set = conn.execute(
            "SELECT * FROM question_sets WHERE id = ?", (question["set_id"],)
        ).fetchone()
    return {
        "question": question,
        "category": category,
        "answer": answer,
        "reference": reference,
        "set": question_set,
    }


# ---------- 浏览历史：一题一条，重复访问只刷新时间 ----------

def record_view(conn, question_id: int) -> None:
    """记下「打开过这道题」。

    时间精确到微秒：连着点开几道题常在同一秒内，秒级时间戳分不出先后。
    """
    conn.execute(
        """
        INSERT INTO question_views (question_id, viewed_at) VALUES (?, ?)
        ON CONFLICT(question_id) DO UPDATE SET viewed_at = excluded.viewed_at
        """,
        (question_id, datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")),
    )


def list_recent_views(conn, limit: int = 300) -> list:
    """最近浏览的题目（一题一条），按浏览时间倒序；题目已删掉的不返回。"""
    return conn.execute(
        """
        SELECT v.viewed_at, q.id, q.title, q.status, q.module_id,
               m.name AS category_name
        FROM question_views v
        JOIN questions q ON q.id = v.question_id
        JOIN modules m ON m.id = q.module_id
        ORDER BY v.viewed_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()


def clear_views(conn) -> None:
    conn.execute("DELETE FROM question_views")


def ensure_question_set(conn, name: str, source=None):
    """按名字取清单，没有就建一个；返回 set_id（空名返回 None 表示不关联）。

    同名多次导入合并进同一清单，并把它顶到清单列表最前。来源按「一个清单一份」保存：
    - 新建清单时写入这次导入的来源；
    - 同名合并时保留已有外部来源，不拿后来的手动/外部导入覆盖；
    - 已有清单来源为空或是手动导入时，允许被后来的链接 / 图片 / 文本 / 混合导入补上。
    """
    name = (name or "").strip()
    if not name:
        return None
    src = normalize_list_source(source)
    ts = now()
    row = conn.execute(
        "SELECT id, source_type FROM question_sets WHERE name = ?", (name,)
    ).fetchone()
    if row is None:
        cur = conn.execute(
            "INSERT INTO question_sets (name, source_type, source_url, source_text, "
            "source_images, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, src["type"], src["url"], src["text"], src["images_json"], ts, ts),
        )
        return cur.lastrowid
    existing_type = row["source_type"] or ""
    if src["type"] not in ("", "manual") and existing_type in ("", "manual"):
        conn.execute(
            "UPDATE question_sets SET source_type = ?, source_url = ?, source_text = ?, "
            "source_images = ?, updated_at = ? WHERE id = ?",
            (src["type"], src["url"], src["text"], src["images_json"], ts, row["id"]),
        )
    else:
        conn.execute(
            "UPDATE question_sets SET updated_at = ? WHERE id = ?", (ts, row["id"])
        )
    return row["id"]


def bulk_create_questions(conn, rows: list[dict], set_title: str = "", source=None):
    """批量插入已校验的题目；rows 每项含 category_id / title。

    返回 (created, set_id)，created 为 [(question_id, category_id), ...]。
    整批使用同一个时间戳和同一个清单。
    """
    ts = now()
    set_id = ensure_question_set(conn, set_title, source=source)
    created: list[tuple[int, int]] = []
    for row in rows:
        cur = conn.execute(
            "INSERT INTO questions (module_id, set_id, title, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (row["category_id"], set_id, row["title"], ts, ts),
        )
        created.append((cur.lastrowid, row["category_id"]))
    return created, set_id


def create_questions(conn, items: list[dict], set_title: str = "", source=None):
    """校验并批量创建题目；items 每项含 category_id / title。

    任一题目无效时整批不写，抛 QuestionError（消息可直接展示）。
    """
    if not items:
        raise QuestionError("请至少填写一道题")

    categories = load_categories(conn)
    valid_ids = {c["id"] for c in categories}
    rows: list[dict] = []
    errors: list[str] = []
    for i, item in enumerate(items, start=1):
        try:
            category_id = int(item.get("category_id") or 0)
        except (TypeError, ValueError):
            category_id = 0
        title = normalize_title(item.get("title"))
        if not title:
            errors.append(f"第 {i} 行题干不能为空")
        elif category_id not in valid_ids:
            errors.append(f"第 {i} 行的分类不存在")
        rows.append({"category_id": category_id, "title": title})

    if errors:
        raise QuestionError("；".join(dict.fromkeys(errors)))

    created, set_id = bulk_create_questions(conn, rows, set_title, source=source)
    return {"created": created, "set_id": set_id}


def clear_answer(conn, question_id: int) -> None:
    """删掉这份回答（编辑器里清空即视为没有回答），题目更新时间跟着刷新。"""
    cur = conn.execute("DELETE FROM answers WHERE question_id = ?", (question_id,))
    if cur.rowcount:
        conn.execute("UPDATE questions SET updated_at = ? WHERE id = ?", (now(), question_id))


def save_answer(conn, question_id: int, content: str) -> str:
    """保存回答，返回 missing / empty / same / saved。

    保留原语义：内容没变化时不刷新回答和题目的 updated_at。
    """
    content = clean_empty_headings((content or "").strip())
    if not content:
        return "empty"
    if get_question(conn, question_id) is None:
        return "missing"

    existing = conn.execute(
        "SELECT * FROM answers WHERE question_id = ?", (question_id,)
    ).fetchone()
    if existing is not None and existing["content"] == content:
        return "same"

    ts = now()
    if existing is None:
        conn.execute(
            "INSERT INTO answers (question_id, content, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (question_id, content, ts, ts),
        )
    else:
        conn.execute(
            "UPDATE answers SET content = ?, updated_at = ? WHERE id = ?",
            (content, ts, existing["id"]),
        )
    conn.execute(
        "UPDATE questions SET updated_at = ? WHERE id = ?", (ts, question_id)
    )
    return "saved"


# ---------- 回答版本：用户主动持久化的只读快照 ----------
# 与 answers 完全解耦：回答随时可改，版本只在用户点「持久化回答」时新增一条，
# 之后既不会被编辑流程碰到，也不会随回答一起变化；只能删除，或拿来覆盖当前回答。

def list_answer_versions(conn, question_id: int) -> list:
    """这道题的持久化版本，最新的在前，并补上从 1 开始的版本号（v1 是最早的）。"""
    rows = conn.execute(
        "SELECT id, content, created_at FROM answer_versions "
        "WHERE question_id = ? ORDER BY id DESC",
        (question_id,),
    ).fetchall()
    total = len(rows)
    return [dict(row, no=total - i) for i, row in enumerate(rows)]


def create_answer_version(conn, question_id: int, content: str | None = None) -> str:
    """把当前回答存成一个版本，返回 missing / empty / same / saved。

    content 为 None 表示「按库里已保存的回答快照」（详情页点按钮）；
    传字符串表示「按编辑器里的内容快照」（编辑页点按钮，先落库再存版本）。
    编辑器里是空的就返回 empty，不拿库里的旧内容冒充当前回答；
    与最新版本内容一致时不重复记录，连点两次不会堆出两个一样的版本。
    """
    if get_question(conn, question_id) is None:
        return "missing"
    if content is not None:
        content = clean_empty_headings(content.strip())
        if not content:
            return "empty"
        save_answer(conn, question_id, content)
    answer = conn.execute(
        "SELECT content FROM answers WHERE question_id = ?", (question_id,)
    ).fetchone()
    if answer is None or not (answer["content"] or "").strip():
        return "empty"
    content = answer["content"]
    latest = conn.execute(
        "SELECT content FROM answer_versions WHERE question_id = ? "
        "ORDER BY id DESC LIMIT 1",
        (question_id,),
    ).fetchone()
    if latest is not None and latest["content"] == content:
        return "same"
    conn.execute(
        "INSERT INTO answer_versions (question_id, content, created_at) VALUES (?, ?, ?)",
        (question_id, content, now()),
    )
    return "saved"


def delete_answer_version(conn, question_id: int, version_id: int) -> bool:
    """删掉一个版本；当前回答不受影响。版本不属于这道题时不删，返回 False。"""
    cur = conn.execute(
        "DELETE FROM answer_versions WHERE id = ? AND question_id = ?",
        (version_id, question_id),
    )
    return bool(cur.rowcount)


def apply_answer_version(conn, question_id: int, version_id: int) -> str:
    """用版本内容覆盖当前回答，返回 missing / same / applied。

    只覆盖 answers.content：版本本身原样保留，之后还能再覆盖回来。
    """
    row = conn.execute(
        "SELECT content FROM answer_versions WHERE id = ? AND question_id = ?",
        (version_id, question_id),
    ).fetchone()
    if row is None:
        return "missing"
    current = conn.execute(
        "SELECT content FROM answers WHERE question_id = ?", (question_id,)
    ).fetchone()
    if current is not None and current["content"] == row["content"]:
        return "same"
    result = save_answer(conn, question_id, row["content"])
    return "applied" if result == "saved" else result


# ---------- 评审版本：用户主动持久化的只读快照 ----------
# 与 reviews 完全解耦：评审随时可改（人工编辑 / AI 重新填入 / 辩论修订），
# 版本只在用户点「持久化评审」时新增一条，之后既不会被任何写入流程碰到，
# 也不会随评审一起变化；只能删除，或拿来覆盖当前评审。
# 快照连思考过程一起存，覆盖回来时和快照那一刻完全一致。

# 快照要存的评审字段（不含 created_at：版本自己的 created_at 才是「什么时候存的」）
REVIEW_FIELDS = (
    "score", "comment", "standard_answer", "core_idea", "reasoning",
    "reviewed_answer_updated_at", "provider", "model",
)


def list_review_versions(conn, question_id: int) -> list:
    """这道题的持久化评审版本，最新的在前，并补上从 1 开始的版本号（v1 是最早的）。"""
    rows = conn.execute(
        "SELECT * FROM review_versions WHERE question_id = ? ORDER BY id DESC",
        (question_id,),
    ).fetchall()
    total = len(rows)
    return [dict(row, no=total - i) for i, row in enumerate(rows)]


def create_review_version(conn, question_id: int) -> str:
    """把库里当前这份评审存成一个版本，返回 missing / empty / same / saved。

    没有评审时返回 empty（不凭空造一个空版本）；与最新版本内容完全一致时
    返回 same，连点两次不会堆出两个一样的版本。
    """
    if get_question(conn, question_id) is None:
        return "missing"
    review = conn.execute(
        "SELECT * FROM reviews WHERE question_id = ?", (question_id,)
    ).fetchone()
    if review is None:
        return "empty"
    latest = conn.execute(
        "SELECT * FROM review_versions WHERE question_id = ? ORDER BY id DESC LIMIT 1",
        (question_id,),
    ).fetchone()
    if latest is not None and all(latest[f] == review[f] for f in REVIEW_FIELDS):
        return "same"
    columns = ", ".join(("question_id",) + REVIEW_FIELDS + ("created_at",))
    marks = ", ".join("?" * (len(REVIEW_FIELDS) + 2))
    conn.execute(
        f"INSERT INTO review_versions ({columns}) VALUES ({marks})",
        (question_id, *[review[f] for f in REVIEW_FIELDS], now()),
    )
    return "saved"


def delete_review_version(conn, question_id: int, version_id: int) -> bool:
    """删掉一个版本；当前评审不受影响。版本不属于这道题时不删，返回 False。"""
    cur = conn.execute(
        "DELETE FROM review_versions WHERE id = ? AND question_id = ?",
        (version_id, question_id),
    )
    return bool(cur.rowcount)


def apply_review_version(conn, question_id: int, version_id: int) -> str:
    """用版本内容覆盖当前评审，返回 missing / same / applied。

    只写 reviews：版本本身原样保留，之后还能再覆盖回来。整份评审一起覆盖
    （连思考过程），不会出现「分数是旧的、内容是新的」这种矛盾；
    题目当前没有评审时按版本新建一份。
    """
    row = conn.execute(
        "SELECT * FROM review_versions WHERE id = ? AND question_id = ?",
        (version_id, question_id),
    ).fetchone()
    if row is None:
        return "missing"
    current = conn.execute(
        "SELECT * FROM reviews WHERE question_id = ?", (question_id,)
    ).fetchone()
    if current is not None and all(current[f] == row[f] for f in REVIEW_FIELDS):
        return "same"
    updates = ", ".join(f"{f} = excluded.{f}" for f in REVIEW_FIELDS)
    columns = ", ".join(("question_id",) + REVIEW_FIELDS + ("created_at",))
    marks = ", ".join("?" * (len(REVIEW_FIELDS) + 2))
    conn.execute(
        f"""
        INSERT INTO reviews ({columns}) VALUES ({marks})
        ON CONFLICT(question_id) DO UPDATE SET {updates}, created_at = excluded.created_at
        """,
        (question_id, *[row[f] for f in REVIEW_FIELDS], now()),
    )
    return "applied"


# ---------- 参考答案：一题一份，与评审相互独立 ----------
# 评审回答「你的回答怎么样」（有分数、评语、标准回答），参考答案回答「这题该怎么答」。
# 两者各存各的表：可以只有参考答案没有评审，也可以反过来；改一个不影响另一个。

# 快照要存的参考答案字段（不含 created_at：版本自己的 created_at 才是「什么时候存的」）
REFERENCE_FIELDS = ("content", "reasoning", "provider", "model")


def get_reference_answer(conn, question_id: int):
    """这道题的参考答案；没有就返回 None（页面上按「还没填写」处理）。"""
    return conn.execute(
        "SELECT * FROM reference_answers WHERE question_id = ?", (question_id,)
    ).fetchone()


def clear_reference_answer(conn, question_id: int) -> None:
    """删掉这份参考答案（编辑器里清空即视为没有），题目更新时间跟着刷新。"""
    cur = conn.execute(
        "DELETE FROM reference_answers WHERE question_id = ?", (question_id,))
    if cur.rowcount:
        conn.execute("UPDATE questions SET updated_at = ? WHERE id = ?",
                     (now(), question_id))


def save_reference_answer(conn, question_id: int, content: str) -> str:
    """人工保存参考答案，返回 missing / empty / same / saved。

    内容没变化时不刷新更新时间；人工改写会把 AI 的思考过程丢掉——那段描述的是
    「AI 当时怎么想的」，内容被改成另一份之后再挂着只会误导。
    """
    content = clean_empty_headings((content or "").strip())
    if not content:
        return "empty"
    if get_question(conn, question_id) is None:
        return "missing"

    existing = get_reference_answer(conn, question_id)
    if existing is not None and existing["content"] == content:
        return "same"

    ts = now()
    if existing is None:
        conn.execute(
            "INSERT INTO reference_answers "
            "(question_id, content, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (question_id, content, ts, ts),
        )
    else:
        conn.execute(
            "UPDATE reference_answers SET content = ?, reasoning = '', updated_at = ? "
            "WHERE id = ?",
            (content, ts, existing["id"]),
        )
    conn.execute(
        "UPDATE questions SET updated_at = ? WHERE id = ?", (ts, question_id))
    return "saved"


def upsert_reference_answer(conn, question_id: int, content: str,
                            reasoning: str = "", provider: str = "",
                            model: str = "") -> None:
    """AI 生成 / 辩论修订后的落库口径：整份覆盖，连思考过程一起换。

    没有就新建（参考答案不依赖回答存在），有就整份覆盖；更新时间一律刷新，
    因为这是用户刚刚主动触发的一次写入。
    """
    ts = now()
    conn.execute(
        """
        INSERT INTO reference_answers
            (question_id, content, reasoning, provider, model, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(question_id) DO UPDATE SET
            content = excluded.content,
            reasoning = excluded.reasoning,
            provider = excluded.provider,
            model = excluded.model,
            updated_at = excluded.updated_at
        """,
        (question_id, content, reasoning or "", provider or "", model or "", ts, ts),
    )
    conn.execute(
        "UPDATE questions SET updated_at = ? WHERE id = ?", (ts, question_id))


# ---------- 参考答案版本：用户主动持久化的只读快照 ----------
# 与 reference_answers 完全解耦：内容随时可改（人工编辑 / AI 重新生成 / 辩论修订），
# 版本只在用户点「持久化参考答案」时新增一条，之后既不会被任何写入流程碰到，
# 也不会随内容一起变化；只能删除，或拿来覆盖当前参考答案。

def list_reference_versions(conn, question_id: int) -> list:
    """这道题的持久化参考答案版本，最新的在前，并补上从 1 开始的版本号。"""
    rows = conn.execute(
        "SELECT * FROM reference_answer_versions WHERE question_id = ? ORDER BY id DESC",
        (question_id,),
    ).fetchall()
    total = len(rows)
    return [dict(row, no=total - i) for i, row in enumerate(rows)]


def create_reference_version(conn, question_id: int,
                             content: str | None = None) -> str:
    """把当前参考答案存成一个版本，返回 missing / empty / same / saved。

    content 为 None 表示「按库里已保存的内容快照」（详情页点按钮）；传字符串
    表示「按编辑器里的内容快照」（编辑态点按钮，先落库再存版本）。编辑器里是空的
    就返回 empty，不拿库里的旧内容冒充当前内容；与最新版本一致时不重复记录。
    """
    if get_question(conn, question_id) is None:
        return "missing"
    if content is not None:
        content = clean_empty_headings(content.strip())
        if not content:
            return "empty"
        save_reference_answer(conn, question_id, content)
    reference = get_reference_answer(conn, question_id)
    if reference is None or not (reference["content"] or "").strip():
        return "empty"
    latest = conn.execute(
        "SELECT * FROM reference_answer_versions WHERE question_id = ? "
        "ORDER BY id DESC LIMIT 1",
        (question_id,),
    ).fetchone()
    if latest is not None and all(latest[f] == reference[f] for f in REFERENCE_FIELDS):
        return "same"
    columns = ", ".join(("question_id",) + REFERENCE_FIELDS + ("created_at",))
    marks = ", ".join("?" * (len(REFERENCE_FIELDS) + 2))
    conn.execute(
        f"INSERT INTO reference_answer_versions ({columns}) VALUES ({marks})",
        (question_id, *[reference[f] for f in REFERENCE_FIELDS], now()),
    )
    return "saved"


def delete_reference_version(conn, question_id: int, version_id: int) -> bool:
    """删掉一个版本；当前参考答案不受影响。版本不属于这道题时不删。"""
    cur = conn.execute(
        "DELETE FROM reference_answer_versions WHERE id = ? AND question_id = ?",
        (version_id, question_id),
    )
    return bool(cur.rowcount)


def apply_reference_version(conn, question_id: int, version_id: int) -> str:
    """用版本内容覆盖当前参考答案，返回 missing / same / applied。

    只写 reference_answers：版本本身原样保留，之后还能再覆盖回来。整份覆盖
    （连思考过程），不会出现「内容是旧的、思考是新的」这种矛盾；题目当前
    没有参考答案时按版本新建一份。
    """
    row = conn.execute(
        "SELECT * FROM reference_answer_versions WHERE id = ? AND question_id = ?",
        (version_id, question_id),
    ).fetchone()
    if row is None:
        return "missing"
    current = get_reference_answer(conn, question_id)
    if current is not None and all(current[f] == row[f] for f in REFERENCE_FIELDS):
        return "same"
    ts = now()
    updates = ", ".join(f"{f} = excluded.{f}" for f in REFERENCE_FIELDS)
    columns = ", ".join(("question_id",) + REFERENCE_FIELDS + ("created_at", "updated_at"))
    marks = ", ".join("?" * (len(REFERENCE_FIELDS) + 3))
    conn.execute(
        f"""
        INSERT INTO reference_answers ({columns}) VALUES ({marks})
        ON CONFLICT(question_id) DO UPDATE SET {updates}, updated_at = excluded.updated_at
        """,
        (question_id, *[row[f] for f in REFERENCE_FIELDS], ts, ts),
    )
    conn.execute("UPDATE questions SET updated_at = ? WHERE id = ?", (ts, question_id))
    return "applied"


def search_questions(conn, q: str = "", category_id: int = 0,
                     status: str = "", limit: int = 50, offset: int = 0) -> list:
    """按题干/分类/状态检索题目，供 API 和 MCP 使用。"""
    q = (q or "").strip()
    sql = """
        SELECT q.*, m.name AS category_name
        FROM questions q JOIN modules m ON m.id = q.module_id
        WHERE 1 = 1
    """
    args: list = []
    if category_id:
        sql += " AND q.module_id = ?"
        args.append(category_id)
    if status:
        sql += " AND q.status = ?"
        args.append(status)
    if q:
        sql += " AND q.title LIKE ?"
        args.append(f"%{q}%")
    sql += " ORDER BY q.updated_at DESC, q.id DESC LIMIT ? OFFSET ?"
    args.extend([max(1, min(int(limit or 50), 200)), max(0, int(offset or 0))])
    return conn.execute(sql, args).fetchall()