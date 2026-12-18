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
from .capabilities import get_capability

logger = logging.getLogger(__name__)

KIND_CHAT = "chat"
KIND_TTS = "tts"

# 内置参考价（元 / 百万 token 或 百万字符），2026-12 官方价：
#   qwen3.8-flash  输入未命中 0.8 / 输出 2.7 / 缓存命中输入 0.1
#   qwen3.8-max    输入未命中 12  / 输出 36
#   DeepSeek       缓存命中 0.02 / 未命中 1 / 输出 4（低谷价，高峰时段翻倍）
#   qwen3-tts-flash 0.8 元/万字符 = 8 元/百万字符
# 只收有据可查的；没列到的模型照记用量、金额算 0，页面上可以自己补。
# 缓存命中单价留 0 表示不享受缓存折扣、按未命中价计。
# 表里存了某个模型（哪怕全填 0）就以表为准，不会被参考价覆盖。
DEFAULT_PRICES = {
    # 通义千问（阿里百炼 · 华北2北京，元/百万 token）
    "qwen3.8-flash": {"input_per_1m": 0.8, "cache_hit_per_1m": 0.1,
                      "output_per_1m": 2.7, "per_1m_chars": 0.0},
    "qwen3.8-max": {"input_per_1m": 12.0, "cache_hit_per_1m": 0.0,
                    "output_per_1m": 36.0, "per_1m_chars": 0.0},
    # 向量模型只有输入计费，输出不收费
    "qwen3.7-text-embedding": {"input_per_1m": 0.5, "cache_hit_per_1m": 0.0,
                               "output_per_1m": 0.0, "per_1m_chars": 0.0},
    "qwen3.7-text-embedding-flash": {"input_per_1m": 0.125, "cache_hit_per_1m": 0.0,
                                     "output_per_1m": 0.0, "per_1m_chars": 0.0},
    # 语音按字符计费（0.8 元/万字符）
    "qwen3-tts-flash": {"input_per_1m": 0.0, "cache_hit_per_1m": 0.0,
                        "output_per_1m": 0.0, "per_1m_chars": 8.0},
    # DeepSeek 官方低谷价（元/百万 token）：缓存命中 0.02 / 未命中 1 / 输出 4
    "deepseek-flash": {"input_per_1m": 1.0, "cache_hit_per_1m": 0.02,
                       "output_per_1m": 4.0, "per_1m_chars": 0.0},
    "deepseek-v4.1-flash": {"input_per_1m": 1.0, "cache_hit_per_1m": 0.02,
                            "output_per_1m": 4.0, "per_1m_chars": 0.0},
    "deepseek-v4-pro": {"input_per_1m": 4.69, "cache_hit_per_1m": 0.0,
                        "output_per_1m": 14.06, "per_1m_chars": 0.0},
}

def capability_label(key: str) -> str:
    """能力显示名统一取 capabilities.py 的 name，避免两处手写名字漂移。"""
    cap = get_capability(key) if key else None
    if cap:
        return cap["name"]
    return key or "未标注"


def provider_of(base_url: str) -> str:
    """从接口地址取域名，作为提供商标识（与参考答案里记 provider 的口径一致）。"""
    return urlsplit(base_url or "").hostname or ""


def _default_price(model: str):
    """内置参考价，同样按最长前缀匹配（qwen3.8-flash-0902 → qwen3.8-flash）。"""
    best_name = ""
    for name in DEFAULT_PRICES:
        if model == name:
            return {"model": name, **DEFAULT_PRICES[name]}
        if model.startswith(name) and len(name) > len(best_name):
            best_name = name
    if best_name:
        return {"model": best_name, **DEFAULT_PRICES[best_name]}
    return None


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
    return best if best is not None else _default_price(model)


def _num(row, key: str) -> float:
    """安全读取单价字段：老库缺列 / 值为空都按 0 处理。"""
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        value = 0
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def parse_cache_tokens(prompt_tokens: int = 0, cache_hit_tokens=0,
                       cache_miss_tokens=0) -> tuple[int, int]:
    """把输入 token 拆成（缓存命中，缓存未命中）。

    上游没给任何缓存明细时，全部按未命中计（与旧口径一致，不会因为缺字段
    反而把输入算成便宜的缓存价）。只给了一边时用 prompt_tokens 补另一边；
    两边都给但与 prompt_tokens 对不上时以命中数为准补齐未命中，避免重复计费。
    """
    prompt = max(0, int(prompt_tokens or 0))
    hit = max(0, int(cache_hit_tokens or 0))
    miss = max(0, int(cache_miss_tokens or 0))
    if hit <= 0 and miss <= 0:
        return 0, prompt
    if miss <= 0:
        hit = min(hit, prompt)
        return hit, max(0, prompt - hit)
    if hit <= 0:
        miss = min(miss, prompt)
        return max(0, prompt - miss), miss
    if prompt > 0 and hit + miss != prompt:
        hit = min(hit, prompt)
        miss = max(0, prompt - hit)
    return hit, miss


