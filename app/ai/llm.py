"""通用 LLM 调用封装 + AI 能力配置读取。

每个 AI 能力在 capabilities.py 登记档案，在 ai_capability_configs 表里只保存
对全局配置暴露模型的引用（model_id）；接口地址 / API Key 在 ai_providers，
模型名 / 用途 / 上下文窗口在 ai_provider_models（全局配置的暴露模型白名单）。
能力之间互不继承，没有 .env 兜底：没有引用任何暴露模型的能力直接不可用，
调用时报错提示到「AI 配置」页补全。
"""

import hashlib
import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from ..db import db, now
from .capabilities import (get_capability, get_default_scheme, get_prompt_role,
                           get_prompt_roles, get_scheme, get_schemes, uses_embeddings)
from . import usage as usage_log
from .context import DEFAULT_CONTEXT_BUDGET

REQUIRED_FIELDS = ("base_url", "api_key", "model")
PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"


class AIError(Exception):
    """AI 调用失败的基类（配置缺失、请求失败、返回不符合约定）。"""


# 关闭思考要一起带三家的写法：
#   enable_thinking=false —— DashScope / qwen 兼容模式
#   thinking.type=disabled —— DeepSeek 官方、Anthropic 风格
#   reasoning_effort=none —— OpenAI 风格
# 这三家对不认识的字段都是静默忽略（实测返回 200），所以一次带全，不用按渠道猜；
# DeepSeek 官方就不认 enable_thinking：只带它等于没关，模型照样思考、照样计费。
_THINKING_OFF: dict = {
    "enable_thinking": False,
    "thinking": {"type": "disabled"},
    "reasoning_effort": "none",
}

# 非流式请求的扩展参数候选：先关掉深度思考，服务端不认就逐个摘掉字段重试。
# qwen3 系模型默认开思考，一次拆题能烧掉上万 reasoning token，时间几乎
# 全花在思考上；关掉后同样的输出只要几秒。
# 后面几条只为「严格校验字段名、真会 400」的网关准备：被点名的字段摘掉后，
# 还剩哪个就带哪个，别因为一个字段把「关思考」整个丢掉。
_NONSTREAM_EXTRAS: list[dict] = [
    dict(_THINKING_OFF),
    {"thinking": {"type": "disabled"}},
    {"enable_thinking": False},
    {"reasoning_effort": "none"},
    {},
]

# 流式请求的扩展参数候选：关思考 + 要 token 用量，再逐项退。
# DashScope 兼容渠道对 qwen3 系模型流式默认开思考（思考段走 reasoning_content），
# 拖慢首字延迟且白耗 token；stream_options.include_usage 让最后一个 chunk 带上用量。
_STREAM_EXTRAS: list[dict] = [
    {**_THINKING_OFF, "stream_options": {"include_usage": True}},
    dict(_THINKING_OFF),
    {"thinking": {"type": "disabled"}, "stream_options": {"include_usage": True}},
    {"enable_thinking": False, "stream_options": {"include_usage": True}},
    {"reasoning_effort": "none", "stream_options": {"include_usage": True}},
    {"stream_options": {"include_usage": True}},
    {},
]

# 开了思考模式的能力（知识问答 / 知识问答 Agent）走这套候选：显式打开思考。
# 服务端不认 enable_thinking 就退回不带该参数（思考与否由模型自身默认决定），
# 而不是像上面那样反过来把它关掉。
_STREAM_THINKING_EXTRAS: list[dict] = [
    {"enable_thinking": True, "stream_options": {"include_usage": True}},
    {"enable_thinking": True},
    {"stream_options": {"include_usage": True}},
    {},
]


class ReasoningDelta(str):
    """思考过程的增量文本。

    做成 str 子类是为了不破坏现有调用方：把流当纯文本拼接的代码（拆题、评审、
    出题）拿到它也只是多了一段字符串——这些能力都没开思考，实际不会出现。
    需要把思考单独展示的调用方（知识问答 / Agent）用 isinstance 判断后分流。
    """


# ---------- 结构化输出（JSON Schema）----------
#
# 支持 response_format 的服务端会做约束解码：字段名、类型、是否必填都由 schema
# 保证，不用再赌模型有没有认真读提示词里的字段说明。但不是所有 OpenAI 兼容网关
# 都实现它——有的直接 400，有的收下当没看见。所以按「接口 + 模型」记住被明确
# 拒绝过的组合，之后不再带这个参数，避免每次调用都先吃一次 400。
_STRUCTURED_UNSUPPORTED: set[tuple[str, str]] = set()
_STRUCTURED_LOCK = threading.Lock()


def _structured_supported(base: str, model: str) -> bool:
    """该接口 + 模型是否还没拒绝过 response_format（没试过时假定支持）。"""
    with _STRUCTURED_LOCK:
        return (base, model) not in _STRUCTURED_UNSUPPORTED


def _mark_structured_unsupported(base: str, model: str) -> None:
    with _STRUCTURED_LOCK:
        _STRUCTURED_UNSUPPORTED.add((base, model))


def response_format(schema: dict) -> dict:
    """把 JSON Schema 包成 OpenAI 兼容的 response_format（strict 约束解码）。

    strict 要求所有属性都在 required 里、且 additionalProperties 为 false，
    所以 schema 定义要按这个约束写（见 resume_quiz.TURN_SCHEMA）。
    """
    return {
        "type": "json_schema",
        "json_schema": {
            "name": str(schema.get("title") or "result")[:64],
            "strict": True,
            "schema": schema,
        },
    }


