"""本地启动：python -m mcp_server。"""
from .config import settings
from .server import mcp


def main() -> None:
    mcp.run(
        transport="streamable-http",
        host=settings.mcp_host,
        port=settings.mcp_port,
        streamable_http_path=settings.mcp_path,
    )


if __name__ == "__main__":
    main()