def normalize_usage(usage: dict | None) -> dict:
    """把上游返回的 usage 归一成计费需要的字段。

    DeepSeek 用 prompt_cache_hit_tokens / prompt_cache_miss_tokens；
    OpenAI 兼容网关多把命中数放在 prompt_tokens_details.cached_tokens。
    """
    data = usage if isinstance(usage, dict) else {}
    prompt = max(0, int(data.get("prompt_tokens") or 0))
    completion = max(0, int(data.get("completion_tokens") or 0))
    hit_raw = data.get("prompt_cache_hit_tokens")
    miss_raw = data.get("prompt_cache_miss_tokens")
    if hit_raw is None:
        details = data.get("prompt_tokens_details")
        if isinstance(details, dict):
            hit_raw = details.get("cached_tokens")
    reported = hit_raw is not None or miss_raw is not None
    hit, miss = parse_cache_tokens(prompt, hit_raw or 0, miss_raw or 0)
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "cache_hit_tokens": hit, "cache_miss_tokens": miss,
            "cache_reported": reported}


def price_for(conn, model: str) -> dict:
    """当前生效单价（元 / 百万 token 或百万字符）；没填价的模型全部为 0。"""
    row = _price_row(conn, model)
    if row is None:
        return {"input_per_1m": 0.0, "cache_hit_per_1m": 0.0,
                "output_per_1m": 0.0, "per_1m_chars": 0.0}
    return {"input_per_1m": _num(row, "input_per_1m"),
            "cache_hit_per_1m": _num(row, "cache_hit_per_1m"),
            "output_per_1m": _num(row, "output_per_1m"),
            "per_1m_chars": _num(row, "per_1m_chars")}


def _effective_hit_price(prices: dict) -> float:
    """缓存命中单价：填了正数按它，留 0 表示不享受折扣、按未命中价计。"""
    hit = prices.get("cache_hit_per_1m") or 0.0
    return hit if hit > 0 else (prices.get("input_per_1m") or 0.0)


def estimate(conn, kind: str, model: str, prompt_tokens: int = 0,
             completion_tokens: int = 0, chars: int = 0,
             cache_hit_tokens: int = 0, cache_miss_tokens: int = 0) -> float:
    """按当前单价估算金额（元）。没填价就是 0。"""
    prices = price_for(conn, model)
    if kind == KIND_TTS:
        return round(chars / 1_000_000 * prices["per_1m_chars"], 8)
    hit, miss = parse_cache_tokens(prompt_tokens, cache_hit_tokens, cache_miss_tokens)
    return round(
        hit / 1_000_000 * _effective_hit_price(prices)
        + miss / 1_000_000 * prices["input_per_1m"]
        + completion_tokens / 1_000_000 * prices["output_per_1m"],
        8,
    )


def build_billing(conn, *, kind: str = KIND_CHAT, capability: str = "",
                  model: str = "", base_url: str = "",
                  prompt_tokens: int = 0, completion_tokens: int = 0,
                  cache_hit_tokens: int = 0, cache_miss_tokens: int = 0,
                  cache_reported: bool = True, context_window: int = 0,
                  estimated: bool = False) -> dict:
    """生成一轮对话的计费快照（可直接 JSON 落库，供聊天页弹层展示）。

    快照里存下当轮单价与各项金额，之后改单价不会改写历史消息的账。
    estimated=True 表示历史消息缺缓存明细，按当前单价估算（弹层会注明）。
    """
    prices = price_for(conn, model)
    prompt = max(0, int(prompt_tokens or 0))
    completion = max(0, int(completion_tokens or 0))
    hit, miss = parse_cache_tokens(prompt, cache_hit_tokens, cache_miss_tokens)
    hit_price = _effective_hit_price(prices)
    in_price = prices["input_per_1m"]
    out_price = prices["output_per_1m"]
    amounts = {
        "cache_hit": round(hit / 1_000_000 * hit_price, 8),
        "cache_miss": round(miss / 1_000_000 * in_price, 8),
        "output": round(completion / 1_000_000 * out_price, 8),
    }
    total = round(amounts["cache_hit"] + amounts["cache_miss"] + amounts["output"], 8)
    used = prompt + completion
    window = max(0, int(context_window or 0))
    return {
        "kind": kind,
        "capability": capability or "",
        "model": model or "",
        "provider": provider_of(base_url),
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cache_hit_tokens": hit,
        "cache_miss_tokens": miss,
        "cache_reported": bool(cache_reported),
        "prices": {"cache_hit": hit_price, "cache_miss": in_price, "output": out_price},
        "amounts": amounts,
        "total": total,
        "context_window": window,
        "context_used": used,
        "context_used_pct": round(used * 100 / window, 2) if window > 0 else None,
        "estimated": bool(estimated),
    }


