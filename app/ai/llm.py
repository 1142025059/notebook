"""通用 LLM 调用封装 + AI 能力配置解析。

配置分三层，逐字段回落（能力行 → 全局默认行 → .env / 环境变量）：
- ai_configs 表里每个 AI 能力一行独立配置；
- capability='default' 是全局默认行；
- .env / 环境变量作为初始兜底（.env.example）。

页内叫「AI 配置」：每个 AI 能力在 capabilities.py 登记档案，
独立配置调用地址 / API Key / 模型，配置不完整时按上述顺序继承。
"""

import hashlib
import json
import os
import re
import urllib.request
from pathlib import Path

from ..db import db

ROOT = Path(__file__).resolve().parent.parent.parent  # app/ai/llm.py → 项目根
ENV_PATH = ROOT / ".env"

FIELDS = (("base_url", "LLM_BASE_URL"), ("api_key", "LLM_API_KEY"), ("model", "LLM_MODEL"))


class AIError(Exception):
    """AI 调用失败的基类（配置缺失、请求失败、返回不符合约定）。"""


def load_env() -> dict:
    env = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip().strip('"').strip("'")
    return env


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


def resolve_parts(capability: str = "default") -> tuple[dict, dict]:
    """返回 (各字段生效值, 各字段来源)。来源 ∈ {'cap','default','env',''}，空表示未配置。"""
    with db() as conn:
        rows = conn.execute(
            "SELECT capability, base_url, api_key, model FROM ai_configs WHERE capability IN (?, 'default')",
            (capability,),
        ).fetchall()
    stored = {r["capability"]: r for r in rows}
    env_vals = load_env()

    values, sources = {}, {}
    for field, env_key in FIELDS:
        value, source = "", ""
        for layer, src in (("cap", stored.get(capability)), ("default", stored.get("default"))):
            if src is not None and (src[field] or "").strip():
                value, source = src[field].strip(), layer
                break
        if not value:
            value = (os.environ.get(env_key) or env_vals.get(env_key) or "").strip()
            if value:
                source = "env"
        values[field], sources[field] = value, source
    return values, sources


def resolve_config(capability: str = "default") -> tuple[str, str, str]:
    """解析某能力的生效配置 (base_url, api_key, model)，不完整抛 AIError。"""
    values, _ = resolve_parts(capability)
    base, key, model = values["base_url"], values["api_key"], values["model"]
    if not (base and key and model):
        raise AIError(
            f"AI 能力「{capability}」的配置不完整（接口地址 / API Key / 模型），请到「AI 配置」页补全"
        )
    return base.rstrip("/"), key, model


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


def chat(system: str, user: str, cfg: tuple[str, str, str] | None = None, timeout: int = 90) -> str:
    """发起一次对话，返回 assistant 回复文本。

    cfg=(base_url, api_key, model) 为某 AI 能力解析出的配置；缺省解析全局默认。
    """
    base, key, model = cfg if cfg else resolve_config("default")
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


def list_models(base: str, key: str, timeout: int = 10) -> list[str]:
    """从接口拉取可用模型列表（GET /models），供 AI 配置页下拉选择。"""
    body = _request(base, key, "/models", None, timeout)
    ids = sorted(str(m.get("id", "")) for m in body.get("data", []))
    return [i for i in ids if i]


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
