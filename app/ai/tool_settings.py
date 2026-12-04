"""能力的可调项：可用工具名单 / 工具调用轮数 / 思考模式。

存在 ai_capability_settings：
- tools     JSON 数组。'' = 还没配过（用注册表里该能力的全部工具）；
            '[]' = 显式全关，智能体退化成纯对话，不查资料。
- max_steps 每次提问最多「要工具 → 拿结果」几轮。0 = 没配过（用代码默认值）；
            到上限后不再发工具，追加一条收尾要求，逼模型用已有证据作答。
- thinking  1 = 请求带 enable_thinking=true，并把 reasoning_content 记下来展示；
            0 = 关闭（默认）。只有 capabilities 里标了 thinking 的能力才有这一项。
"""

import json

from ..db import now

MAX_TOOLS = 32

# 轮数上下限：1 轮够应付「查一次就够」的问题；上限也不能开太大——
# 每轮都是一次完整 LLM 调用（含历史重放），20 轮已是几百次请求的量级，
# 再往上加，成本比「查全」带来的收益高得多。
MIN_STEPS = 1
MAX_STEPS_LIMIT = 20


def clamp_steps(value, default: int) -> int:
    """把轮数夹到 [MIN_STEPS, MAX_STEPS_LIMIT]；空值 / 非法值回默认。"""
    try:
        steps = int(value)
    except (TypeError, ValueError):
        return default
    if steps <= 0:
        return default
    return max(MIN_STEPS, min(steps, MAX_STEPS_LIMIT))


def _load_row(conn, capability: str):
    return conn.execute(
        "SELECT tools, max_steps, thinking FROM ai_capability_settings WHERE capability = ?",
        (capability,),
    ).fetchone()


def get_enabled_tool_names(conn, capability: str) -> list[str] | None:
    """返回启用的工具名；None 表示未配置（调用方按「全部工具」处理）。"""
    row = _load_row(conn, capability)
    if row is None:
        return None
    raw = (row["tools"] or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    return [str(x) for x in data][:MAX_TOOLS]


def get_max_steps(conn, capability: str) -> int | None:
    """返回配置的轮数上限；None 表示未配置（用代码默认值）。"""
    row = _load_row(conn, capability)
    if row is None:
        return None
    steps = int(row["max_steps"] or 0)
    return steps if steps > 0 else None


def save_agent_settings(conn, capability: str, tool_names, max_steps,
                        default_steps: int) -> dict:
    """保存工具名单与轮数上限（只写这两列，不动 active_scheme）。

    返回实际落库的值，供页面回显与提示文案使用。
    """
    cleaned: list[str] = []
    for name in tool_names or []:
        name = str(name).strip()
        if name and name not in cleaned:
            cleaned.append(name)
    cleaned = cleaned[:MAX_TOOLS]
    steps = clamp_steps(max_steps, default_steps)
    conn.execute(
        "INSERT INTO ai_capability_settings "
        "(capability, active_scheme, tools, max_steps, updated_at) "
        "VALUES (?, 'default', ?, ?, ?) "
        "ON CONFLICT(capability) DO UPDATE SET tools = excluded.tools, "
        "max_steps = excluded.max_steps, updated_at = excluded.updated_at",
        (capability, json.dumps(cleaned, ensure_ascii=False), steps, now()),
    )
    return {"tools": cleaned, "max_steps": steps}


def get_thinking(conn, capability: str) -> bool:
    """该能力是否开了思考模式；没配过 / 没这一列都按关闭处理。"""
    row = _load_row(conn, capability)
    return bool(row and int(row["thinking"] or 0))


def save_thinking(conn, capability: str, on: bool) -> bool:
    """保存思考模式开关（只写这一列，不动工具 / 轮数 / 方案）。"""
    value = 1 if on else 0
    conn.execute(
        "INSERT INTO ai_capability_settings "
        "(capability, active_scheme, thinking, updated_at) "
        "VALUES (?, 'default', ?, ?) "
        "ON CONFLICT(capability) DO UPDATE SET thinking = excluded.thinking, "
        "updated_at = excluded.updated_at",
        (capability, value, now()),
    )
    return bool(value)
