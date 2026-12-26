"""垃圾箱：题目 / 知识总结删除后先进这里，可以恢复；在垃圾箱里再删一次才是彻底删除。

删除时把整份内容快照成 JSON 存进 `trash_items.payload`，恢复时原样写回：

- 题目：题目本身 + 回答 + 回答版本 + 评审 + 评审版本 + 评审辩论 +
  参考答案 + 参考答案版本 + 参考答案辩论 + 浏览记录；
- 知识总结：总结本身 + 它的「AI 问答」会话（消息和沉淀的草稿题）。

快照里保留删除前的主键（target_id / payload 里的 id）：原 id 还空着就直接复用，
这样简历、知识问答里指向这道题的草稿会自动接回来；被新数据占用了才另发新号。

容量默认 50，存在 app_settings（键 trash_capacity），可在垃圾箱页调整。容量满时
删除**不再进垃圾箱**，直接彻底删除——调用方要先把这件事在确认弹窗里说清楚。
本模块不依赖 FastAPI。
"""
import json

from .db import now
from .render import first_line

CAPACITY_KEY = "trash_capacity"
DEFAULT_CAPACITY = 50
MIN_CAPACITY = 1
MAX_CAPACITY = 500

KIND_LABELS = {"question": "题目", "summary": "知识总结"}

# 恢复时原分类被删掉了，就把内容放进这个分类（没有就建一个）
FALLBACK_CATEGORY = "未分类"


class TrashError(ValueError):
    """垃圾箱操作的校验错误，消息可直接展示给用户。"""


# ---------- 容量与列表 ----------

def get_capacity(conn) -> int:
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?", (CAPACITY_KEY,)
    ).fetchone()
    try:
        value = int((row["value"] if row is not None else "").strip())
    except (TypeError, ValueError):
        return DEFAULT_CAPACITY
    return max(MIN_CAPACITY, min(MAX_CAPACITY, value))


def set_capacity(conn, raw) -> int:
    """保存容量；非整数报错，超出 1–500 的按边界收敛。"""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise TrashError(f"容量要填 {MIN_CAPACITY} 到 {MAX_CAPACITY} 之间的整数")
    value = max(MIN_CAPACITY, min(MAX_CAPACITY, value))
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (CAPACITY_KEY, str(value)),
    )
    return value


def count_items(conn) -> int:
    return conn.execute("SELECT COUNT(*) AS c FROM trash_items").fetchone()["c"]


def state(conn) -> dict:
    """垃圾箱的占用情况：count / capacity / full / over / remaining / percent。

    full 表示「再删就放不下了」——删除会直接彻底删除；
    over 表示用户把容量调小到了当前占用以下，同样会直接彻底删除。
    """
    count = count_items(conn)
    capacity = get_capacity(conn)
    return {
        "count": count,
        "capacity": capacity,
        "remaining": max(0, capacity - count),
        "full": count >= capacity,
        "over": count > capacity,
        "percent": min(100, round(count * 100 / capacity)) if capacity else 0,
    }


def list_items(conn) -> list:
    return conn.execute(
        "SELECT id, kind, target_id, title, category, deleted_at "
        "FROM trash_items ORDER BY deleted_at DESC, id DESC"
    ).fetchall()


def move_note(result: dict) -> str:
    """删除后的回执文案；没删成（题目不存在）返回空串。"""
    if not result.get("ok"):
        return ""
    title = short_title(result.get("title") or "")
    if result.get("trashed"):
        return (f"已把「{title}」放进垃圾箱（{result['count']}/{result['capacity']}），"
                "可在垃圾箱恢复。")
    return (f"垃圾箱已满（{result['capacity']} 项），「{title}」没有进入垃圾箱，"
            "已直接彻底删除，无法恢复。")


def short_title(title: str, limit: int = 30) -> str:
    text = first_line(title)
    return text if len(text) <= limit else text[:limit] + "…"


# ---------- 删除：进垃圾箱 / 满了直接彻底删除 ----------