def _reasoning_of(delta: dict) -> str:
    """从流式 delta 里取思考段：DashScope / vLLM 用 reasoning_content，
    部分网关（OpenRouter、SiliconFlow）用 reasoning。"""
    for key in ("reasoning_content", "reasoning"):
        text = delta.get(key)
        if isinstance(text, str) and text:
            return text
    return ""


def _with_schema(extras: list[dict], schema: dict | None) -> list[dict]:
    """在候选扩展参数上叠加 response_format：先带、全被拒后再依次退回不带。

    顺序决定代价——服务端认哪个组合就停在哪个，通常只多付一次 400 的往返。
    """
    if not schema:
        return extras
    rf = response_format(schema)
    return [{**extra, "response_format": rf} for extra in extras] + extras


def get_providers() -> list[dict]:
    """所有全局配置（提供商），按创建顺序。"""
    with db() as conn:
        rows = conn.execute(
            "SELECT id, name, base_url, api_key, created_at, updated_at "
            "FROM ai_providers ORDER BY id"
        ).fetchall()
    return [dict(r) for r in rows]


def get_provider(provider_id: int) -> dict | None:
    """单个全局配置（提供商）。"""
    with db() as conn:
        row = conn.execute(
            "SELECT id, name, base_url, api_key FROM ai_providers WHERE id = ?",
            (provider_id,),
        ).fetchone()
    return dict(row) if row is not None else None


MODEL_KIND_CHAT = "chat"
MODEL_KIND_EMBEDDING = "embedding"
MODEL_KIND_LABELS = {MODEL_KIND_CHAT: "对话模型", MODEL_KIND_EMBEDDING: "向量模型"}


def capability_model_kind(capability: str) -> str:
    """该能力需要哪类模型：向量能力用 embedding，其余都是对话模型。"""
    return MODEL_KIND_EMBEDDING if uses_embeddings(capability) else MODEL_KIND_CHAT


