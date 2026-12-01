"""后端 /api/v1 的瘦 HTTP 客户端。

MCP 层不 import app.db，也不写 SQL；以后后端换 PostgreSQL 或加鉴权，
这里只需要跟着 API 契约调整。
"""
import httpx

from .config import settings


class NotebookAPIError(RuntimeError):
    """后端 API 调用失败，消息可直接展示给模型。"""


class NotebookClient:
    def __init__(self, base_url: str | None = None, timeout: float | None = None,
                 transport: httpx.BaseTransport | None = None):
        kwargs = {
            "base_url": (base_url or settings.api_url).rstrip("/"),
            "timeout": timeout if timeout is not None else settings.api_timeout,
            # 本机代理环境不可靠，和项目其他出站请求一样强制直连
            "trust_env": False,
        }
        if transport is not None:
            kwargs["transport"] = transport
        self._client = httpx.Client(**kwargs)

    def close(self) -> None:
        self._client.close()

    def _request(self, method: str, path: str, **kwargs) -> dict:
        try:
            resp = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise NotebookAPIError(
                f"后端 API 不可用（{self._client.base_url}）：{exc}. 请先启动 Notebook 服务。"
            ) from exc

        if resp.status_code >= 400:
            try:
                detail = resp.json().get("detail") or resp.text
            except ValueError:
                detail = resp.text
            raise NotebookAPIError(f"后端返回 {resp.status_code}：{detail}")
        try:
            return resp.json()
        except ValueError as exc:
            raise NotebookAPIError("后端返回了非 JSON 响应") from exc

    def categories(self) -> dict:
        return self._request("GET", "/api/v1/categories")

    def stage_questions(self, category: str, items: list[dict], label: str = "") -> dict:
        return self._request("POST", "/api/v1/imports/questions", json={
            "category": category,
            "items": items,
            "label": label,
            "source": "mcp",
        })

    def stage_summaries(self, category: str, items: list[dict], label: str = "") -> dict:
        return self._request("POST", "/api/v1/imports/summaries", json={
            "category": category,
            "items": items,
            "label": label,
            "source": "mcp",
        })

    def import_status(self, import_id: int) -> dict:
        return self._request("GET", f"/api/v1/imports/{int(import_id)}")

    def search_questions(self, query: str = "", category: str = "",
                         limit: int = 20) -> dict:
        return self._request("GET", "/api/v1/questions", params={
            "q": query, "category": category, "limit": limit,
        })

    def get_question(self, question_id: int) -> dict:
        return self._request("GET", f"/api/v1/questions/{int(question_id)}")

    def search_summaries(self, query: str = "", category: str = "",
                         limit: int = 20) -> dict:
        return self._request("GET", "/api/v1/summaries", params={
            "q": query, "category": category, "limit": limit,
        })

    def get_summary(self, summary_id: int) -> dict:
        return self._request("GET", f"/api/v1/summaries/{int(summary_id)}")