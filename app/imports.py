"""待审批导入批次：MCP 只能提交，用户在网页逐条确认后才入库。

批次和数据分离：import_batches 记录一次提交（来源、默认分类、指纹），
import_items 保存每一条待审批内容。审批时复用 questions/summaries 的写入逻辑。
"""
import hashlib
import json

from .db import now
from .questions import ensure_question_set, get_category, normalize_title
from .render import clean_empty_headings

KIND_LABELS = {"question": "题目", "summary": "知识总结"}
MAX_ITEMS = 1000  # 与 AI 导入的单次解析上限对齐（app/ai/importer.py 的 MAX_QUESTIONS）
MAX_LABEL = 80
MAX_TITLE = 2000
MAX_CONTENT = 100000
# 提交方信息只是展示用的短标签，不做严格校验：MCP 握手里的客户端名/版本可能很长，
# 超长直接截断比让整批上传失败更合适。
MAX_PROVENANCE = 80


def _provenance(value) -> str:
    """归一化 agent/model：去首尾空白、压成一行、截断到固定长度。"""
    text = " ".join(str(value or "").split())
    return text[:MAX_PROVENANCE]



class BatchError(ValueError):
    """导入批次的校验/状态错误，消息可直接展示给用户。"""


def resolve_category(conn, category):
    """按 id 或名称取分类；找不到返回 None。"""
    if isinstance(category, bool):
        return None
    if isinstance(category, int):
        return get_category(conn, category)
    raw = str(category or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return get_category(conn, int(raw))
    return conn.execute("SELECT * FROM modules WHERE name = ?", (raw,)).fetchone()


def _category_names(conn) -> str:
    names = [r["name"] for r in conn.execute(
        "SELECT name FROM modules ORDER BY sort_order, id"
    )]
    return "、".join(names) if names else "无"


def _require_category(conn, category):
    row = resolve_category(conn, category)
    if row is None:
        raise BatchError(f"分类不存在：{category}。请先在网页创建分类，可用分类：{_category_names(conn)}")
    return row


def _clean_content(raw) -> str:
    return clean_empty_headings((raw or "").strip())


def _normalize_items(conn, kind: str, items: list, category_id: int) -> list[dict]:
    if not items:
        raise BatchError("items 不能为空")
    if len(items) > MAX_ITEMS:
        raise BatchError(f"一次最多提交 {MAX_ITEMS} 条")

    rows: list[dict] = []
    errors: list[str] = []
    for i, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            errors.append(f"第 {i} 条格式不正确")
            continue
        title = normalize_title(item.get("title"))
        if not title:
            errors.append(f"第 {i} 条标题不能为空")
        elif len(title) > MAX_TITLE:
            errors.append(f"第 {i} 条标题超过 {MAX_TITLE} 个字符")

        raw_content = item.get("content") if kind == "summary" else item.get("answer")
        content = _clean_content(raw_content)
        if kind == "summary" and not content:
            errors.append(f"第 {i} 条正文不能为空")
        if len(content) > MAX_CONTENT:
            errors.append(f"第 {i} 条正文超过 {MAX_CONTENT} 个字符")

        # 参考答案只对题目批次有意义：提交时带了就存，入库时写成该题的参考答案；
        # 为空表示这条提交没带，入库后题目照旧只有回答。
        reference = _clean_content(item.get("reference")) if kind == "question" else ""
        if len(reference) > MAX_CONTENT:
            errors.append(f"第 {i} 条参考答案超过 {MAX_CONTENT} 个字符")

        rows.append({
            "category_id": category_id,
            "title": title,
            "content": content,
            "reference": reference,
        })

    if errors:
        raise BatchError("；".join(dict.fromkeys(errors)))
    return rows


def _fingerprint(kind: str, category_id: int, label: str, rows: list[dict]) -> str:
    payload = {
        "kind": kind,
        "category_id": category_id,
        "label": label,
        "items": [{"title": r["title"], "content": r["content"],
                   "reference": r.get("reference", "")} for r in rows],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _item_counts(conn, batch_id: int) -> dict:
    row = conn.execute(
        """
        SELECT COUNT(*) AS total,
               COALESCE(SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END), 0) AS pending,
               COALESCE(SUM(CASE WHEN status = 'approved' THEN 1 ELSE 0 END), 0) AS approved,
               COALESCE(SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END), 0) AS skipped
        FROM import_items WHERE batch_id = ?
        """,
        (batch_id,),
    ).fetchone()
    return {key: row[key] for key in ("total", "pending", "approved", "skipped")}


def _batch_row(conn, batch_id: int):
    return conn.execute(
        """
        SELECT b.*, m.name AS category_name
        FROM import_batches b JOIN modules m ON m.id = b.default_category_id
        WHERE b.id = ?
        """,
        (batch_id,),
    ).fetchone()


def get_batch(conn, batch_id: int):
    row = _batch_row(conn, batch_id)
    if row is None:
        return None
    data = dict(row)
    data.pop("fingerprint", None)
    data["counts"] = _item_counts(conn, batch_id)
    data["kind_label"] = KIND_LABELS.get(row["kind"], row["kind"])
    return data


def get_batch_detail(conn, batch_id: int):
    batch = get_batch(conn, batch_id)
    if batch is None:
        return None
    items = conn.execute(
        """
        SELECT i.*, m.name AS category_name
        FROM import_items i JOIN modules m ON m.id = i.category_id
        WHERE i.batch_id = ?
        ORDER BY i.id
        """,
        (batch_id,),
    ).fetchall()
    return {"batch": batch, "items": items}


def list_batches(conn, status: str = "", limit: int = 0) -> list:
    sql = """
        SELECT b.*, m.name AS category_name,
               COUNT(i.id) AS total,
               COALESCE(SUM(CASE WHEN i.status = 'pending' THEN 1 ELSE 0 END), 0) AS pending,
               COALESCE(SUM(CASE WHEN i.status = 'approved' THEN 1 ELSE 0 END), 0) AS approved,
               COALESCE(SUM(CASE WHEN i.status = 'skipped' THEN 1 ELSE 0 END), 0) AS skipped
        FROM import_batches b
        JOIN modules m ON m.id = b.default_category_id
        LEFT JOIN import_items i ON i.batch_id = b.id
        WHERE 1 = 1
    """
    args: list = []
    if status:
        sql += " AND b.status = ?"
        args.append(status)
    sql += " GROUP BY b.id ORDER BY b.created_at DESC, b.id DESC"
    if limit:
        sql += " LIMIT ?"
        args.append(max(1, int(limit)))
    return conn.execute(sql, args).fetchall()


def list_pending_batches(conn, limit: int = 0) -> list:
    return list_batches(conn, "pending", limit)


def count_pending_batches(conn) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS c FROM import_batches WHERE status = 'pending'"
    ).fetchone()["c"]


def _stage(conn, kind: str, category, items: list, label: str = "",
           source: str = "mcp", agent: str = "", model: str = "") -> dict:
    label = (label or "").strip()
    if len(label) > MAX_LABEL:
        raise BatchError(f"批次标题不能超过 {MAX_LABEL} 个字符")
    category_row = _require_category(conn, category)
    rows = _normalize_items(conn, kind, items, category_row["id"])
    fingerprint = _fingerprint(kind, category_row["id"], label, rows)

    existing = conn.execute(
        "SELECT id FROM import_batches WHERE fingerprint = ? AND status = 'pending' "
        "ORDER BY id DESC LIMIT 1",
        (fingerprint,),
    ).fetchone()
    if existing is not None:
        data = get_batch(conn, existing["id"])
        data["existing"] = True
        return data

    ts = now()
    cur = conn.execute(
        "INSERT INTO import_batches "
        "(kind, default_category_id, label, source, agent, model, fingerprint, status, "
        "created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
        (kind, category_row["id"], label, (source or "mcp").strip(),
         _provenance(agent), _provenance(model), fingerprint, ts, ts),
    )
    batch_id = cur.lastrowid
    for row in rows:
        conn.execute(
            "INSERT INTO import_items "
            "(batch_id, category_id, title, content, reference, status, created_at, "
            " updated_at) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
            (batch_id, row["category_id"], row["title"], row["content"],
             row.get("reference", ""), ts, ts),
        )

    data = get_batch(conn, batch_id)
    data["existing"] = False
    return data


def stage_questions(conn, category, items: list, label: str = "",
                    source: str = "mcp", agent: str = "", model: str = "") -> dict:
    return _stage(conn, "question", category, items, label, source, agent, model)


def stage_summaries(conn, category, items: list, label: str = "",
                    source: str = "mcp", agent: str = "", model: str = "") -> dict:
    return _stage(conn, "summary", category, items, label, source, agent, model)


def _load_item(conn, item_id: int):
    return conn.execute(
        """
        SELECT i.*, b.kind, b.status AS batch_status, b.label, b.source,
               b.agent, b.model
        FROM import_items i JOIN import_batches b ON b.id = i.batch_id
        WHERE i.id = ?
        """,
        (item_id,),
    ).fetchone()


def _refresh_batch_status(conn, batch_id: int) -> str:
    counts = _item_counts(conn, batch_id)
    if counts["pending"] > 0:
        status = "pending"
    elif counts["approved"] > 0:
        status = "completed"
    else:
        status = "rejected"
    conn.execute(
        "UPDATE import_batches SET status = ?, updated_at = ? WHERE id = ?",
        (status, now(), batch_id),
    )
    return status


def save_item(conn, item_id: int, category_id: int, title: str, content: str,
              reference: str | None = None) -> None:
    """保存待审批条目的修改；reference 只对题目批次生效（None = 不改这一列）。"""
    item = _load_item(conn, item_id)
    if item is None:
        raise BatchError("条目不存在")
    if item["status"] != "pending" or item["batch_status"] != "pending":
        raise BatchError("该条目已处理，不能再修改")
    if get_category(conn, category_id) is None:
        raise BatchError("分类不存在")

    title = normalize_title(title)
    content = _clean_content(content)
    if not title:
        raise BatchError("标题不能为空")
    if len(title) > MAX_TITLE:
        raise BatchError(f"标题不能超过 {MAX_TITLE} 个字符")
    if item["kind"] == "summary" and not content:
        raise BatchError("正文不能为空")
    if len(content) > MAX_CONTENT:
        raise BatchError(f"正文不能超过 {MAX_CONTENT} 个字符")
    if reference is not None:
        reference = _clean_content(reference)
        if len(reference) > MAX_CONTENT:
            raise BatchError(f"参考答案不能超过 {MAX_CONTENT} 个字符")

    if reference is None:
        conn.execute(
            "UPDATE import_items SET category_id = ?, title = ?, content = ?, "
            "error = '', updated_at = ? WHERE id = ? AND status = 'pending'",
            (category_id, title, content, now(), item_id),
        )
        return
    conn.execute(
        "UPDATE import_items SET category_id = ?, title = ?, content = ?, "
        "reference = ?, error = '', updated_at = ? WHERE id = ? AND status = 'pending'",
        (category_id, title, content, reference, now(), item_id),
    )


def delete_item(conn, item_id: int) -> dict:
    item = _load_item(conn, item_id)
    if item is None:
        raise BatchError("条目不存在")
    if item["status"] != "pending" or item["batch_status"] != "pending":
        raise BatchError("该条目已处理，不能删除")

    batch_id = item["batch_id"]
    conn.execute("DELETE FROM import_items WHERE id = ? AND status = 'pending'", (item_id,))
    remaining = _item_counts(conn, batch_id)["total"]
    if remaining == 0:
        conn.execute("DELETE FROM import_batches WHERE id = ?", (batch_id,))
        return {"batch_id": batch_id, "batch_deleted": True}
    _refresh_batch_status(conn, batch_id)
    return {"batch_id": batch_id, "batch_deleted": False}


def approve_item(conn, item_id: int, category_id: int = 0,
                 title: str = "", content: str = "",
                 reference: str | None = None) -> dict:
    """把一条待审批内容写入题库或知识总结；重复调用返回已有结果。

    题目批次如果带了参考答案（提交时带来的，或审批页里补的），入库时一并写成
    该题的参考答案；没带就不建 reference_answers 行，题目只有回答。
    """
    item = _load_item(conn, item_id)
    if item is None:
        raise BatchError("条目不存在")
    if item["status"] == "approved":
        return {"already": True, "target_id": item["target_id"], "kind": item["kind"]}
    if item["status"] != "pending" or item["batch_status"] != "pending":
        raise BatchError("该条目已处理")

    category_id = int(category_id or item["category_id"])
    if get_category(conn, category_id) is None:
        raise BatchError("分类不存在")
    title = normalize_title(title or item["title"])
    content = _clean_content(content or item["content"])
    reference = _clean_content(item["reference"] if reference is None else reference)
    if not title:
        raise BatchError("标题不能为空")
    if len(title) > MAX_TITLE:
        raise BatchError(f"标题不能超过 {MAX_TITLE} 个字符")
    if item["kind"] == "summary" and not content:
        raise BatchError("正文不能为空")
    if len(content) > MAX_CONTENT:
        raise BatchError(f"正文不能超过 {MAX_CONTENT} 个字符")
    if len(reference) > MAX_CONTENT:
        raise BatchError(f"参考答案不能超过 {MAX_CONTENT} 个字符")

    ts = now()
    cur = conn.execute(
        "UPDATE import_items SET status = 'approved', category_id = ?, title = ?, "
        "content = ?, reference = ?, error = '', updated_at = ? "
        "WHERE id = ? AND status = 'pending'",
        (category_id, title, content, reference, ts, item_id),
    )
    if cur.rowcount == 0:
        current = _load_item(conn, item_id)
        return {"already": True, "target_id": current["target_id"], "kind": current["kind"]}

    if item["kind"] == "question":
        set_id = ensure_question_set(conn, item["label"])
        qcur = conn.execute(
            "INSERT INTO questions (module_id, set_id, title, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (category_id, set_id, title, ts, ts),
        )
        target_id = qcur.lastrowid
        if content:
            conn.execute(
                "INSERT INTO answers (question_id, content, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (target_id, content, ts, ts),
            )
        if reference:
            # 生成方记 MCP 上报的模型名，方便日后看出这份答案是谁写的
            conn.execute(
                "INSERT INTO reference_answers "
                "(question_id, content, provider, model, created_at, updated_at) "
                "VALUES (?, ?, '', ?, ?, ?)",
                (target_id, reference, item["model"] or "", ts, ts),
            )
    else:
        scur = conn.execute(
            "INSERT INTO knowledge_summaries "
            "(module_id, title, content, source, agent, model, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (category_id, title, content, item["source"] or "mcp",
             item["agent"] or "", item["model"] or "", ts, ts),
        )
        target_id = scur.lastrowid

    conn.execute(
        "UPDATE import_items SET target_id = ? WHERE id = ?", (target_id, item_id)
    )
    _refresh_batch_status(conn, item["batch_id"])
    return {"already": False, "target_id": target_id, "kind": item["kind"]}


