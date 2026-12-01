"""供 uvicorn / 容器部署使用的 ASGI 入口。本地开发由 __main__.py 启动。"""
from .config import settings
from .server import mcp

app = mcp.streamable_http_app(
    streamable_http_path=settings.mcp_path,
    host=settings.mcp_host,
)