def record(conn, kind: str = KIND_CHAT, capability: str = "", model: str = "",
           provider: str = "", prompt_tokens: int = 0, completion_tokens: int = 0,
           chars: int = 0, ok: bool = True, note: str = "",
           cache_hit_tokens: int = 0, cache_miss_tokens: int = 0) -> None:
    """写一条流水（调用方持有连接时用）。"""
    hit, miss = parse_cache_tokens(prompt_tokens, cache_hit_tokens, cache_miss_tokens)
    cost = estimate(conn, kind, model, prompt_tokens, completion_tokens, chars,
                    cache_hit_tokens=hit, cache_miss_tokens=miss)
    conn.execute(
        "INSERT INTO ai_usage (kind, capability, model, provider, prompt_tokens, "
        "completion_tokens, cache_hit_tokens, cache_miss_tokens, chars, cost, ok, "
        "note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (kind, capability or "", model or "", provider or "",
         int(prompt_tokens or 0), int(completion_tokens or 0),
         hit, miss, int(chars or 0),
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
                cache_hit_tokens: int = 0, cache_miss_tokens: int = 0,
                ok: bool = True, note: str = "") -> None:
    """给调用点用的便捷入口：传 base_url 自动取提供商域名。"""
    record_safe(kind=kind, capability=capability, model=model,
                provider=provider_of(base_url), prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens, chars=chars,
                cache_hit_tokens=cache_hit_tokens,
                cache_miss_tokens=cache_miss_tokens,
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
        "cache_hit_tokens, cache_miss_tokens, chars, cost, ok, note, created_at "
        "FROM ai_usage ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def known_models(conn) -> list[str]:
    """出现过的模型 + 各能力当前配置的模型，用来列单价输入框。"""
    names = {r["model"] for r in conn.execute(
        "SELECT DISTINCT model FROM ai_usage WHERE model != ''").fetchall()}
    names.update({r["model"] for r in conn.execute(
        "SELECT DISTINCT model FROM ai_capability_configs WHERE model != ''").fetchall()})
    names.update(DEFAULT_PRICES)
    return sorted(names)


def prices(conn) -> list[dict]:
    rows = conn.execute("SELECT * FROM ai_prices ORDER BY model").fetchall()
    return [dict(r) for r in rows]


def price_map(conn) -> dict:
    """每个出现过的模型当前生效的单价：表里有就用表，没有就用内置参考价。

    custom=True 表示用户存过（以他填的为准）；False 表示用的是参考价或还没填。
    """
    out = {}
    stored = {row["model"] for row in conn.execute("SELECT model FROM ai_prices").fetchall()}
    for name in known_models(conn):
        row = _price_row(conn, name)
        if row is None:
            data = {"model": name, "input_per_1m": 0.0, "cache_hit_per_1m": 0.0,
                    "output_per_1m": 0.0, "per_1m_chars": 0.0}
        else:
            data = dict(row)
        data.setdefault("cache_hit_per_1m", 0.0)
        data["custom"] = name in stored
        out[name] = data
    return out


def save_price(conn, model: str, input_per_1m=0, output_per_1m=0, per_1m_chars=0,
               cache_hit_per_1m=0) -> None:
    def _num(value):
        try:
            return max(0.0, float(value or 0))
        except (TypeError, ValueError):
            return 0.0

    conn.execute(
        "INSERT INTO ai_prices (model, input_per_1m, cache_hit_per_1m, "
        "output_per_1m, per_1m_chars, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(model) DO UPDATE SET "
        "input_per_1m = excluded.input_per_1m, "
        "cache_hit_per_1m = excluded.cache_hit_per_1m, "
        "output_per_1m = excluded.output_per_1m, "
        "per_1m_chars = excluded.per_1m_chars, updated_at = excluded.updated_at",
        (model, _num(input_per_1m), _num(cache_hit_per_1m),
         _num(output_per_1m), _num(per_1m_chars), now()),
    )


def purge(conn, days: int) -> int:
    """删掉超过 N 天的流水；返回删除行数。"""
    from datetime import date, timedelta
    cutoff = (date.today() - timedelta(days=days)).strftime("%Y-%m-%d") + " 00:00:00"
    cur = conn.execute("DELETE FROM ai_usage WHERE created_at < ?", (cutoff,))
    return cur.rowcount or 0