def get_exposed_models(provider_id: int | None = None, kind: str = "") -> list[dict]:
    """全局配置暴露的模型白名单（含所属全局配置的地址 / Key），按提供商、id 排序。

    能力配置只能引用这里的条目；provider_id / kind 传入时按条件筛选。
    """
    sql = (
        "SELECT m.id, m.provider_id, m.model, m.kind, m.context_window, m.note, "
        "       m.created_at, m.updated_at, "
        "       p.name AS provider_name, p.base_url, p.api_key "
        "FROM ai_provider_models m JOIN ai_providers p ON p.id = m.provider_id "
    )
    where = []
    params: list = []
    if provider_id is not None:
        where.append("m.provider_id = ?")
        params.append(provider_id)
    if kind:
        where.append("m.kind = ?")
        params.append(kind)
    if where:
        sql += "WHERE " + " AND ".join(where) + " "
    sql += "ORDER BY m.provider_id, m.id"
    with db() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def get_exposed_model(model_id: int) -> dict | None:
    """单条暴露模型（含所属全局配置的地址 / Key）。"""
    with db() as conn:
        row = conn.execute(
            "SELECT m.id, m.provider_id, m.model, m.kind, m.context_window, m.note, "
            "       m.created_at, m.updated_at, "
            "       p.name AS provider_name, p.base_url, p.api_key "
            "FROM ai_provider_models m JOIN ai_providers p ON p.id = m.provider_id "
            "WHERE m.id = ?",
            (model_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def get_active_scheme(capability: str) -> str:
    """该能力当前使用的方案；没有设置或设置无效时回落到默认方案。"""
    with db() as conn:
        row = conn.execute(
            "SELECT active_scheme FROM ai_capability_settings WHERE capability = ?",
            (capability,),
        ).fetchone()
    scheme = (row["active_scheme"] if row is not None else "") or ""
    if scheme and get_scheme(capability, scheme) is not None:
        return scheme
    return get_default_scheme(capability)


def set_active_scheme(capability: str, scheme: str) -> None:
    """切换能力当前方案；调用方负责先校验 scheme 属于该能力。"""
    with db() as conn:
        conn.execute(
            "INSERT INTO ai_capability_settings (capability, active_scheme, updated_at) "
            "VALUES (?, ?, ?) ON CONFLICT(capability) DO UPDATE SET "
            "active_scheme = excluded.active_scheme, updated_at = excluded.updated_at",
            (capability, scheme, now()),
        )


def _resolve_scheme(capability: str, scheme: str | None) -> str:
    return scheme if scheme else get_active_scheme(capability)


def _scheme_label(capability: str, scheme: str) -> str:
    if len(get_schemes(capability)) <= 1:
        return ""
    info = get_scheme(capability, scheme)
    return f"（{info['name']}）" if info else f"（{scheme}）"


def get_capability_configs(capability: str, scheme: str | None = None) -> list[dict]:
    """某能力某方案的模型引用，按优先顺序（sort_order, id）返回。

    能力配置只存 model_id，模型名 / 上下文窗口 / 提供商都从全局暴露模型读取，
    所以全局改一条暴露模型，这里返回的内容立即跟着变。
    """
    scheme = _resolve_scheme(capability, scheme)
    with db() as conn:
        rows = conn.execute(
            "SELECT c.id, c.capability, c.scheme, c.model_id, c.sort_order, "
            "       m.provider_id, m.model, m.context_window, m.kind AS model_kind, "
            "       p.name AS provider_name, p.base_url, p.api_key "
            "FROM ai_capability_configs c "
            "JOIN ai_provider_models m ON m.id = c.model_id "
            "JOIN ai_providers p ON p.id = m.provider_id "
            "WHERE c.capability = ? AND c.scheme = ? ORDER BY c.sort_order, c.id",
            (capability, scheme),
        ).fetchall()
    return [dict(r) for r in rows]


def _complete(config: dict) -> bool:
    return all((config.get(field) or "").strip() for field in REQUIRED_FIELDS)


def is_configured(capability: str, scheme: str | None = None) -> bool:
    """该能力某方案至少有一条完整配置（接口地址 / API Key / 模型都非空）。"""
    return any(_complete(c) for c in get_capability_configs(capability, scheme))


def resolve_configs(capability: str, scheme: str | None = None) -> list[tuple[str, str, str]]:
    """某能力某方案的全部完整配置，按优先顺序返回 [(base_url, api_key, model), ...]。

    调用方按顺序逐条尝试；建连失败等错误自动切下一条。
    """
    scheme = _resolve_scheme(capability, scheme)
    cap = get_capability(capability)
    name = cap["name"] if cap else capability
    configs = [c for c in get_capability_configs(capability, scheme) if _complete(c)]
    if not configs:
        raise AIError(
            f"AI 能力「{name}」{_scheme_label(capability, scheme)}尚未配置完整"
            "（至少需要一条全局配置暴露模型的引用），请到「AI 配置」页配置"
        )
    return [(c["base_url"].rstrip("/"), c["api_key"], c["model"]) for c in configs]


def resolve_config(capability: str, scheme: str | None = None) -> tuple[str, str, str]:
    """兼容包装：取某方案优先级最高的一条配置。"""
    return resolve_configs(capability, scheme)[0]


def get_context_window(capability: str, scheme: str | None = None) -> int:
    """该能力某方案实际使用的上下文预算：第一条（主）配置的值，未设置按默认 200k。"""
    for config in get_capability_configs(capability, scheme):
        if _complete(config):
            try:
                value = max(0, int(config.get("context_window") or 0))
            except (TypeError, ValueError):
                value = 0
            return value or DEFAULT_CONTEXT_BUDGET
    return DEFAULT_CONTEXT_BUDGET


def _prompt_file(capability: str, scheme: str, role: str) -> Path:
    """方案角色 → 兜底提示词文件（每个能力一份，文件名即 capability）。"""
    return PROMPTS_DIR / f"{capability}.md"


def load_active_prompt(capability: str, role: str = "default",
                       scheme: str | None = None) -> str:
    """某能力某方案某角色当前激活的提示词：优先数据库，文件仅作种子/兜底。"""
    scheme = _resolve_scheme(capability, scheme)
    with db() as conn:
        row = conn.execute(
            "SELECT content FROM ai_prompts "
            "WHERE capability = ? AND scheme = ? AND role = ? AND is_active = 1",
            (capability, scheme, role),
        ).fetchone()
    if row is not None and (row["content"] or "").strip():
        return row["content"]
    path = _prompt_file(capability, scheme, role)
    if path.is_file():
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text:
            return text
    cap = get_capability(capability)
    name = cap["name"] if cap else capability
    scheme_info = get_scheme(capability, scheme)
    scheme_name = scheme_info["name"] if scheme_info else scheme
    role_info = get_prompt_role(capability, role, scheme)
    role_name = role_info["name"] if role_info else role
    roles = get_prompt_roles(capability, scheme)
    parts = []
    if len(get_schemes(capability)) > 1:
        parts.append(f"「{scheme_name}」")
    if len(roles) > 1:
        parts.append(f"「{role_name}」")
    prefix = "".join(parts)
    raise AIError(
        f"AI 能力「{name}」{prefix}还没有可用的提示词，请到「AI 配置」页新建或激活一份"
    )


def fingerprint(base_url: str, api_key: str) -> str:
    """配置指纹：Base URL 或 Key 变了，浏览器缓存的模型列表就该失效。"""
    return hashlib.sha1((base_url + "|" + api_key).encode("utf-8")).hexdigest()[:16]


def _brief(exc: BaseException, limit: int = 160) -> str:
    return str(exc).strip()[:limit] or type(exc).__name__


def _is_transient_connect_error(exc: BaseException) -> bool:
    """建连阶段的瞬时错误：TLS 被对端断开（如 UNEXPECTED_EOF_WHILE_READING）、连接重置。

    这类错误发生在收到任何响应数据之前，重试不会产生重复输出，通常一次重试就能恢复。
    超时不在此列（重试一个 120s 的超时会让用户等太久），HTTP 错误也不重试（有明确响应体）。
    """
    if isinstance(exc, urllib.error.HTTPError):
        return False
    reason = getattr(exc, "reason", exc)
    return isinstance(reason, (ssl.SSLError, ConnectionResetError, ConnectionAbortedError))


def _open_with_retry(opener, req, timeout: int, attempts: int = 3):
    """打开连接；瞬时 TLS/连接错误自动重试（仅建连阶段，重试安全）。"""
    for attempt in range(1, attempts + 1):
        try:
            return opener.open(req, timeout=timeout)
        except Exception as exc:
            if not _is_transient_connect_error(exc) or attempt == attempts:
                raise
            time.sleep(0.5 * attempt)


def _request(base: str, key: str, path: str, payload: bytes | None, timeout: int) -> dict:
    """OpenAI 兼容请求：一律直连，不走系统代理。"""
    data = None
    headers = {"Authorization": "Bearer " + key}
    if payload is not None:
        data = payload
        headers["Content-Type"] = "application/json"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(base + path, data=data, headers=headers)
    try:
        with _open_with_retry(opener, req, timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # 把响应体带进错误信息：模型不存在 / Key 无效等服务端原因都在这里
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        raise AIError(f"{exc} {body}".strip())
    except Exception as exc:
        if _is_transient_connect_error(exc):
            raise AIError(f"连接中断（网络波动或网关异常），请稍后重试：{_brief(exc)}")
        raise AIError(f"接口调用失败：{_brief(exc)}")


def _param_rejected(msg: str, name: str) -> bool:
    """服务端是否明确拒绝了某个扩展参数（HTTP 400 且错误信息里点了它的名）。"""
    return "400" in msg and name in msg


def _rejected_params(msg: str) -> set[str]:
    """错误信息里点名的扩展参数。

    enable_thinking 这个串里也含 thinking，先按更长的名字判一次：被拒的是
    enable_thinking 就只记它，别顺手把 thinking 字段也当成不认——否则一条
    配置上会因为一个字段把另一家的关思考写法一起丢掉。
    """
    hit: set[str] = set()
    if _param_rejected(msg, "enable_thinking"):
        hit.add("enable_thinking")
    elif _param_rejected(msg, "thinking"):
        hit.add("thinking")
    if _param_rejected(msg, "stream_options") or _param_rejected(msg, "include_usage"):
        hit.add("stream_options")
    if _param_rejected(msg, "reasoning_effort"):
        hit.add("reasoning_effort")
    if _param_rejected(msg, "response_format") or _param_rejected(msg, "json_schema"):
        hit.add("response_format")
    return hit


def _request_with_extras(base: str, key: str, path: str, body: dict,
                         extras: list[dict], timeout: int,
                         rejected: set[str] | None = None) -> dict:
    """带扩展参数的请求：服务端不认某个参数时去掉它重试。

    extras 是按优先级排的扩展参数组合，逐个尝试；只有错误信息明确点名某个
    参数（400）时，才把它从后续组合里去掉，其余错误原样抛出，由调用方决定
    是否换下一条 API 配置。
    rejected 由调用方传入并在多条 API 配置之间共享：某条配置上被明确拒绝的
    扩展参数，后面几条配置直接省掉，不再重复试错。
    """
    rejected = rejected if rejected is not None else set()
    last_err: AIError | None = None
    for extra in extras:
        if rejected.intersection(extra):
            continue
        payload = json.dumps({**body, **extra}).encode("utf-8")
        try:
            return _request(base, key, path, payload, timeout)
        except AIError as exc:
            msg = str(exc)
            hit = _rejected_params(msg)
            if not hit:
                raise
            rejected.update(hit)
            if "response_format" in hit:
                # 这条配置明确不认结构化输出，记下来，后续请求不再带
                _mark_structured_unsupported(base, str(body.get("model") or ""))
            last_err = exc
    raise last_err or AIError("接口调用失败")


def _log_usage(capability: str, base: str, model: str, usage,
               ok: bool = True, note: str = "") -> None:
    """把一次调用的用量记进流水；失败只 warning，不影响调用结果。

    输入 token 会拆成缓存命中 / 未命中两档（DeepSeek 直接返回两档，OpenAI 兼容
    网关多给 prompt_tokens_details.cached_tokens），没给明细时全部算未命中。
    """
    norm = usage_log.normalize_usage(usage)
    usage_log.record_call(
        kind=usage_log.KIND_CHAT, capability=capability, model=model, base_url=base,
        prompt_tokens=norm["prompt_tokens"],
        completion_tokens=norm["completion_tokens"],
        cache_hit_tokens=norm["cache_hit_tokens"],
        cache_miss_tokens=norm["cache_miss_tokens"],
        ok=ok, note=note,
    )


def _all_failed(count: int, last_err: AIError | None) -> AIError:
    """所有候选配置都失败时的统一错误。"""
    detail = str(last_err) if last_err else "未知错误"
    if count > 1:
        return AIError(f"{count} 条 API 配置都调用失败，最后一条：{detail}")
    return AIError(detail)


def chat_messages(messages: list[dict], cfgs: list[tuple[str, str, str]] | None,
                  timeout: int = 90, temperature: float = 0.2,
                  used_out: dict | None = None,
                  schema: dict | None = None,
                  capability: str = "") -> str:
    """多消息对话：按配置顺序尝试，返回第一条成功配置的回复文本。

    cfgs 为某 AI 能力经 resolve_configs 解析出的有序配置列表；某条调用失败
    （建连 / HTTP / 空回复）自动换下一条，全部失败抛最后一条错误。
    used_out 传入 dict 时写入实际成功的那条配置（base_url / model）。
    schema 传入 JSON Schema 时要求服务端做结构化输出；不支持该参数的服务端
    会自动摘掉它重试，行为退回纯提示词约束。
    """
    if not cfgs:
        raise AIError("未提供 AI 调用配置，请先在「AI 配置」页完成该能力的配置")
    last_err: AIError | None = None
    rejected: set[str] = set()
    for base, key, model in cfgs:
        req_body = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
        }
        extras = _with_schema(
            _NONSTREAM_EXTRAS,
            schema if schema and _structured_supported(base, model) else None,
        )
        try:
            body = _request_with_extras(base, key, "/chat/completions", req_body,
                                        extras, timeout, rejected)
        except AIError as exc:
            last_err = exc
            continue
        content = body.get("choices", [{}])[0].get("message", {}).get("content")
        if not isinstance(content, str) or not content.strip():
            last_err = AIError("模型返回了空内容")
            continue
        if used_out is not None:
            used_out.clear()
            used_out.update({"base_url": base, "model": model})
        _log_usage(capability, base, model, body.get("usage"), ok=True)
        return content
    raise _all_failed(len(cfgs), last_err)


def chat(system: str, user: str, cfgs: list[tuple[str, str, str]] | None,
         timeout: int = 90, used_out: dict | None = None,
         schema: dict | None = None, capability: str = "") -> str:
    """单轮对话：system + user，按配置顺序尝试并返回第一条成功回复。

    schema 同 chat_messages：要求服务端做结构化输出，不支持时自动退回纯提示词。
    """
    return chat_messages(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        cfgs,
        timeout=timeout,
        used_out=used_out,
        schema=schema,
        capability=capability,
    )


def embed_texts(texts: list[str], cfgs: list[tuple[str, str, str]],
                timeout: int = 120) -> list[list[float]]:
    """调 /embeddings 生成向量，按配置顺序降级，返回与 texts 等长的向量列表。

    与对话接口的差别：没有 messages，body 是 {"model", "input": [...]}；返回体
    的 data 按 index 排（部分网关不给 index，就按返回顺序）。这里不发任何扩展
    参数——embeddings 端点不认 enable_thinking，带上只会吃 400。
    """
    if not texts:
        return []
    if not cfgs:
        raise AIError("未提供向量模型配置，请先在「AI 配置」页完成该能力的配置")
    last_err: AIError | None = None
    for base, key, model in cfgs:
        body = {"model": model, "input": list(texts)}
        try:
            reply = _request_with_extras(base, key, "/embeddings", body, [{}], timeout)
        except AIError as exc:
            last_err = exc
            continue
        data = reply.get("data")
        if not isinstance(data, list) or len(data) != len(texts):
            last_err = AIError(
                f"向量接口返回了 {len(data) if isinstance(data, list) else 0} 条结果，"
                f"期望 {len(texts)} 条（该模型可能不是 embedding 模型）"
            )
            continue
        ordered = sorted(
            enumerate(data),
            key=lambda pair: pair[1].get("index", pair[0]) if isinstance(pair[1], dict) else pair[0],
        )
        vectors: list[list[float]] = []
        for _, item in ordered:
            vec = item.get("embedding") if isinstance(item, dict) else None
            if not isinstance(vec, list) or not vec:
                vectors = []
                break
            vectors.append([float(x) for x in vec])
        if len(vectors) != len(texts) or len({len(v) for v in vectors}) != 1:
            last_err = AIError("向量接口返回的数据格式不符合预期")
            continue
        return vectors
    raise _all_failed(len(cfgs), last_err)


def chat_vision(system: str, user: str, image_urls: list[str],
                cfgs: list[tuple[str, str, str]] | None, timeout: int = 180,
                capability: str = "") -> str:
    """单轮视觉对话：按配置顺序尝试，user 消息为「文本 + 图片」的多模态数组。

    image_urls 是 data URL（data:image/png;base64,...），走 OpenAI 兼容的
    image_url 字段；调用的模型必须支持视觉输入，否则由服务端报错并换下一条。
    """
    if not cfgs:
        raise AIError("未提供 AI 调用配置，请先在「AI 配置」页完成该能力的配置")
    content = [{"type": "text", "text": user}]
    content.extend({"type": "image_url", "image_url": {"url": url}} for url in image_urls)
    last_err: AIError | None = None
    rejected: set[str] = set()
    for base, key, model in cfgs:
        req_body = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": content},
            ],
            "temperature": 0.2,
        }
        try:
            body = _request_with_extras(base, key, "/chat/completions", req_body,
                                        _NONSTREAM_EXTRAS, timeout, rejected)
        except AIError as exc:
            last_err = exc
            continue
        reply = body.get("choices", [{}])[0].get("message", {}).get("content")
        if not isinstance(reply, str) or not reply.strip():
            last_err = AIError("模型返回了空内容")
            continue
        _log_usage(capability, base, model, body.get("usage"), ok=True)
        return reply
    raise _all_failed(len(cfgs), last_err)


