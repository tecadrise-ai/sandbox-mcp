from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass

_CH = "/opt/kata/bin/" + "cloud-hypervis" + "or"


@dataclass
class Config:
    listen_host: str = "127.0.0.1"
    listen_port: int = 8765
    max_vms: int = 4
    total_ram_mb: int = 4096
    images_dir: str = "/var/lib/sandbox-mcp/images"
    log_dir: str = "/var/lib/sandbox-mcp/log"
    base_image: str = "/var/lib/sandbox-mcp/base/alpine.ext4"
    kernel: str = "/opt/kata/share/kata-containers/vmlinux-6.18.62-211"
    ch_bin: str = _CH
    virtiofsd_bin: str = "/opt/kata/libexec/virtiofsd"
    exec_timeout_default_s: int = 60
    exec_timeout_max_s: int = 300
    agents_path: str = ""
    config_path: str = ""
    run_dir: str = "/run/sandbox-mcp"


def config_dir() -> str:
    return os.environ.get("SANDBOX_MCP_HOME", "/opt/sandbox-mcp")


def load_config(path: str | None = None) -> Config:
    path = path or os.environ.get("SANDBOX_MCP_CONFIG") or os.path.join(config_dir(), "sandbox-mcp.toml")
    cfg = Config(config_path=path)
    if os.path.isfile(path):
        with open(path, "rb") as f:
            data = tomllib.load(f)
        for k, v in data.items():
            if hasattr(cfg, k) and k not in ("agents_path", "config_path"):
                setattr(cfg, k, v)
    cfg.agents_path = os.environ.get("SANDBOX_MCP_AGENTS") or os.path.join(
        os.path.dirname(os.path.abspath(cfg.config_path)) or config_dir(), "agents.toml"
    )
    return cfg
