"""通用 LLM 调用封装：OpenAI 兼容的 chat/completions 接口。

配置从项目根 .env 读取（KEY=VALUE 行），环境变量同名键优先：
LLM_BASE_URL（如 https://api.openai.com/v1）、LLM_API_KEY、LLM_MODEL。
每次调用时读取 .env，改配置不用重启服务。

原则：AI 调用花钱，只在用户显式点击触发（与 reviewer.py 的原则一致）。
"""

import hashlib
import json
import os
import re
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent  # app/ai/llm.py → 项目根
ENV_PATH = ROOT / ".env"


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


def config() -> tuple[str, str, str]:
    """返回 (base_url, api_key, model)；环境变量优先于 .env 文件。"""
    env = load_env()
    base = os.environ.get("LLM_BASE_URL") or env.get("LLM_BASE_URL") or ""
    key = os.environ.get("LLM_API_KEY") or env.get("LLM_API_KEY") or ""
    model = os.environ.get("LLM_MODEL") or env.get("LLM_MODEL") or ""
    if not (base and key and model):
        raise AIError(
            "尚未配置 AI 模型：请在项目根目录创建 .env（参考 .env.example），"
            "设置 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL"
        )
    return base.rstrip("/"), key, model


def _brief(exc: BaseException, limit: int = 160) -> str:
    return str(exc).strip()[:limit] or type(exc).__name__


def current_settings() -> dict:
    """三项配置的当前值（环境变量优先于 .env），供设置页回显。"""
    env = load_env()

    def pick(key: str) -> str:
        return os.environ.get(key) or env.get(key) or ""

    return {
        "base_url": pick("LLM_BASE_URL"),
        "api_key": pick("LLM_API_KEY"),
        "model": pick("LLM_MODEL"),
    }


def save_config(base_url: str, api_key: str, model: str) -> None:
    """把三项写回 .env，其他行（注释、别的键）原样保留。"""
    updates = {
        "LLM_BASE_URL": base_url.rstrip("/"),
        "LLM_API_KEY": api_key.strip(),
        "LLM_MODEL": model.strip(),
    }
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    out: list[str] = []
    seen: set[str] = set()
    for line in lines:
        stripped = line.strip()
        key = stripped.split("=", 1)[0].strip() if "=" in stripped and not stripped.startswith("#") else ""
        if key in updates:
            out.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            out.append(line)
    for key, value in updates.items():
        if key not in seen:
            out.append(f"{key}={value}")
    ENV_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")


def list_models(timeout: int = 10) -> list[str]:
    """从接口拉取可用模型列表（GET /models），供设置页下拉选择。"""
    base, key, _ = config()
    last_err: BaseException | None = None
    for use_proxy in (True, False):
        try:
            handlers = [] if use_proxy else [urllib.request.ProxyHandler({})]
            opener = urllib.request.build_opener(*handlers)
            req = urllib.request.Request(base + "/models",
                                         headers={"Authorization": "Bearer " + key})
            with opener.open(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            ids = sorted(str(m.get("id", "")) for m in body.get("data", []))
            return [i for i in ids if i]
        except Exception as exc:
            last_err = exc
    raise AIError(f"模型列表获取失败：{_brief(last_err)}")


def config_fingerprint() -> str:
    """当前配置的指纹：Base URL 或 Key 变了，浏览器缓存的模型列表就该失效。"""
    s = current_settings()
    raw = s["base_url"] + "|" + s["api_key"]
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def chat(system: str, user: str, timeout: int = 90) -> str:
    """发起一次对话，返回 assistant 回复文本。本机代理经常不在，失败后直连重试。"""
    base, key, model = config()
    payload = json.dumps({
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.2,
    }).encode("utf-8")

    last_err: BaseException | None = None
    for use_proxy in (True, False):
        try:
            handlers = [] if use_proxy else [urllib.request.ProxyHandler({})]
            opener = urllib.request.build_opener(*handlers)
            req = urllib.request.Request(
                base + "/chat/completions",
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + key,
                },
            )
            with opener.open(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            content = body["choices"][0]["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise AIError("模型返回了空内容")
            return content
        except Exception as exc:
            last_err = exc
    raise AIError(f"AI 调用失败：{_brief(last_err)}")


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
