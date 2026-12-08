"""MCP 服务端总览：网页端只读地探测本机 MCP 服务、列出对外工具、汇总提交记录。

只读：不改 `mcp_server/` 的行为，也不写库。探测走 mcp SDK 的高层 `Client`：

- 先连真实端点（HTTP 握手），能验证 MCP 进程是否活着、协议是否对得上；
- 端点不可达时退回**进程内**连接同一个 `MCPServer` 实例，工具清单照常展示，
  页面只是把状态标成「离线」——服务没起来时不该连工具都看不见。

后续要做 MCP 客户端（连外部 MCP 服务）时，连接层从这里长出来即可。
"""
import asyncio
import json
import time

from mcp import Client

PROBE_TIMEOUT = 5.0
BATCH_LIMIT = 20
MAX_ERROR_CHARS = 300


# ---------- 端点 ----------

def endpoint_url() -> str:
    """本机 MCP 端点地址。监听 0.0.0.0 时探测要连回环地址。"""
    from mcp_server.config import settings

    host = settings.mcp_host.strip()
    if host in ("", "0.0.0.0", "::", "[::]"):
        host = "127.0.0.1"
    return f"http://{host}:{settings.mcp_port}{settings.mcp_path}"


# ---------- 工具清单 ----------

def _type_label(spec: dict, defs: dict) -> str:
    """把 JSON Schema 的一段压成一行人能看的类型说明。"""
    if not isinstance(spec, dict):
        return "any"
    ref = spec.get("$ref")
    if ref:
        name = str(ref).rsplit("/", 1)[-1]
        return str((defs.get(name) or {}).get("title") or name)
    kind = spec.get("type")
    if kind == "array":
        return f"array<{_type_label(spec.get('items') or {}, defs)}>"
    return str(kind or "any")


def tool_view(tool) -> dict:
    """把 SDK 的 Tool 压成模板要用的字段：参数表 + 读写标注 + 完整 schema。"""
    schema = tool.input_schema or {}
    defs = schema.get("$defs") or {}
    required = set(schema.get("required") or [])
    params = []
    for name, spec in (schema.get("properties") or {}).items():
        spec = spec if isinstance(spec, dict) else {}
        params.append({
            "name": name,
            "type": _type_label(spec, defs),
            "required": name in required,
            "desc": (spec.get("description") or "").strip(),
        })
    annotations = getattr(tool, "annotations", None)
    return {
        "name": tool.name,
        "description": (tool.description or "").strip(),
        # 没标 read_only_hint 的工具按「写」处理：授权风险按最保守的一档算。
        "read_only": bool(getattr(annotations, "read_only_hint", False)),
        "params": params,
        "schema": json.dumps(schema, ensure_ascii=False, indent=2),
    }


def _brief_error(exc: BaseException) -> str:
    """一行错误摘要；TaskGroup 抛出的异常组只取第一个子异常，避免整屏堆栈。"""
    if isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        return _brief_error(exc.exceptions[0])
    text = (str(exc).strip().splitlines() or [""])[0]
    name = exc.__class__.__name__
    return (f"{name}: {text}" if text else name)[:MAX_ERROR_CHARS]


async def _collect(client) -> dict:
    result = await client.list_tools()
    info = client.server_info
    return {
        "protocol_version": client.protocol_version or "",
        "server_name": getattr(info, "name", "") or "",
        "server_version": getattr(info, "version", "") or "",
        "instructions": (client.instructions or "").strip(),
        "tools": [tool_view(t) for t in result.tools],
    }


async def _probe_http(url: str, timeout: float) -> dict:
    async with Client(url, read_timeout_seconds=timeout) as client:
        return await _collect(client)


async def _probe_in_process(timeout: float) -> dict:
    from mcp_server.server import mcp as local_server

    async with Client(local_server, read_timeout_seconds=timeout) as client:
        return await _collect(client)


