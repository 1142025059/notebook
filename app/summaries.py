"""知识总结：标题 + Markdown 正文，复用题库分类。

知识总结与「知识库」不同：后者是 PDF/网页/文件夹来源的解析文本，
这里是 Agent 或人工沉淀的成篇文章。本模块不依赖 FastAPI。
"""
from datetime import datetime

from .db import now
from .questions import get_category
from .render import clean_empty_headings

MAX_SUMMARY_TITLE = 2000
MAX_SUMMARY_CONTENT = 1_000_000  # 与 imports.MAX_CONTENT 对齐，允许完整长章节单篇保存


class SummaryError(ValueError):
    """知识总结的校验错误，消息可直接展示给用户。"""


def normalize_summary(title: str, content: str) -> tuple[str, str]:
    title = clean_empty_headings((title or "").strip())
    content = clean_empty_headings((content or "").strip())
    if not title:
        raise SummaryError("标题不能为空")
    if not content:
        raise SummaryError("正文不能为空")
    if len(title) > MAX_SUMMARY_TITLE:
        raise SummaryError(f"标题不能超过 {MAX_SUMMARY_TITLE} 个字符")
    if len(content) > MAX_SUMMARY_CONTENT:
        raise SummaryError(f"正文不能超过 {MAX_SUMMARY_CONTENT} 个字符")
    return title, content


def load_summary_categories(conn) -> list:
    """分类及其知识总结篇数。"""
    return conn.execute(
        """
        SELECT m.*, COUNT(s.id) AS total
        FROM modules m
        LEFT JOIN knowledge_summaries s ON s.module_id = m.id
        GROUP BY m.id
        ORDER BY m.sort_order, m.id
        """
    ).fetchall()


def get_summary(conn, summary_id: int):
    return conn.execute(
        """
        SELECT s.*, m.name AS category_name
        FROM knowledge_summaries s JOIN modules m ON m.id = s.module_id
        WHERE s.id = ?
        """,
        (summary_id,),
    ).fetchone()


def list_summaries(conn, category_id: int = 0, q: str = "") -> list:
    """列表页只取展示字段，不把整篇正文读进内存。"""
    q = (q or "").strip()
    sql = """
        SELECT s.id, s.module_id, s.title, s.source, s.created_at, s.updated_at,
               m.name AS category_name
        FROM knowledge_summaries s JOIN modules m ON m.id = s.module_id
        WHERE 1 = 1
    """
    args: list = []
    if category_id:
        sql += " AND s.module_id = ?"
        args.append(category_id)
    if q:
        sql += " AND (s.title LIKE ? OR s.content LIKE ?)"
        args.extend([f"%{q}%", f"%{q}%"])
    sql += " ORDER BY s.updated_at DESC, s.id DESC"
    return conn.execute(sql, args).fetchall()


def next_summary(conn, summary_id: int, module_id: int):
    """详情页「下一个」：沿用列表页顺序（updated_at DESC, id DESC），取同分类里排在当前条目后面的那篇。

    知识总结几乎不改，updated_at 基本稳定，所以按列表顺序往下走最符合直觉；
    已经是最后一篇时返回 None，页面就不显示「下一个」。
    """
    current = conn.execute(
        "SELECT updated_at, id FROM knowledge_summaries WHERE id = ?",
        (summary_id,),
    ).fetchone()
    if current is None:
        return None
    return conn.execute(
        """
        SELECT s.id, s.title
        FROM knowledge_summaries s
        WHERE s.module_id = ?
          AND (s.updated_at < ? OR (s.updated_at = ? AND s.id < ?))
        ORDER BY s.updated_at DESC, s.id DESC
        LIMIT 1
        """,
        (module_id, current["updated_at"], current["updated_at"], current["id"]),
    ).fetchone()


def prev_summary(conn, summary_id: int, module_id: int):
    """详情页「上一个」：next_summary 的镜像，条件取反、排序取反。

    已经在第一篇时返回 None，页面就不显示「上一个」。
    """
    current = conn.execute(
        "SELECT updated_at, id FROM knowledge_summaries WHERE id = ?",
        (summary_id,),
    ).fetchone()
    if current is None:
        return None
    return conn.execute(
        """
        SELECT s.id, s.title
        FROM knowledge_summaries s
        WHERE s.module_id = ?
          AND (s.updated_at > ? OR (s.updated_at = ? AND s.id > ?))
        ORDER BY s.updated_at ASC, s.id ASC
        LIMIT 1
        """,
        (module_id, current["updated_at"], current["updated_at"], current["id"]),
    ).fetchone()


def search_summaries(conn, q: str = "", category_id: int = 0,
                     limit: int = 50, offset: int = 0) -> list:
    """按标题/正文检索，供 API 和 MCP 使用。"""
    q = (q or "").strip()
    sql = """
        SELECT s.id, s.module_id, s.title, s.source, s.created_at, s.updated_at,
               m.name AS category_name
        FROM knowledge_summaries s JOIN modules m ON m.id = s.module_id
        WHERE 1 = 1
    """
    args: list = []
    if category_id:
        sql += " AND s.module_id = ?"
        args.append(category_id)
    if q:
        sql += " AND (s.title LIKE ? OR s.content LIKE ?)"
        args.extend([f"%{q}%", f"%{q}%"])
    sql += " ORDER BY s.updated_at DESC, s.id DESC LIMIT ? OFFSET ?"
    args.extend([max(1, min(int(limit or 50), 200)), max(0, int(offset or 0))])
    return conn.execute(sql, args).fetchall()