def _connect_stream(base: str, key: str, headers: dict, payload: bytes, timeout: int):
    """建立流式连接：一律直连，不走系统代理。

    HTTPError 时把响应体带进错误信息，调用方可据此识别服务端拒绝的参数。
    """
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(base + "/chat/completions", data=payload,
                                     headers=headers)
        return _open_with_retry(opener, req, timeout)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        raise AIError(f"{exc} {body}".strip())
    except Exception as exc:
        if _is_transient_connect_error(exc):
            raise AIError(f"连接中断（已自动重试 2 次），请稍后重试：{_brief(exc)}")
        raise AIError(f"接口调用失败：{_brief(exc)}")


def chat_messages_stream(messages: list[dict], cfgs: list[tuple[str, str, str]] | None,
                         timeout: int = 120, temperature: float = 0.2,
                         usage_out: dict | None = None, used_out: dict | None = None,
                         schema: dict | None = None, max_tokens: int = 0,
                         thinking: bool = False, capability: str = ""):
    """多轮对话流式版（OpenAI 兼容 SSE，stream=true）：逐段 yield 增量文本。

    thinking=True 时请求带 enable_thinking，模型的思考段（reasoning_content）
    以 ReasoningDelta 的形式插在正文增量之间 yield，调用方可以单独展示。

    按 cfgs 顺序尝试：建连失败、或连上后还没吐出任何增量就断开时自动换下一条；
    一旦已经 yield 过增量就不再切换（否则界面会出现重复 / 半截内容）。调用方
    自行累积增量得到完整文本。

    usage_out 传入 dict 时写入服务端最终 chunk 的 usage；used_out 传入 dict 时
    写入实际连上的配置（base_url / model），供调用方记录。
    schema 传入 JSON Schema 时要求服务端做结构化输出；不支持该参数的服务端会
    自动摘掉它重试，行为退回纯提示词约束。
    max_tokens 是输出的 token 预算（0 = 不下发，用服务端默认）。长输出场景
    （如一次拆上百道题）必须显式给足，否则会被默认上限截断；部分模型上限比
    预算小会回 400，此时自动去掉该参数重连，不让整个请求失败。
    """
    if not cfgs:
        raise AIError("未提供 AI 调用配置，请先在「AI 配置」页完成该能力的配置")

    # 严格按 OpenAI 协议的服务端不认识这些扩展参数会回 400，此时逐项去掉重试
    #（只在错误信息确实提到对应参数时才降级，其他错误视为该配置不可用）。
    last_err: AIError | None = None
    for base, key, model in cfgs:
        if usage_out is not None:
            usage_out.clear()
        got_usage: dict = {}
        headers = {
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }

        # max_tokens 被服务端拒绝（超过模型上限）时置 0，改由服务端默认值兜底
        out_limit = {"value": max_tokens}

        def payload_data(extra: dict) -> bytes:
            data = {
                "model": model,
                "messages": messages,
                "temperature": temperature,
                "stream": True,
            }
            if out_limit["value"]:
                data["max_tokens"] = out_limit["value"]
            data.update(extra)
            return json.dumps(data).encode("utf-8")

        resp = None
        candidates = _with_schema(
            _STREAM_THINKING_EXTRAS if thinking else _STREAM_EXTRAS,
            schema if schema and _structured_supported(base, model) else None,
        )
        bad_params: set[str] = set()   # 该配置下服务端已明确拒绝的扩展参数
        for extra in candidates:
            if bad_params.intersection(extra):
                continue
            next_candidate = False     # 参数被拒：换下一个候选组合，而不是换配置
            while True:
                try:
                    resp = _connect_stream(base, key, headers, payload_data(extra), timeout)
                    break
                except AIError as exc:
                    msg = str(exc)
                    # 输出预算超过该模型上限：去掉重连，别让整次调用失败
                    if out_limit["value"] and _param_rejected(msg, "max_tokens"):
                        out_limit["value"] = 0
                        last_err = exc
                        continue
                    hit = _rejected_params(msg)
                    if "response_format" in hit:
                        _mark_structured_unsupported(base, model)
                    if hit:
                        bad_params.update(hit)
                        next_candidate = True
                    last_err = exc
                    break
            if resp is not None or not next_candidate:
                break
        if resp is None:
            continue

        if used_out is not None:
            used_out.clear()
            used_out.update({"base_url": base, "model": model})
        yielded = False
        try:
            with resp:
                for raw in resp:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[len("data:"):].strip()
                    if not data:
                        continue
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    usage = chunk.get("usage")
                    if isinstance(usage, dict) and usage:
                        got_usage = usage
                        if usage_out is not None:
                            usage_out.clear()
                            usage_out.update(usage)
                    delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
                    reasoning = _reasoning_of(delta)
                    if reasoning:
                        # 思考段也算「已经开始输出」：不再换下一条配置，避免
                        # 界面上出现两段互不相干的思考
                        yielded = True
                        yield ReasoningDelta(reasoning)
                    text = delta.get("content")
                    if isinstance(text, str) and text:
                        yielded = True
                        yield text
        except AIError as exc:
            if yielded:
                raise
            last_err = exc
            continue
        except Exception as exc:
            err = AIError(f"流式读取中断：{_brief(exc)}")
            if yielded:
                raise err
            last_err = err
            continue
        _log_usage(capability, base, model, got_usage, ok=True)
        return   # 该配置正常结束
    raise _all_failed(len(cfgs), last_err)


