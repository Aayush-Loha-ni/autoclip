"""FastAPI应用入口点 - Web模式"""

import logging
from backend.app_factory import create_app

# 创建应用实例
app = create_app(mode="web")

logger = logging.getLogger(__name__)


def normalize_bind_host(host: str | None) -> str:
    # "" passed to uvicorn means all interfaces; the guard treats "" as
    # loopback, so normalize empty to loopback here to keep them consistent.
    cleaned = (host or "").strip()
    if cleaned and set(cleaned) == {"."}:
        raise ValueError(f'无效的 AUTOCLIP_HOST 绑定地址: {host!r}（"." / ".." 不是合法主机名）')
    return cleaned or "127.0.0.1"


def build_server(host: str, port: int):
    """E5: uvicorn.Config rebuilds the uvicorn handlers (propagate=False, no filters), so the
    unified redacting filter must be attached *after* it — same rule as desktop_main."""
    import uvicorn
    from backend.core.log_redaction import install_log_redaction
    config = uvicorn.Config(app, host=host, port=port)
    install_log_redaction()
    return uvicorn.Server(config)


if __name__ == "__main__":
    import sys
    
    # 默认端口
    port = 8000
    
    # 检查命令行参数
    if len(sys.argv) > 1:
        for i, arg in enumerate(sys.argv):
            if arg == "--port" and i + 1 < len(sys.argv):
                try:
                    port = int(sys.argv[i + 1])
                except ValueError:
                    logger.error(f"无效的端口号: {sys.argv[i + 1]}")
                    port = 8000
    
    # 默认只听本机；Docker / 局域网访问显式设 AUTOCLIP_HOST=0.0.0.0（Dockerfile 的 CMD 自带 --host）
    import os
    host = normalize_bind_host(os.getenv("AUTOCLIP_HOST", "127.0.0.1"))
    logger.info(f"启动服务器，地址: {host}:{port}")
    build_server(host, port).run()