def approve_batch(conn, batch_id: int) -> dict:
    batch = _batch_row(conn, batch_id)
    if batch is None:
        raise BatchError("批次不存在")
    if batch["status"] != "pending":
        raise BatchError("该批次已处理")
    items = conn.execute(
        "SELECT id FROM import_items WHERE batch_id = ? AND status = 'pending' ORDER BY id",
        (batch_id,),
    ).fetchall()
    created_ids = []
    for item in items:
        result = approve_item(conn, item["id"])
        # 只有本次真正新建的题目需要刷新相似度；知识总结不走这套
        if not result.get("already") and result.get("kind") == "question":
            created_ids.append(result["target_id"])
    return {
        "approved": len(items),
        "batch": get_batch(conn, batch_id),
        "created_ids": created_ids,
    }


def approve_all_pending(conn) -> dict:
    """审批列表页的「全部入库」：把当前所有待审批批次的剩余条目一次性入库。

    在同一个事务里逐批调用 approve_batch，任何一批失败都会整体回滚。
    """
    batches = list_batches(conn, "pending")
    approved = 0
    created_ids: list = []
    for batch in batches:
        result = approve_batch(conn, batch["id"])
        approved += result["approved"]
        created_ids.extend(result["created_ids"])
    return {
        "batches": len(batches),
        "approved": approved,
        "created_ids": created_ids,
    }


