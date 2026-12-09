from __future__ import annotations

import argparse
import sys

from sandbox_mcp.config import load_config
from sandbox_mcp.registry import register_agent
from sandbox_mcp.tls import uvicorn_ssl_args


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m sandbox_mcp.register")
    p.add_argument("--agent-id", required=True)
    p.add_argument("--workspace", required=True)
    p.add_argument("--vcpu", type=int, default=2)
    p.add_argument("--ram-mb", type=int, default=1024)
    p.add_argument("--vnc-port", type=int, default=5910)
    p.add_argument("--network", action="store_true")
    p.add_argument("--no-network", action="store_true")
    p.add_argument("--image", default="")
    p.add_argument("--config", default="")
    args = p.parse_args(argv)
    cfg = load_config(args.config or None)
    network = bool(args.network) and not args.no_network
    token = register_agent(
        cfg.agents_path,
        args.agent_id,
        args.workspace,
        cfg.images_dir,
        vcpu=args.vcpu,
        ram_mb=args.ram_mb,
        vnc_port=args.vnc_port,
        network=network,
        image=args.image,
    )
    print(token)
    print("token printed once; only sha256 stored in agents.toml", file=sys.stderr)
    _, fp = uvicorn_ssl_args(cfg)
    print("tls fingerprint: %s" % (fp or "tls is off"), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