def chat_tools_stream(messages: list[dict], cfgs: list[tuple[str, str, str]] | None,
                      tools: list[dict], timeout: int = 180, temperature: float = 0.2,
                      usage_out: dict | None = None, used_out: dict | None = None,
                      thinking: bool = False, capability: str = ""):
    """带工具定义的流式对话（OpenAI function calling）：yield 文本增量。

    `tools` 允许为空：Agent 在工具轮数用尽后会带空工具再要一次回答，这时请求
    里不带 tools / tool_choice，行为等同普通流式对话。

    thinking=True 时请求带 enable_thinking；思考段以 ReasoningDelta 的形式插在
    正文增量之间 yield，返回值里也带一份完整的 reasoning。

    生成器结束时 return 一个 dict：
    {"content", "tool_calls", "usage", "reasoning"}

    与 chat_messages_stream 的差别只有两处：请求体带 tools / tool_choice，
    以及要按 index 累加流式到达的 tool_calls 分片（arguments 是逐段拼出来的，
    早一段就解析会拿到半截 JSON）。多配置降级、关思考、usage 抓取保持一致。
    """
    if not cfgs:
        raise AIError("未提供 AI 调用配置，请先在「AI 配置」页完成该能力的配置")

    last_err: AIError | None = None
    for base, key, model in cfgs:
        if usage_out is not None:
            usage_out.clear()
        headers = {
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }

        def payload_data(extra: dict) -> bytes:
            body = {
                "model": model,
                "messages": messages,
                "temperature": temperature,
                "stream": True,
                **extra,
            }
            # tools 为空是合法请求：Agent 在轮数用尽（或本来就不需要检索）时
            # 会带空工具列表再要一次回答，此时不能把 tools / tool_choice 发出去
            # （有些服务端会直接 400）。
            if tools:
                body["tools"] = tools
                body["tool_choice"] = "auto"
            return json.dumps(body).encode("utf-8")

        resp = None
        bad_params: set[str] = set()
        for extra in (_STREAM_THINKING_EXTRAS if thinking else _STREAM_EXTRAS):
            if bad_params.intersection(extra):
                continue
            try:
                resp = _connect_stream(base, key, headers, payload_data(extra), timeout)
                break
            except AIError as exc:
                msg = str(exc)
                hit = _rejected_params(msg)
                if hit:
                    bad_params.update(hit)
                    last_err = exc
                    continue
                if "tool_choice" in msg or "tools" in msg or "function" in msg:
                    last_err = AIError(
                        f"模型 {model} 不支持工具调用（function calling），"
                        "请在该能力的 API 配置里换一个支持工具调用的模型"
                    )
                    break
                last_err = exc
                break
        if resp is None:
            continue

        if used_out is not None:
            used_out.clear()
            used_out.update({"base_url": base, "model": model})

        content: list[str] = []
        reasoning_parts: list[str] = []
        calls: dict[int, dict] = {}
        yielded = False
        usage: dict = {}
        try:
            with resp:
                for raw in resp:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[len("data:"):].strip()
                    if not data:
                        continue
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                        usage.update(chunk["usage"])
                    delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
                    reasoning = _reasoning_of(delta)
                    if reasoning:
                        yielded = True
                        reasoning_parts.append(reasoning)
                        yield ReasoningDelta(reasoning)
                    text = delta.get("content")
                    if isinstance(text, str) and text:
                        yielded = True
                        content.append(text)
                        yield text
                    for part in delta.get("tool_calls") or []:
                        slot = calls.setdefault(part.get("index", 0), {
                            "id": "", "name": "", "arguments": "",
                        })
                        if part.get("id"):
                            slot["id"] = part["id"]
                        fn = part.get("function") or {}
                        if fn.get("name"):
                            slot["name"] = fn["name"]
                        if fn.get("arguments"):
                            slot["arguments"] += fn["arguments"]
        except AIError as exc:
            if yielded or calls:
                raise
            last_err = exc
            continue
        except Exception as exc:
            err = AIError(f"流式读取中断：{_brief(exc)}")
            if yielded or calls:
                raise err
            last_err = err
            continue

        if usage_out is not None:
            usage_out.clear()
            usage_out.update(usage)
        ordered = [calls[i] for i in sorted(calls)]
        _log_usage(capability, base, model, usage, ok=True)
        return {"content": "".join(content), "tool_calls": ordered, "usage": usage,
                "reasoning": "".join(reasoning_parts)}
    raise _all_failed(len(cfgs), last_err)


