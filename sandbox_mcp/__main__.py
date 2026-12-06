from __future__ import annotations

import os

import uvicorn

from sandbox_mcp.config import load_config
from sandbox_mcp.logutil import log
from sandbox_mcp.server import build_app
from sandbox_mcp.vm import Manager


def main() -> None:
    cfg = load_config()
    mgr = Manager(cfg)
    app = build_app(cfg, mgr)
    log("sandbox-mcp", "START", "listen %s:%s" % (cfg.listen_host, cfg.listen_port))
    try:
        uvicorn.run(app, host=cfg.listen_host, port=int(cfg.listen_port), log_level="warning")
    finally:
        mgr.stop_all()
        log("sandbox-mcp", "DONE", "stopped")


if __name__ == "__main__":
    main()
