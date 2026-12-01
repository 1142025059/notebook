"""MCP 服务配置：全部通过环境变量覆盖，本地默认 127.0.0.1。"""
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    api_url: str = os.environ.get("NOTEBOOK_API_URL", "http://127.0.0.1:8000").rstrip("/")
    api_timeout: float = float(os.environ.get("NOTEBOOK_API_TIMEOUT", "30"))
    mcp_host: str = os.environ.get("NOTEBOOK_MCP_HOST", "127.0.0.1")
    mcp_port: int = int(os.environ.get("NOTEBOOK_MCP_PORT", "8765"))
    mcp_path: str = os.environ.get("NOTEBOOK_MCP_PATH", "/mcp")


settings = Settings()