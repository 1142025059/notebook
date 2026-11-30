"""通用 LLM 调用封装 + AI 能力配置读取。

每个 AI 能力在 capabilities.py 登记档案，在 ai_configs 表里保存一份自己的
调用配置（接口地址 / API Key / 模型）。能力之间互不继承，没有全局默认，
也没有 .env 兜底：配置不完整的能力直接不可用，调用时报错提示到 AI 配置页补全。
"""

import hashlib
import json
import re
import ssl
import time
import urllib.error
import urllib.request

from ..db import db
from .capabilities import get_capability

REQUIRED_FIELDS = ("base_url", "api_key", "model")


class AIError(Exception):
    """AI 调用失败的基类（配置缺失、请求失败、返回不符合约定）。"""


def get_stored_config(capability: str) -> dict | None:
    """该能力在数据库里保存的独立配置行（可能不存在）。"""
    with db() as conn:
        row = conn.execute(
            "SELECT base_url, api_key, model, context_window FROM ai_configs WHERE capability = ?",
            (capability,),
        ).fetchone()
    if row is None:
        return None
    return {"base_url": row["base_url"], "api_key": row["api_key"], "model": row["model"],
            "context_window": row["context_window"]}


def is_configured(config: dict | None) -> bool:
    """三项字段都非空才算配置完整。"""
    return bool(config) and all((config[field] or "").strip() for field in REQUIRED_FIELDS)


def resolve_config(capability: str) -> tuple[str, str, str]:
    """读取某能力自己的配置 (base_url, api_key, model)，配置不完整抛 AIError。"""
    cap = get_capability(capability)
    name = cap["name"] if cap else capability
    config = get_stored_config(capability)
    if not is_configured(config):
        raise AIError(
            f"AI 能力「{name}」尚未配置完整（接口地址 / API Key / 模型都要填写），"
            "请到「AI 配置」页点进该能力完成配置"
        )
    return config["base_url"].rstrip("/"), config["api_key"], config["model"]


def get_context_window(capability: str) -> int:
    """该能力配置的上下文窗口大小（tokens）；没配置或填 0 返回 0（表示未设置）。"""
    config = get_stored_config(capability)
    try:
        return max(0, int((config or {}).get("context_window") or 0))
    except (TypeError, ValueError):
        return 0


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
    except Exception as exc:
        if _is_transient_connect_error(exc):
            raise AIError(f"连接中断（网络波动或网关异常），请稍后重试：{_brief(exc)}")
        raise AIError(f"接口调用失败：{_brief(exc)}")


def chat(system: str, user: str, cfg: tuple[str, str, str] | None, timeout: int = 90) -> str:
    """单轮对话：以 system + 一条 user 消息发起，返回 assistant 回复文本。

    cfg=(base_url, api_key, model) 为某 AI 能力经 resolve_config 解析出的
    配置，由调用方传入；没有配置就发起调用直接报错。
    """
    if cfg is None:
        raise AIError("未提供 AI 调用配置，请先在「AI 配置」页完成该能力的配置")
    base, key, model = cfg
    payload = json.dumps({
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.2,
    }).encode("utf-8")
    try:
        body = _request(base, key, "/chat/completions", payload, timeout)
    except AIError:
        raise
    content = body.get("choices", [{}])[0].get("message", {}).get("content")
    if not isinstance(content, str) or not content.strip():
        raise AIError("模型返回了空内容")
    return content


def chat_vision(system: str, user: str, image_urls: list[str],
                cfg: tuple[str, str, str] | None, timeout: int = 180) -> str:
    """单轮视觉对话：user 消息为「文本 + 图片」的多模态 content 数组。

    image_urls 是 data URL（data:image/png;base64,...），走 OpenAI 兼容的
    image_url 字段；调用的模型必须支持视觉输入，否则由服务端报错。
    """
    if cfg is None:
        raise AIError("未提供 AI 调用配置，请先在「AI 配置」页完成该能力的配置")
    base, key, model = cfg
    content = [{"type": "text", "text": user}]
    content.extend({"type": "image_url", "image_url": {"url": url}} for url in image_urls)
    payload = json.dumps({
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ],
        "temperature": 0.2,
    }).encode("utf-8")
    try:
        body = _request(base, key, "/chat/completions", payload, timeout)
    except AIError:
        raise
    reply = body.get("choices", [{}])[0].get("message", {}).get("content")
    if not isinstance(reply, str) or not reply.strip():
        raise AIError("模型返回了空内容")
    return reply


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


def chat_messages_stream(messages: list[dict], cfg: tuple[str, str, str] | None,
                         timeout: int = 120, temperature: float = 0.2,
                         usage_out: dict | None = None):
    """多轮对话流式版（OpenAI 兼容 SSE，stream=true）：逐段 yield 增量文本。

    建连直连不走代理；连上后中途读断不再重试（重试会导致增量重复）。
    调用方自行累积增量得到完整文本。

    usage_out 传入 dict 时，把服务端最终 chunk 返回的 usage（prompt_tokens /
    completion_tokens / total_tokens）写进去；服务端不返回用量就保持为空。
    """
    if cfg is None:
        raise AIError("未提供 AI 调用配置，请先在「AI 配置」页完成该能力的配置")
    base, key, model = cfg
    headers = {
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }

    def payload_data(extra: dict) -> bytes:
        return json.dumps({
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
            **extra,
        }).encode("utf-8")

    # DashScope 兼容渠道对 qwen3 系模型流式默认开思考（思考段走
    # reasoning_content），拖慢首字延迟且白耗 token，用其扩展参数关掉；
    # stream_options.include_usage 让流式响应在最后一个 chunk 返回 token 用量。
    # 严格按 OpenAI 协议的服务端不认识这些参数会回 400，此时逐项去掉重试
    #（只在错误信息确实提到对应参数时才降级，其他错误原样抛出）。
    candidates = [
        {"enable_thinking": False, "stream_options": {"include_usage": True}},
        {"enable_thinking": False},
        {"stream_options": {"include_usage": True}},
        {},
    ]
    resp = None
    last_err: AIError | None = None
    bad_params: set[str] = set()   # 服务端已明确拒绝的扩展参数，后续候选里跳过
    for extra in candidates:
        if bad_params.intersection(extra):
            continue
        try:
            resp = _connect_stream(base, key, headers, payload_data(extra), timeout)
            break
        except AIError as exc:
            msg = str(exc)
            if "enable_thinking" in msg:
                bad_params.add("enable_thinking")
                last_err = exc
                continue
            if "stream_options" in msg or "include_usage" in msg:
                bad_params.add("stream_options")
                last_err = exc
                continue
            raise
    if resp is None:
        raise last_err or AIError("流式连接失败")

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
                if usage_out is not None and isinstance(usage, dict) and usage:
                    usage_out.clear()
                    usage_out.update(usage)
                delta = (chunk.get("choices") or [{}])[0].get("delta", {}).get("content")
                if isinstance(delta, str) and delta:
                    yield delta
    except AIError:
        raise
    except Exception as exc:
        raise AIError(f"流式读取中断：{_brief(exc)}")


def list_models(base: str, key: str, timeout: int = 10) -> list[str]:
    """从接口拉取可用模型列表（GET /models），供 AI 配置页下拉选择。"""
    body = _request(base, key, "/models", None, timeout)
    ids = sorted(str(m.get("id", "")) for m in body.get("data", []))
    return [i for i in ids if i]


_FENCE_WRAP_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```\s*$", re.S)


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
        data = json.loads(text[start:end + 1])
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
        data = json.loads(text[start:end + 1])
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