def list_model_infos(base: str, key: str, timeout: int = 10) -> list[dict]:
    """从接口拉取模型列表与元数据（部分提供商在 /models 里声明 context_window）。"""
    body = _request(base, key, "/models", None, timeout)
    infos = []
    for item in body.get("data", []):
        model_id = str(item.get("id", ""))
        if not model_id:
            continue
        raw = item.get("context_window") or item.get("context_length") or 0
        try:
            context_window = max(0, int(raw))
        except (TypeError, ValueError):
            context_window = 0
        infos.append({"id": model_id, "context_window": context_window})
    return sorted(infos, key=lambda m: m["id"])


def list_models(base: str, key: str, timeout: int = 10) -> list[str]:
    """从接口拉取可用模型 id 列表（GET /models），供 AI 配置页下拉选择。"""
    return [m["id"] for m in list_model_infos(base, key, timeout)]


def check_provider(base_url: str, api_key: str, timeout: int = 10) -> tuple[bool, str]:
    """全局配置连通性测试：拉一次 /models，验证接口地址、Key 和网络是否可用。"""
    base = (base_url or "").strip().rstrip("/")
    key = (api_key or "").strip()
    if not base or not key:
        return False, "接口地址 / API Key 不完整"
    try:
        models = list_models(base, key, timeout)
    except AIError as exc:
        return False, _brief(exc, 200)
    return True, f"连接成功，返回 {len(models)} 个模型"


