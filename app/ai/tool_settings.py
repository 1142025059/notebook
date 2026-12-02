"""智能体能力的可用工具名单（AI 配置页「可用工具」那一块）。

存在 ai_capability_settings.tools，JSON 数组：
- 空字符串 = 还没配过，用注册表里该能力的全部工具（兼容历史行为）；
- '[]'     = 显式全关，智能体退化成纯对话，不查资料；
- 其它     = 明确启用的工具名，顺序无所谓，运行期按注册表顺序过滤。
"""

import json

from ..db import now

MAX_TOOLS = 32


def get_enabled_tool_names(conn, capability: str) -> list[str] | None:
    """返回启用的工具名；None 表示未配置（调用方按「全部工具」处理）。"""
    row = conn.execute(
        "SELECT tools FROM ai_capability_settings WHERE capability = ?", (capability,)
    ).fetchone()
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


def save_enabled_tool_names(conn, capability: str, names) -> list[str]:
    """写入启用的工具名单（去重、去空、保序），返回实际存下的名单。"""
    cleaned: list[str] = []
    for name in names or []:
        name = str(name).strip()
        if name and name not in cleaned:
            cleaned.append(name)
    cleaned = cleaned[:MAX_TOOLS]
    payload = json.dumps(cleaned, ensure_ascii=False)
    ts = now()
    conn.execute(
        "INSERT INTO ai_capability_settings (capability, active_scheme, tools, updated_at) "
        "VALUES (?, 'default', ?, ?) "
        "ON CONFLICT(capability) DO UPDATE SET tools = excluded.tools, updated_at = excluded.updated_at",
        (capability, payload, ts),
    )
    return cleaned
