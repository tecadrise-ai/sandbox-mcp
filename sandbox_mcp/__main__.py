from __future__ import annotations

import os

import uvicorn

from sandbox_mcp.config import load_config
from sandbox_mcp.logutil import log
from sandbox_mcp.server import build_app
from sandbox_mcp.tls import uvicorn_ssl_args
from sandbox_mcp.vm import Manager


def main() -> None:
    cfg = load_config()
    try:
        ssl_args, fp = uvicorn_ssl_args(cfg)
    except ValueError as e:
        log("sandbox-mcp", "FAILED", str(e))
        raise SystemExit(2)
    mgr = Manager(cfg)
    app = build_app(cfg, mgr)
    scheme = "https" if ssl_args else "http"
    log("sandbox-mcp", "START", "listen %s://%s:%s" % (scheme, cfg.listen_host, cfg.listen_port))
    if fp:
        log("tls", "DONE", "fingerprint %s" % fp)
    try:
        uvicorn.run(app, host=cfg.listen_host, port=int(cfg.listen_port), log_level="warning", **ssl_args)
    finally:
        mgr.stop_all()
        log("sandbox-mcp", "DONE", "stopped")


if __name__ == "__main__":
    main()