def test_chat_model(base_url: str, api_key: str, model: str,
                    timeout: int = 30) -> tuple[bool, str]:
    """单条 API 配置连通性测试：用这条配置发一次最小对话，验证模型是否可用。"""
    base = (base_url or "").strip().rstrip("/")
    key = (api_key or "").strip()
    model = (model or "").strip()
    if not base or not key or not model:
        return False, "全局配置 / 模型不完整"
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "只回复两个字：可用"}],
        "temperature": 0,
        "max_tokens": 64,
    }).encode("utf-8")
    try:
        body = _request(base, key, "/chat/completions", payload, timeout)
    except AIError as exc:
        return False, _brief(exc, 200)
    message = body.get("choices", [{}])[0].get("message", {}) or {}
    content = message.get("content")
    reasoning = message.get("reasoning_content")
    usage = body.get("usage") or {}
    tail = ""
    if usage.get("prompt_tokens"):
        tail = f"（prompt {usage.get('prompt_tokens')} / completion {usage.get('completion_tokens')} tokens）"
    if isinstance(content, str) and content.strip():
        reply = " ".join(content.strip().split())[:30]
        return True, f"模型可用，回复「{reply}」{tail}"
    # 推理模型可能把预算全花在 reasoning_content 上、content 为空，
    # 只要模型确实产出了内容（思考段或 completion tokens）就算连通可用
    if (isinstance(reasoning, str) and reasoning.strip()) or (usage.get("completion_tokens") or 0) > 0:
        return True, f"模型可用（本次只返回了思考内容，可能是推理模型）{tail}"
    return False, "模型返回了空内容（没有 content / reasoning / tokens）"


