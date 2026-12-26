"""知识总结段落分割：选中正文的一段文字做浅绿色标识。

与「批注」相互独立：不保存任何说明文字，只记录选区位置和选中原文；
目前只负责颜色渲染，后续可以在这张表上扩展用途。本模块不依赖 FastAPI。
"""
from .db import now

MAX_SEGMENT_QUOTE = 5000


class SegmentError(ValueError):
    """段落分割的校验错误，消息可直接展示给用户。"""


def _normalize_quote(quote: str) -> str:
    quote = (quote or "").strip()
    if not quote:
        raise SegmentError("选中的内容不能为空")
    if len(quote) > MAX_SEGMENT_QUOTE:
        raise SegmentError(f"选中的内容不能超过 {MAX_SEGMENT_QUOTE} 个字符")
    return quote


def list_summary_segments(conn, summary_id: int) -> list:
    return conn.execute(
        """
        SELECT id, summary_id, start_offset, end_offset, quote, created_at, updated_at
        FROM summary_segments
        WHERE summary_id = ?
        ORDER BY start_offset ASC, id ASC
        """,
        (summary_id,),
    ).fetchall()


def get_summary_segment(conn, summary_id: int, segment_id: int):
    return conn.execute(
        "SELECT * FROM summary_segments WHERE id = ? AND summary_id = ?",
        (segment_id, summary_id),
    ).fetchone()


def create_summary_segment(conn, summary_id: int, start_offset: int,
                           end_offset: int, quote: str) -> tuple[dict, bool]:
    """新增一段段落分割；同一篇里完全相同的起止位置视为重复，直接返回已有记录。

    返回 (segment_dict, existed)。
    """
    quote = _normalize_quote(quote)
    try:
        start = int(start_offset)
        end = int(end_offset)
    except (TypeError, ValueError):
        raise SegmentError("段落分割位置无效")
    if start < 0 or end <= start:
        raise SegmentError("段落分割位置无效")
    existing = conn.execute(
        "SELECT * FROM summary_segments "
        "WHERE summary_id = ? AND start_offset = ? AND end_offset = ? "
        "ORDER BY id LIMIT 1",
        (summary_id, start, end),
    ).fetchone()
    if existing is not None:
        return dict(existing), True
    ts = now()
    cur = conn.execute(
        "INSERT INTO summary_segments "
        "(summary_id, start_offset, end_offset, quote, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (summary_id, start, end, quote, ts, ts),
    )
    row = get_summary_segment(conn, summary_id, cur.lastrowid)
    return dict(row), False


def delete_summary_segment(conn, summary_id: int, segment_id: int) -> bool:
    cur = conn.execute(
        "DELETE FROM summary_segments WHERE id = ? AND summary_id = ?",
        (segment_id, summary_id),
    )
    return cur.rowcount > 0