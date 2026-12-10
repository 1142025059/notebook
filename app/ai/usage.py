"""AI 用量流水：每一次真正花钱的调用记一行，供「用量监控」页看。

记什么：能力（reviewer / reference_answer / tts …）、模型、提供商、token 或字符数、
估算金额、耗时、成功与否。金额在写入时按 ai_prices 算好存下，之后改单价不会
改写历史账。

原则：
- 记录本身绝不能影响主流程。写日志失败只打 warning，调用该返回什么还返回什么。
- 没填单价的模型照记 token / 字符，金额记 0——不猜价格，也不假装知道。
"""

import logging
from urllib.parse import urlsplit

from ..db import db, now

logger = logging.getLogger(__name__)

KIND_CHAT = "chat"
KIND_TTS = "tts"

# 能力的显示名，页面上按这个分组；不在表里的直接用 key
CAPABILITY_LABELS = {
    "importer": "AI 导入拆题",
    "importer_vision": "AI 导入图片识别",
    "reviewer": "AI 评审填入",
    "review_debate": "AI 评审辩论",
    "reference_answer": "AI 参考答案",
    "reference_answer_debate": "AI 参考答案辩论",
    "resume_quiz": "简历 AI 出题",
    "qa_chat": "知识问答",
    "knowledge_agent": "知识问答 Agent",
    "resume_ask": "简历询问",
    "summary_ask": "知识总结问答",
    "similarity_vector": "相似题向量",
    "tts": "语音播报",
    "": "未标注",
}


def capability_label(key: str) -> str:
    return CAPABILITY_LABELS.get(key, key or "未标注")


def provider_of(base_url: str) -> str:
    """从接口地址取域名，作为提供商标识（与参考答案里记 provider 的口径一致）。"""
    return urlsplit(base_url or "").hostname or ""


def _price_row(conn, model: str):
    """按模型名找单价：优先精确匹配，其次最长前缀（如 qwen3-tts-flash-realtime → qwen3-tts-flash）。"""
    rows = conn.execute("SELECT * FROM ai_prices").fetchall()
    best = None
    for row in rows:
        name = row["model"] or ""
        if not name or not model:
            continue
        if model == name:
            return row
        if model.startswith(name) and (best is None or len(name) > len(best["model"])):
            best = row
    return best


def estimate(conn, kind: str, model: str, prompt_tokens: int = 0,
             completion_tokens: int = 0, chars: int = 0) -> float:
    """按当前单价估算金额（元）。没填价就是 0。"""
    row = _price_row(conn, model)
    if row is None:
        return 0.0
    if kind == KIND_TTS:
        return round(chars / 1_000_000 * (row["per_1m_chars"] or 0), 6)
    return round(
        prompt_tokens / 1_000_000 * (row["input_per_1m"] or 0)
        + completion_tokens / 1_000_000 * (row["output_per_1m"] or 0),
        6,
    )


def record(conn, kind: str = KIND_CHAT, capability: str = "", model: str = "",
           provider: str = "", prompt_tokens: int = 0, completion_tokens: int = 0,
           chars: int = 0, ok: bool = True, note: str = "") -> None:
    """写一条流水（调用方持有连接时用）。"""
    cost = estimate(conn, kind, model, prompt_tokens, completion_tokens, chars)
    conn.execute(
        "INSERT INTO ai_usage (kind, capability, model, provider, prompt_tokens, "
        "completion_tokens, chars, cost, ok, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (kind, capability or "", model or "", provider or "",
         int(prompt_tokens or 0), int(completion_tokens or 0), int(chars or 0),
         cost, 1 if ok else 0, (note or "")[:200], now()),
    )


def record_safe(conn_factory=db, **kwargs) -> None:
    """自己开连接记一条，任何异常都吞掉——记账不能把主流程搞挂。"""
    try:
        with conn_factory() as conn:
            record(conn, **kwargs)
    except Exception:  # noqa: BLE001
        logger.warning("记录 AI 用量失败", exc_info=True)


def record_call(kind: str = KIND_CHAT, capability: str = "", model: str = "",
                base_url: str = "", prompt_tokens: int = 0,
                completion_tokens: int = 0, chars: int = 0,
                ok: bool = True, note: str = "") -> None:
    """给调用点用的便捷入口：传 base_url 自动取提供商域名。"""
    record_safe(kind=kind, capability=capability, model=model,
                provider=provider_of(base_url), prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens, chars=chars,
                ok=ok, note=note)


