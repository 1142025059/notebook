"""每日任务：按日期组织，每天再按用户自定义的时间段记录内容。

一天（YYYY-MM-DD）下挂若干条时间段：开始时间、结束时间、内容都由用户自己设置，
按开始时间排序；没有预置模板，也不调用 AI。页面默认显示今天，可前后翻天、
用日期选择器或周日期条跳到任意一天。
"""
import re
from datetime import date, timedelta

from .db import now

DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
TIME_SECONDS_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d):[0-5]\d$")
MAX_CONTENT = 5000
WEEKDAY_LABELS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


class DailyError(ValueError):
    """每日任务的校验 / 状态错误，消息可直接展示给用户。"""


def today_str() -> str:
    return date.today().isoformat()


def parse_day(raw: str) -> date | None:
    """把 YYYY-MM-DD 解析成日期，格式或日期本身不合法时返回 None。"""
    raw = (raw or "").strip()
    if not DAY_RE.match(raw):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def normalize_day(raw: str, default: str = "") -> str:
    """规范化日期字符串；不合法时用 default 兜底，default 也为空则抛错。"""
    parsed = parse_day(raw)
    if parsed is None:
        if default:
            return default
        raise DailyError("日期格式应为 YYYY-MM-DD")
    return parsed.isoformat()


def _parse_time(raw: str) -> int:
    """把 HH:MM（也接受 HH:MM:SS）转成从 0 点起的分钟数，不合法返回 -1。"""
    raw = (raw or "").strip()
    if TIME_SECONDS_RE.match(raw):
        raw = raw[:5]
    if not TIME_RE.match(raw):
        return -1
    hour, minute = raw.split(":")
    return int(hour) * 60 + int(minute)


def normalize_time(raw: str, label: str = "时间") -> str:
    minutes = _parse_time(raw)
    if minutes < 0:
        raise DailyError(f"{label}格式应为 HH:MM（如 09:30）")
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def format_duration(minutes: int) -> str:
    """把分钟数写成「X 小时 Y 分钟 / X 小时 / Y 分钟」。"""
    if minutes <= 0:
        return ""
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"{hours} 小时 {mins} 分钟"
    if hours:
        return f"{hours} 小时"
    return f"{mins} 分钟"


def _validate_times(start_raw: str, end_raw: str) -> tuple[str, str, int]:
    """校验并规范化起止时间，返回 (开始, 结束, 时长分钟数)。"""
    start = normalize_time(start_raw, "开始时间")
    end = normalize_time(end_raw, "结束时间")
    start_min = _parse_time(start)
    end_min = _parse_time(end)
    if end_min <= start_min:
        raise DailyError("结束时间必须晚于开始时间")
    return start, end, end_min - start_min


def _normalize_content(raw: str) -> str:
    content = (raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(content) > MAX_CONTENT:
        raise DailyError(f"内容不能超过 {MAX_CONTENT} 字")
    return content


def list_slots(conn, day: str) -> list[dict]:
    """某一天的全部时间段，按开始时间排序，并带好时长展示字段。"""
    rows = conn.execute(
        "SELECT * FROM daily_slots WHERE day = ? ORDER BY start_time, end_time, id",
        (day,),
    ).fetchall()
    slots = []
    for row in rows:
        slot = dict(row)
        minutes = _parse_time(slot["end_time"]) - _parse_time(slot["start_time"])
        slot["duration_minutes"] = max(minutes, 0)
        slot["duration_text"] = format_duration(slot["duration_minutes"])
        slots.append(slot)
    return slots


def get_slot(conn, slot_id: int):
    return conn.execute("SELECT * FROM daily_slots WHERE id = ?", (slot_id,)).fetchone()


def create_slot(conn, day: str, start_time: str, end_time: str, content: str = "") -> int:
    day = normalize_day(day)
    start, end, _ = _validate_times(start_time, end_time)
    text = _normalize_content(content)
    ts = now()
    cur = conn.execute(
        "INSERT INTO daily_slots (day, start_time, end_time, content, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (day, start, end, text, ts, ts),
    )
    return cur.lastrowid


def update_slot(conn, slot_id: int, start_time: str, end_time: str,
                content: str = "") -> str:
    """修改一个时间段，返回它所属的日期（YYYY-MM-DD）。"""
    row = get_slot(conn, slot_id)
    if row is None:
        raise DailyError("时间段不存在，可能已经被删除")
    start, end, _ = _validate_times(start_time, end_time)
    text = _normalize_content(content)
    conn.execute(
        "UPDATE daily_slots SET start_time = ?, end_time = ?, content = ?, updated_at = ? "
        "WHERE id = ?",
        (start, end, text, now(), slot_id),
    )
    return row["day"]


def delete_slot(conn, slot_id: int) -> str:
    """删除一个时间段，返回它所属的日期（YYYY-MM-DD）。"""
    row = get_slot(conn, slot_id)
    if row is None:
        raise DailyError("时间段不存在，可能已经被删除")
    conn.execute("DELETE FROM daily_slots WHERE id = ?", (slot_id,))
    return row["day"]


def day_stats(slots: list[dict]) -> dict:
    total = sum(slot["duration_minutes"] for slot in slots)
    return {
        "count": len(slots),
        "total_minutes": total,
        "total_duration": format_duration(total),
    }


def day_title(day: str) -> dict:
    """页面顶部的日期展示信息：年月日、星期、今天 / 昨天 / 明天。"""
    d = date.fromisoformat(day)
    delta = (d - date.today()).days
    relative = {0: "今天", -1: "昨天", 1: "明天"}.get(delta, "")
    return {
        "date_text": f"{d.year}年{d.month}月{d.day}日",
        "weekday": WEEKDAY_LABELS[d.weekday()],
        "relative": relative,
        "is_today": delta == 0,
    }


def week_view(conn, day: str) -> list[dict]:
    """包含 day 的那一周（周一到周日）的日期条，带每天的时段数量。"""
    current = date.fromisoformat(day)
    monday = current - timedelta(days=current.weekday())
    days = [monday + timedelta(days=i) for i in range(7)]
    counts = {
        row["day"]: row["n"]
        for row in conn.execute(
            "SELECT day, COUNT(*) AS n FROM daily_slots "
            "WHERE day BETWEEN ? AND ? GROUP BY day",
            (days[0].isoformat(), days[-1].isoformat()),
        )
    }
    today = today_str()
    return [
        {
            "day": d.isoformat(),
            "weekday": WEEKDAY_LABELS[i],
            "month_day": f"{d.month}/{d.day}",
            "count": counts.get(d.isoformat(), 0),
            "is_today": d.isoformat() == today,
            "is_selected": d.isoformat() == day,
        }
        for i, d in enumerate(days)
    ]


def suggest_add_form(slots: list[dict]) -> dict:
    """「添加时间段」表单的默认值：接在当天最后一个时间段之后；没安排或已到深夜则默认 09:00–10:00。"""
    if slots:
        last_end = max(slot["end_time"] for slot in slots)
        last_min = _parse_time(last_end)
        if last_min < 23 * 60:
            end_min = min(last_min + 60, 23 * 60 + 59)
            return {
                "start_time": last_end,
                "end_time": f"{end_min // 60:02d}:{end_min % 60:02d}",
                "content": "",
            }
    return {"start_time": "09:00", "end_time": "10:00", "content": ""}