def move_question(conn, question_id: int) -> dict:
    """删题：垃圾箱没满就整份快照进去；满了直接彻底删除。"""
    row = conn.execute(
        "SELECT q.id, q.title, m.name AS category_name FROM questions q "
        "LEFT JOIN modules m ON m.id = q.module_id WHERE q.id = ?",
        (question_id,),
    ).fetchone()
    if row is None:
        return {"ok": False, "trashed": False, "full": False, "title": ""}

    info = state(conn)
    if info["full"]:
        conn.execute("DELETE FROM questions WHERE id = ?", (question_id,))
        return {"ok": True, "trashed": False, "full": True,
                "title": row["title"], "count": info["count"],
                "capacity": info["capacity"]}

    payload = _question_payload(conn, question_id)
    _push(conn, "question", question_id, row["title"],
          row["category_name"] or "", payload)
    conn.execute("DELETE FROM questions WHERE id = ?", (question_id,))
    return {"ok": True, "trashed": True, "full": False,
            "title": row["title"], "count": info["count"] + 1,
            "capacity": info["capacity"]}


def move_summary(conn, summary_id: int) -> dict:
    """删知识总结：同题目，快照里带上它的 AI 问答会话与浏览记录。"""
    row = conn.execute(
        "SELECT s.id, s.title, m.name AS category_name FROM knowledge_summaries s "
        "LEFT JOIN modules m ON m.id = s.module_id WHERE s.id = ?",
        (summary_id,),
    ).fetchone()
    if row is None:
        return {"ok": False, "trashed": False, "full": False, "title": ""}

    info = state(conn)
    if info["full"]:
        conn.execute("DELETE FROM knowledge_summaries WHERE id = ?", (summary_id,))
        return {"ok": True, "trashed": False, "full": True,
                "title": row["title"], "count": info["count"],
                "capacity": info["capacity"]}

    payload = _summary_payload(conn, summary_id)
    _push(conn, "summary", summary_id, row["title"],
          row["category_name"] or "", payload)
    conn.execute("DELETE FROM knowledge_summaries WHERE id = ?", (summary_id,))
    return {"ok": True, "trashed": True, "full": False,
            "title": row["title"], "count": info["count"] + 1,
            "capacity": info["capacity"]}


def _push(conn, kind: str, target_id: int, title: str, category: str, payload: dict):
    conn.execute(
        "INSERT INTO trash_items (kind, target_id, title, category, payload, deleted_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (kind, target_id, title or "", category or "",
         json.dumps(payload, ensure_ascii=False), now()),
    )


def _rows(conn, sql: str, args=()) -> list:
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def _one(conn, sql: str, args=()):
    row = conn.execute(sql, args).fetchone()
    return dict(row) if row is not None else None


def _question_payload(conn, question_id: int) -> dict:
    return {
        "question": _one(conn, "SELECT * FROM questions WHERE id = ?", (question_id,)),
        "answer": _one(conn, "SELECT * FROM answers WHERE question_id = ?", (question_id,)),
        "answer_versions": _rows(
            conn, "SELECT * FROM answer_versions WHERE question_id = ? ORDER BY id",
            (question_id,)),
        "review": _one(conn, "SELECT * FROM reviews WHERE question_id = ?", (question_id,)),
        "review_versions": _rows(
            conn, "SELECT * FROM review_versions WHERE question_id = ? ORDER BY id",
            (question_id,)),
        "review_debates": _rows(
            conn, "SELECT * FROM review_debates WHERE question_id = ? ORDER BY id",
            (question_id,)),
        "reference": _one(
            conn, "SELECT * FROM reference_answers WHERE question_id = ?", (question_id,)),
        "reference_versions": _rows(
            conn, "SELECT * FROM reference_answer_versions WHERE question_id = ? ORDER BY id",
            (question_id,)),
        "reference_debates": _rows(
            conn, "SELECT * FROM reference_answer_debates WHERE question_id = ? ORDER BY id",
            (question_id,)),
        "view": _one(
            conn, "SELECT * FROM question_views WHERE question_id = ?", (question_id,)),
    }