async def probe(timeout: float = PROBE_TIMEOUT) -> dict:
    """探测本机 MCP 服务端。返回的 dict 直接喂给模板。

    ok=False 表示端点不可达；此时 tools 仍可能有值（进程内读到的），页面据此
    区分「服务没起来」和「服务起来了但工具清单读不到」。
    """
    url = endpoint_url()
    result = {
        "url": url,
        "ok": False,
        "mode": "http",
        "latency_ms": None,
        "error": "",
        "protocol_version": "",
        "server_name": "",
        "server_version": "",
        "instructions": "",
        "tools": [],
    }

    started = time.perf_counter()
    try:
        data = await asyncio.wait_for(_probe_http(url, timeout), timeout)
    except (Exception, BaseExceptionGroup) as exc:
        result["error"] = _brief_error(exc)
        result["mode"] = "in-process"
        try:
            data = await asyncio.wait_for(_probe_in_process(timeout), timeout)
        except (Exception, BaseExceptionGroup) as inner:
            result["error"] = (f"{result['error']}；进程内读取工具清单也失败："
                               f"{_brief_error(inner)}")
            return result
    else:
        result["ok"] = True
        result["latency_ms"] = int((time.perf_counter() - started) * 1000)
    result.update(data)
    return result


# ---------- 客户端接入配置 ----------

def client_snippets(url: str) -> list[dict]:
    """常见客户端的接入写法，页面上给一键复制。"""
    http_server = {"type": "http", "url": url, "timeoutMs": 30000}
    return [
        {
            "name": "通用（mcpServers）",
            "hint": "多数 MCP 客户端的配置文件格式",
            "text": json.dumps({"mcpServers": {"notebook": http_server}},
                               ensure_ascii=False, indent=2),
        },
        {
            "name": "ZCode（.zcode/config.json）",
            "hint": "本项目已经在用的配置",
            "text": json.dumps({"mcp": {"servers": {"notebook": http_server}}},
                               ensure_ascii=False, indent=2),
        },
        {
            "name": "Claude Code（命令行）",
            "hint": "在项目目录里执行一次即可",
            "text": f"claude mcp add --transport http notebook {url}",
        },
    ]


# ---------- 提交记录 ----------

def recent_batches(conn, limit: int = BATCH_LIMIT) -> list[dict]:
    """外部（MCP）提交的审批批次，按提交时间倒序。"""
    rows = conn.execute(
        """
        SELECT b.id, b.kind, b.label, b.source, b.agent, b.model, b.status,
               b.created_at, b.updated_at,
               m.name AS category_name,
               COUNT(i.id) AS total,
               COALESCE(SUM(CASE WHEN i.status = 'pending' THEN 1 ELSE 0 END), 0) AS pending,
               COALESCE(SUM(CASE WHEN i.status = 'approved' THEN 1 ELSE 0 END), 0) AS approved,
               COALESCE(SUM(CASE WHEN i.status = 'skipped' THEN 1 ELSE 0 END), 0) AS skipped
        FROM import_batches b
        JOIN modules m ON m.id = b.default_category_id
        LEFT JOIN import_items i ON i.batch_id = b.id
        GROUP BY b.id
        ORDER BY b.created_at DESC, b.id DESC
        LIMIT ?
        """,
        (max(1, int(limit)),),
    ).fetchall()
    return [dict(row) for row in rows]


def batch_stats(conn) -> dict:
    """批次与条目的总量统计。"""
    row = conn.execute(
        """
        SELECT COUNT(*) AS batches,
               COALESCE(SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END), 0) AS pending,
               COALESCE(SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END), 0) AS completed,
               COALESCE(SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END), 0) AS rejected
        FROM import_batches
        """
    ).fetchone()
    stats = {key: row[key] for key in ("batches", "pending", "completed", "rejected")}
    items = conn.execute(
        """
        SELECT COUNT(*) AS total,
               COALESCE(SUM(CASE WHEN status = 'approved' THEN 1 ELSE 0 END), 0) AS approved,
               COALESCE(SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END), 0) AS pending
        FROM import_items
        """
    ).fetchone()
    stats.update({
        "items": items["total"],
        "items_approved": items["approved"],
        "items_pending": items["pending"],
    })
    return stats