def create_summary(conn, module_id: int, title: str, content: str,
                   source: str = "web") -> int:
    title, content = normalize_summary(title, content)
    if get_category(conn, module_id) is None:
        raise SummaryError("分类不存在")
    ts = now()
    cur = conn.execute(
        "INSERT INTO knowledge_summaries "
        "(module_id, title, content, source, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (module_id, title, content, source, ts, ts),
    )
    return cur.lastrowid


def update_summary(conn, summary_id: int, module_id: int,
                   title: str, content: str) -> bool:
    if conn.execute(
        "SELECT id FROM knowledge_summaries WHERE id = ?", (summary_id,)
    ).fetchone() is None:
        return False
    title, content = normalize_summary(title, content)
    if get_category(conn, module_id) is None:
        raise SummaryError("分类不存在")
    conn.execute(
        "UPDATE knowledge_summaries SET module_id = ?, title = ?, content = ?, "
        "updated_at = ? WHERE id = ?",
        (module_id, title, content, now(), summary_id),
    )
    return True


def delete_summary(conn, summary_id: int) -> bool:
    cur = conn.execute("DELETE FROM knowledge_summaries WHERE id = ?", (summary_id,))
    return cur.rowcount > 0


# ---------- 批注：给正文里选中一段文字写说明 ----------

MAX_ANNOTATION_QUOTE = 5000
MAX_ANNOTATION_NOTE = 5000


def _normalize_annotation_note(note: str) -> str:
    note = (note or "").strip()
    if not note:
        raise SummaryError("批注内容不能为空")
    if len(note) > MAX_ANNOTATION_NOTE:
        raise SummaryError(f"批注内容不能超过 {MAX_ANNOTATION_NOTE} 个字符")
    return note


def list_summary_annotations(conn, summary_id: int) -> list:
    return conn.execute(
        """
        SELECT id, summary_id, start_offset, end_offset, quote, note,
               created_at, updated_at
        FROM summary_annotations
        WHERE summary_id = ?
        ORDER BY start_offset ASC, id ASC
        """,
        (summary_id,),
    ).fetchall()


def get_summary_annotation(conn, summary_id: int, annotation_id: int):
    return conn.execute(
        "SELECT * FROM summary_annotations WHERE id = ? AND summary_id = ?",
        (annotation_id, summary_id),
    ).fetchone()


def create_summary_annotation(conn, summary_id: int, start_offset: int,
                              end_offset: int, quote: str, note: str) -> dict:
    quote = (quote or "").strip()
    if not quote:
        raise SummaryError("选中的内容不能为空")
    if len(quote) > MAX_ANNOTATION_QUOTE:
        raise SummaryError(f"选中的内容不能超过 {MAX_ANNOTATION_QUOTE} 个字符")
    note = _normalize_annotation_note(note)
    try:
        start = int(start_offset)
        end = int(end_offset)
    except (TypeError, ValueError):
        raise SummaryError("批注位置无效")
    if start < 0 or end <= start:
        raise SummaryError("批注位置无效")
    ts = now()
    cur = conn.execute(
        "INSERT INTO summary_annotations "
        "(summary_id, start_offset, end_offset, quote, note, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (summary_id, start, end, quote, note, ts, ts),
    )
    row = get_summary_annotation(conn, summary_id, cur.lastrowid)
    return dict(row)


def update_summary_annotation(conn, summary_id: int, annotation_id: int,
                              note: str):
    if get_summary_annotation(conn, summary_id, annotation_id) is None:
        return None
    note = _normalize_annotation_note(note)
    conn.execute(
        "UPDATE summary_annotations SET note = ?, updated_at = ? "
        "WHERE id = ? AND summary_id = ?",
        (note, now(), annotation_id, summary_id),
    )
    return dict(get_summary_annotation(conn, summary_id, annotation_id))


def delete_summary_annotation(conn, summary_id: int, annotation_id: int) -> bool:
    cur = conn.execute(
        "DELETE FROM summary_annotations WHERE id = ? AND summary_id = ?",
        (annotation_id, summary_id),
    )
    return cur.rowcount > 0


# ---------- 浏览历史：一篇一条，重复访问只刷新时间 ----------

def record_summary_view(conn, summary_id: int) -> None:
    """记下「打开过这篇总结」。

    时间精确到微秒：连着点开几篇常在同一秒内，秒级时间戳分不出先后。
    """
    conn.execute(
        """
        INSERT INTO summary_views (summary_id, viewed_at) VALUES (?, ?)
        ON CONFLICT(summary_id) DO UPDATE SET viewed_at = excluded.viewed_at
        """,
        (summary_id, datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")),
    )


def list_recent_summary_views(conn, limit: int = 300) -> list:
    """最近浏览的知识总结（一篇一条），按浏览时间倒序；总结已删掉的不返回。"""
    return conn.execute(
        """
        SELECT v.viewed_at, s.id, s.title, s.module_id,
               m.name AS category_name
        FROM summary_views v
        JOIN knowledge_summaries s ON s.id = v.summary_id
        JOIN modules m ON m.id = s.module_id
        ORDER BY v.viewed_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()


def clear_summary_views(conn) -> None:
    conn.execute("DELETE FROM summary_views")