def reject_batch(conn, batch_id: int) -> int:
    batch = _batch_row(conn, batch_id)
    if batch is None:
        raise BatchError("批次不存在")
    if batch["status"] != "pending":
        raise BatchError("该批次已处理")
    ts = now()
    cur = conn.execute(
        "UPDATE import_items SET status = 'skipped', updated_at = ? "
        "WHERE batch_id = ? AND status = 'pending'",
        (ts, batch_id),
    )
    conn.execute(
        "UPDATE import_batches SET status = 'rejected', updated_at = ? WHERE id = ?",
        (ts, batch_id),
    )
    return cur.rowcount


def delete_batch(conn, batch_id: int) -> None:
    """删除已处理批次的审批记录；已入库的题目/知识总结保持不动。"""
    batch = _batch_row(conn, batch_id)
    if batch is None:
        raise BatchError("批次不存在")
    if batch["status"] == "pending":
        raise BatchError("待审批批次不能直接删除，请先入库或驳回")
    conn.execute("DELETE FROM import_batches WHERE id = ?", (batch_id,))


def clear_processed_batches(conn) -> int:
    """清空所有已处理（已通过/已驳回）的审批记录，不影响已入库内容。"""
    cur = conn.execute("DELETE FROM import_batches WHERE status != 'pending'")
    return cur.rowcount