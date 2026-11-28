"""通用 LLM 调用封装 + AI 能力配置读取。

每个 AI 能力在 capabilities.py 登记档案，在 ai_configs 表里保存一份自己的
调用配置（接口地址 / API Key / 模型）。能力之间互不继承，没有全局默认，
也没有 .env 兜底：配置不完整的能力直接不可用，调用时报错提示到 AI 配置页补全。
"""

import hashlib
import json
import re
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
            "SELECT base_url, api_key, model FROM ai_configs WHERE capability = ?",
            (capability,),
        ).fetchone()
    if row is None:
        return None
    return {"base_url": row["base_url"], "api_key": row["api_key"], "model": row["model"]}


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


def fingerprint(base_url: str, api_key: str) -> str:
    """配置指纹：Base URL 或 Key 变了，浏览器缓存的模型列表就该失效。"""
    return hashlib.sha1((base_url + "|" + api_key).encode("utf-8")).hexdigest()[:16]


def _brief(exc: BaseException, limit: int = 160) -> str:
    return str(exc).strip()[:limit] or type(exc).__name__


def _request(base: str, key: str, path: str, payload: bytes | None, timeout: int) -> dict:
    """OpenAI 兼容请求：先按系统代理，失败后直连重试（本机代理经常不在）。"""
    data = None
    headers = {"Authorization": "Bearer " + key}
    if payload is not None:
        data = payload
        headers["Content-Type"] = "application/json"
    last_err: BaseException | None = None
    for use_proxy in (True, False):
        try:
            handlers = [] if use_proxy else [urllib.request.ProxyHandler({})]
            opener = urllib.request.build_opener(*handlers)
            req = urllib.request.Request(base + path, data=data, headers=headers)
            with opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
    raise AIError(f"接口调用失败：{_brief(last_err)}")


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


def _connect_stream(base: str, key: str, headers: dict, payload: bytes, timeout: int):
    """建立流式连接：先系统代理，失败后直连重试（本机代理经常不在）。

    HTTPError 时把响应体带进错误信息，调用方可据此识别服务端拒绝的参数。
    """
    last_err: BaseException | None = None
    for use_proxy in (True, False):
        try:
            handlers = [] if use_proxy else [urllib.request.ProxyHandler({})]
            opener = urllib.request.build_opener(*handlers)
            req = urllib.request.Request(base + "/chat/completions", data=payload,
                                         headers=headers)
            return opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            last_err = AIError(f"{exc} {body}".strip())
        except Exception as exc:
            last_err = exc
    raise AIError(f"接口调用失败：{_brief(last_err)}")


def chat_messages_stream(messages: list[dict], cfg: tuple[str, str, str] | None,
                         timeout: int = 120, temperature: float = 0.2):
    """多轮对话流式版（OpenAI 兼容 SSE，stream=true）：逐段 yield 增量文本。

    建连沿用先代理后直连的重试约定；连上后中途读断不再重试（重试会导致
    增量重复）。调用方自行累积增量得到完整文本。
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
    # 严格按 OpenAI 协议的服务端不认识该参数会回 400，此时自动去掉重试。
    try:
        resp = _connect_stream(base, key, headers,
                               payload_data({"enable_thinking": False}), timeout)
    except AIError as exc:
        if "enable_thinking" not in str(exc):
            raise
        resp = _connect_stream(base, key, headers, payload_data({}), timeout)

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


def extract_json_object(text: str) -> dict:
    """从模型回复中提取一个 JSON 对象，容忍 ```json 围栏和前后闲话。"""
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.+?)\s*```", text, re.S)
    if fence:
        text = fence.group(1).strip()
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
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.+?)\s*```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end == -1 or end < start:
        raise AIError("模型没有返回预期的 JSON 数组")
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