def test_embedding_model(base_url: str, api_key: str, model: str,
                         timeout: int = 30) -> tuple[bool, str]:
    """向量模型的连通性测试：发一次最小 /embeddings 请求，看能不能拿到向量。

    不能拿对话接口测：服务端是按模型名分发到向量后端的，对话请求体里没有
    input.contents，只会回「Field required: input.contents」——错在测错了端点，
    不是配置有问题。
    """
    base = (base_url or "").strip().rstrip("/")
    key = (api_key or "").strip()
    model = (model or "").strip()
    if not base or not key or not model:
        return False, "全局配置 / 模型不完整"
    payload = json.dumps({"model": model, "input": ["可用"]}).encode("utf-8")
    try:
        body = _request(base, key, "/embeddings", payload, timeout)
    except AIError as exc:
        return False, _brief(exc, 200)
    data = body.get("data")
    first = data[0] if isinstance(data, list) and data else None
    vec = first.get("embedding") if isinstance(first, dict) else None
    if not isinstance(vec, list) or not vec:
        return False, "向量接口没有返回向量（该模型可能不是向量模型）"
    usage = body.get("usage") or {}
    tail = f"（{usage.get('total_tokens')} tokens）" if usage.get("total_tokens") else ""
    return True, f"模型可用，返回 {len(vec)} 维向量{tail}"


_FENCE_WRAP_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```\s*$", re.S)

# 模型在 JSON 字符串里直接写 LaTeX / 百分号时（$O(\log N)$、80\%），会产生
# 非法反斜杠转义，json 直接报 Invalid \escape。这里只处理「不是合法转义」的
# 反斜杠，标准转义（\" \\ \/ \b \f \n \r \t \uXXXX）原样保留。
_INVALID_ESCAPE_RE = re.compile(r'\\(?!["\\/bfnrt]|u[0-9a-fA-F]{4})')

# \t \f \b \n \r 本身是合法转义，但 LaTeX 的 \times \frac \neq \theta 会被
# 当成 tab / 换页 / 退格 / 换行 / 回车 悄悄吃掉，内容就坏了。这些常见命令
# 按 LaTeX 处理；单独出现的 \n \t 仍按原义解释，不动普通换行。
_LATEX_ESCAPE_RE = re.compile(
    r"(?<!\\)\\(times|text|textbf|textit|textrm|texttt|frac|forall|neq|newline|"
    r"nonumber|notin|nabla|nu|right|rightarrow|rceil|rfloor|rbrace|rangle|rVert|"
    r"rho|tau|triangle|top|tilde|theta|tan|mathrm|mathtt|mathbf|boldsymbol|bar|"
    r"beta|big|binom|bmod|begin|because|therefore|to)\b"
)


def _loads_model_json(text: str):
    """解析模型给出的 JSON：先修模型常见的反斜杠问题，再按标准解析。

    两类高发的语法瑕疵：LaTeX 的 \\times / \\neq 被当成 \\t / \\n 吃掉（这是
    合法 JSON，会在解析成功后悄悄改坏内容），以及 \\log / \\% 这类非法转义
    （直接解析失败）。只改反斜杠，不动其他内容；strict=False 顺带容忍字符串
    里未转义的换行/制表符。
    """
    repaired = _LATEX_ESCAPE_RE.sub(r"\\\\\1", text)
    try:
        return json.loads(repaired)
    except ValueError:
        pass
    return json.loads(_INVALID_ESCAPE_RE.sub(r"\\\\", repaired), strict=False)


def _unwrap_fence(text: str) -> str:
    """整段恰好被一对 ``` 围栏包住时剥掉外壳，否则原样返回。

    只认「外壳围栏」（整段以 ``` 开头、``` 结尾，惰性捕获到最后一道为止）。
    不能用非贪婪 search 找「第一对围栏」：JSON 字符串值里常内嵌 ```sql
    代码围栏（回答含代码块的题目必然出现），第一对会把 JSON 剪碎。
    """
    match = _FENCE_WRAP_RE.match(text)
    return match.group(1).strip() if match else text


def extract_json_object(text: str) -> dict:
    """从模型回复中提取一个 JSON 对象，容忍 ```json 围栏和前后闲话。"""
    text = _unwrap_fence((text or "").strip())
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise AIError("模型没有返回预期的 JSON 对象")
    try:
        data = _loads_model_json(text[start:end + 1])
    except ValueError as exc:
        raise AIError(f"模型返回的 JSON 解析失败：{_brief(exc)}")
    if not isinstance(data, dict):
        raise AIError("模型返回的不是 JSON 对象")
    return data


def extract_json_array(text: str) -> list:
    """从模型回复中提取 JSON 数组，容忍 ```json 围栏和前后闲话。"""
    text = _unwrap_fence((text or "").strip())
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end == -1 or end < start:
        raise AIError("模型返回的不是数组")
    try:
        data = _loads_model_json(text[start:end + 1])
    except ValueError as exc:
        raise AIError(f"模型返回的 JSON 解析失败：{_brief(exc)}")
    if isinstance(data, dict):
        # 容忍 {"questions": [...]} 这类包了一层的返回
        for value in data.values():
            if isinstance(value, list):
                data = value
                break
    if not isinstance(data, list):
        raise AIError("模型返回的不是数组")
    return data
