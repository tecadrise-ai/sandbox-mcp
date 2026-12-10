from __future__ import annotations

import os

import uvicorn

from sandbox_mcp.admin import admin_key_path
from sandbox_mcp.config import load_config
from sandbox_mcp.logutil import log
from sandbox_mcp.registry import load_agents
from sandbox_mcp.server import build_app
from sandbox_mcp.tls import uvicorn_ssl_args
from sandbox_mcp.vm import Manager


def serve(app, host: str, port: int, on_shutdown, **ssl_args) -> None:
    """Run uvicorn and call on_shutdown inside its shutdown.

    uvicorn re-raises SIGTERM after it stops, which ends the process before a
    finally block after uvicorn.run() could run, so cleanup must happen here.
    """

    class _Server(uvicorn.Server):
        async def shutdown(self, sockets=None) -> None:
            try:
                await super().shutdown(sockets=sockets)
            finally:
                on_shutdown()

    _Server(uvicorn.Config(app, host=host, port=port, log_level="warning", **ssl_args)).run()


def main() -> None:
    cfg = load_config()
    try:
        ssl_args, fp = uvicorn_ssl_args(cfg)
    except ValueError as e:
        log("sandbox-mcp", "FAILED", str(e))
        raise SystemExit(2)
    if not os.path.isfile(admin_key_path(cfg)):
        log("admin", "FAILED", "no admin key: run python -m sandbox_mcp.admin init (admin tools are disabled until then)")
    mgr = Manager(cfg)
    app = build_app(cfg, mgr)
    mgr.start_reaper(lambda: load_agents(cfg.agents_path))
    scheme = "https" if ssl_args else "http"
    log("sandbox-mcp", "START", "listen %s://%s:%s" % (scheme, cfg.listen_host, cfg.listen_port))
    if fp:
        log("tls", "DONE", "fingerprint %s" % fp)

    def _stop() -> None:
        mgr.stop_all()
        log("sandbox-mcp", "DONE", "stopped")

    serve(app, cfg.listen_host, int(cfg.listen_port), _stop, **ssl_args)


if __name__ == "__main__":
    main()