# ---------- 页面查询 ----------

def _range_start(days: int) -> str:
    if days <= 0:
        return ""
    from datetime import date, timedelta
    return (date.today() - timedelta(days=days - 1)).strftime("%Y-%m-%d") + " 00:00:00"


def totals(conn, since: str = "") -> dict:
    row = conn.execute(
        "SELECT COUNT(*) AS calls, COALESCE(SUM(cost), 0) AS cost, "
        "COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
        "COALESCE(SUM(completion_tokens), 0) AS completion_tokens, "
        "COALESCE(SUM(chars), 0) AS chars, "
        "COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS fails "
        "FROM ai_usage WHERE created_at >= ?",
        (since,),
    ).fetchone()
    return dict(row)


def daily(conn, days: int = 30) -> list[dict]:
    since = _range_start(days)
    rows = conn.execute(
        "SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS calls, "
        "COALESCE(SUM(cost), 0) AS cost "
        "FROM ai_usage WHERE created_at >= ? GROUP BY day ORDER BY day",
        (since,),
    ).fetchall()
    return [dict(r) for r in rows]


def by_capability(conn, since: str = "") -> list[dict]:
    rows = conn.execute(
        "SELECT capability, COUNT(*) AS calls, COALESCE(SUM(cost), 0) AS cost, "
        "COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS tokens, "
        "COALESCE(SUM(chars), 0) AS chars "
        "FROM ai_usage WHERE created_at >= ? GROUP BY capability ORDER BY cost DESC, calls DESC",
        (since,),
    ).fetchall()
    return [dict(r) for r in rows]


def by_model(conn, since: str = "") -> list[dict]:
    rows = conn.execute(
        "SELECT model, COUNT(*) AS calls, COALESCE(SUM(cost), 0) AS cost, "
        "COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS tokens, "
        "COALESCE(SUM(chars), 0) AS chars "
        "FROM ai_usage WHERE created_at >= ? GROUP BY model ORDER BY cost DESC, calls DESC",
        (since,),
    ).fetchall()
    return [dict(r) for r in rows]


def recent(conn, limit: int = 60) -> list[dict]:
    rows = conn.execute(
        "SELECT id, kind, capability, model, provider, prompt_tokens, completion_tokens, "
        "chars, cost, ok, note, created_at FROM ai_usage ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def known_models(conn) -> list[str]:
    """出现过的模型 + 各能力当前配置的模型，用来列单价输入框。"""
    names = {r["model"] for r in conn.execute(
        "SELECT DISTINCT model FROM ai_usage WHERE model != ''").fetchall()}
    names.update({r["model"] for r in conn.execute(
        "SELECT DISTINCT model FROM ai_capability_configs WHERE model != ''").fetchall()})
    return sorted(names)


def prices(conn) -> list[dict]:
    rows = conn.execute("SELECT * FROM ai_prices ORDER BY model").fetchall()
    return [dict(r) for r in rows]


def price_map(conn) -> dict:
    return {r["model"]: dict(r) for r in prices(conn)}


def save_price(conn, model: str, input_per_1m=0, output_per_1m=0, per_1m_chars=0) -> None:
    def _num(value):
        try:
            return max(0.0, float(value or 0))
        except (TypeError, ValueError):
            return 0.0

    conn.execute(
        "INSERT INTO ai_prices (model, input_per_1m, output_per_1m, per_1m_chars, updated_at) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(model) DO UPDATE SET "
        "input_per_1m = excluded.input_per_1m, output_per_1m = excluded.output_per_1m, "
        "per_1m_chars = excluded.per_1m_chars, updated_at = excluded.updated_at",
        (model, _num(input_per_1m), _num(output_per_1m), _num(per_1m_chars), now()),
    )


def purge(conn, days: int) -> int:
    """删掉超过 N 天的流水；返回删除行数。"""
    from datetime import date, timedelta
    cutoff = (date.today() - timedelta(days=days)).strftime("%Y-%m-%d") + " 00:00:00"
    cur = conn.execute("DELETE FROM ai_usage WHERE created_at < ?", (cutoff,))
    return cur.rowcount or 0
