"""知识总结：标题 + Markdown 正文，复用题库分类。

知识总结与「知识库」不同：后者是 PDF/网页/文件夹来源的解析文本，
这里是 Agent 或人工沉淀的成篇文章。本模块不依赖 FastAPI。
"""
from .db import now
from .questions import get_category
from .render import clean_empty_headings

MAX_SUMMARY_TITLE = 2000
MAX_SUMMARY_CONTENT = 100000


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


def search_summaries(conn, q: str = "", category_id: int = 0,
                     limit: int = 50, offset: int = 0) -> list:
    """按标题/正文检索，供 API 和 MCP 查重使用。"""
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