def _summary_payload(conn, summary_id: int) -> dict:
    session = _one(conn, "SELECT * FROM qa_sessions WHERE summary_id = ?", (summary_id,))
    payload = {
        "summary": _one(conn, "SELECT * FROM knowledge_summaries WHERE id = ?",
                        (summary_id,)),
        "qa_session": session,
        "qa_messages": [],
        "qa_questions": [],
        "view": _one(
            conn, "SELECT * FROM summary_views WHERE summary_id = ?", (summary_id,)),
        "annotations": _rows(
            conn, "SELECT * FROM summary_annotations WHERE summary_id = ? ORDER BY id",
            (summary_id,)),
        "segments": _rows(
            conn, "SELECT * FROM summary_segments WHERE summary_id = ? ORDER BY id",
            (summary_id,)),
    }
    if session is not None:
        payload["qa_messages"] = _rows(
            conn, "SELECT * FROM qa_chat_messages WHERE session_id = ? ORDER BY id",
            (session["id"],))
        payload["qa_questions"] = _rows(
            conn, "SELECT * FROM qa_questions WHERE session_id = ? ORDER BY id",
            (session["id"],))
    return payload


# ---------- 恢复 / 彻底删除 ----------

def restore(conn, item_id: int) -> dict:
    """按快照把内容写回去，成功后从垃圾箱移除。

    返回 kind / target_id（恢复后的主键）/ title / category_fallback
    （原分类已不存在、落到了「未分类」）。
    """
    row = conn.execute("SELECT * FROM trash_items WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        raise TrashError("这条记录已经不在垃圾箱里了")
    try:
        payload = json.loads(row["payload"] or "{}")
    except ValueError:
        raise TrashError("这条记录的快照已损坏，无法恢复")
    if not isinstance(payload, dict):
        raise TrashError("这条记录的快照已损坏，无法恢复")

    if row["kind"] == "question":
        target_id, fallback = _restore_question(conn, payload)
    elif row["kind"] == "summary":
        target_id, fallback = _restore_summary(conn, payload)
    else:
        raise TrashError("未知的垃圾箱条目类型")
    conn.execute("DELETE FROM trash_items WHERE id = ?", (item_id,))
    return {"kind": row["kind"], "target_id": target_id,
            "title": row["title"], "category_fallback": fallback}


def purge(conn, item_id: int) -> bool:
    """彻底删除一条，不可恢复。"""
    cur = conn.execute("DELETE FROM trash_items WHERE id = ?", (item_id,))
    return cur.rowcount > 0


def clear(conn) -> int:
    """清空垃圾箱，返回清掉的条数。"""
    return conn.execute("DELETE FROM trash_items").rowcount


def _insert(conn, table: str, data: dict, overrides: dict | None = None) -> int:
    """按快照里还存在的列插入一行；id 默认丢掉重新发号（除非 overrides 显式给）。"""
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    values = {k: v for k, v in (data or {}).items() if k in cols and k != "id"}
    for key, value in (overrides or {}).items():
        if key in cols:
            values[key] = value
    if not values:
        raise TrashError("这条记录的快照已损坏，无法恢复")
    names = ", ".join(values)
    marks = ", ".join("?" * len(values))
    cur = conn.execute(
        f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(values.values()))
    return cur.lastrowid


def _free_id(conn, table: str, old_id) -> bool:
    """原主键还空着吗？空着就复用，让指向它的草稿自动接回来。"""
    if not old_id:
        return False
    return conn.execute(
        f"SELECT 1 FROM {table} WHERE id = ?", (old_id,)).fetchone() is None


def _ensure_category(conn, module_id) -> tuple[int, bool]:
    """分类还在就用原来的；被删了（分类空着才能删）就落到「未分类」。"""
    if module_id and conn.execute(
        "SELECT 1 FROM modules WHERE id = ?", (module_id,)
    ).fetchone() is not None:
        return module_id, False
    row = conn.execute(
        "SELECT id FROM modules WHERE name = ?", (FALLBACK_CATEGORY,)
    ).fetchone()
    if row is not None:
        return row["id"], True
    new_id = conn.execute(
        "INSERT INTO modules (name, sort_order, created_at) "
        "VALUES (?, COALESCE((SELECT MAX(sort_order) FROM modules) + 1, 0), ?)",
        (FALLBACK_CATEGORY, now()),
    ).lastrowid
    return new_id, True


def _restore_question(conn, payload: dict) -> tuple[int, bool]:
    data = payload.get("question") or {}
    if not data:
        raise TrashError("这道题的快照已损坏，无法恢复")
    module_id, fallback = _ensure_category(conn, data.get("module_id"))

    set_id = data.get("set_id")
    if set_id and conn.execute(
        "SELECT 1 FROM question_sets WHERE id = ?", (set_id,)
    ).fetchone() is None:
        set_id = None

    overrides = {"module_id": module_id, "set_id": set_id}
    if _free_id(conn, "questions", data.get("id")):
        overrides["id"] = data["id"]
    question_id = _insert(conn, "questions", data, overrides)

    if payload.get("answer"):
        _insert(conn, "answers", payload["answer"], {"question_id": question_id})
    for item in payload.get("answer_versions") or []:
        _insert(conn, "answer_versions", item, {"question_id": question_id})
    if payload.get("review"):
        _insert(conn, "reviews", payload["review"], {"question_id": question_id})
    for item in payload.get("review_versions") or []:
        _insert(conn, "review_versions", item, {"question_id": question_id})
    for item in payload.get("review_debates") or []:
        _insert(conn, "review_debates", item, {"question_id": question_id})
    if payload.get("reference"):
        _insert(conn, "reference_answers", payload["reference"],
                {"question_id": question_id})
    for item in payload.get("reference_versions") or []:
        _insert(conn, "reference_answer_versions", item, {"question_id": question_id})
    for item in payload.get("reference_debates") or []:
        _insert(conn, "reference_answer_debates", item, {"question_id": question_id})
    view = payload.get("view")
    if view:
        conn.execute(
            "INSERT OR REPLACE INTO question_views (question_id, viewed_at) "
            "VALUES (?, ?)",
            (question_id, view.get("viewed_at") or now()),
        )
    return question_id, fallback


def _restore_summary(conn, payload: dict) -> tuple[int, bool]:
    data = payload.get("summary") or {}
    if not data:
        raise TrashError("这篇知识总结的快照已损坏，无法恢复")
    module_id, fallback = _ensure_category(conn, data.get("module_id"))

    overrides = {"module_id": module_id}
    if _free_id(conn, "knowledge_summaries", data.get("id")):
        overrides["id"] = data["id"]
    summary_id = _insert(conn, "knowledge_summaries", data, overrides)

    session = payload.get("qa_session")
    if session:
        # 会话跟着总结一起回来；它自己的 id 不复用（没有别处引用它）
        session_id = _insert(conn, "qa_sessions", session, {"summary_id": summary_id})
        for item in payload.get("qa_messages") or []:
            _insert(conn, "qa_chat_messages", item, {"session_id": session_id})
        for item in payload.get("qa_questions") or []:
            question_id = item.get("question_id")
            if question_id and conn.execute(
                "SELECT 1 FROM questions WHERE id = ?", (question_id,)
            ).fetchone() is None:
                question_id = None
            _insert(conn, "qa_questions", item,
                    {"session_id": session_id, "question_id": question_id})
    view = payload.get("view")
    if view:
        conn.execute(
            "INSERT OR REPLACE INTO summary_views (summary_id, viewed_at) "
            "VALUES (?, ?)",
            (summary_id, view.get("viewed_at") or now()),
        )
    for item in payload.get("annotations") or []:
        _insert(conn, "summary_annotations", item, {"summary_id": summary_id})
    for item in payload.get("segments") or []:
        _insert(conn, "summary_segments", item, {"summary_id": summary_id})
    return summary_id, fallback
