"""SafeNano 入口点"""

from __future__ import annotations

import sys


def main() -> None:
    """CLI 入口，由 pyproject.toml 的 [project.scripts] 注册"""
    from safenano.gateway.cli import cli
    cli()


def serve() -> None:
    """启动 Web 服务"""
    import uvicorn
    from safenano.config import load_config

    cfg = load_config()
    uvicorn.run(
        "safenano.server:app",
        host=cfg.server.host,
        port=cfg.server.port,
        workers=cfg.server.workers,
        reload=False,
        log_level=cfg.logging.level.lower(),
    )


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "serve":
        serve()
    else:
        main()
