from __future__ import annotations

import glob
import os
import tomllib
from dataclasses import dataclass, field

_BIN = "/opt/sandbox-mcp/bin"
_CH = _BIN + "/cloud-hypervisor"
# TecAdRiseBot keeps one folder per agent here on Windows; WSL mounts Windows drives under /mnt.
_BOT_WORKSPACES = "*/Users/*/AppData/Roaming/TecAdRiseBot/workspaces"


@dataclass
class Config:
    listen_host: str = "127.0.0.1"
    listen_port: int = 8765
    max_vms: int = 4
    total_ram_mb: int = 4096
    max_vcpu: int = 4
    max_ram_mb: int = 2048
    images_dir: str = "/var/lib/sandbox-mcp/images"
    log_dir: str = "/var/lib/sandbox-mcp/log"
    base_image: str = "/var/lib/sandbox-mcp/base/alpine.ext4"
    kernel: str = _BIN + "/vmlinux"
    ch_bin: str = _CH
    virtiofsd_bin: str = _BIN + "/virtiofsd"
    exec_timeout_default_s: int = 60
    exec_timeout_max_s: int = 300
    agents_path: str = ""
    config_path: str = ""
    run_dir: str = "/run/sandbox-mcp"
    tls: str = "auto"
    tls_dir: str = ""
    tls_hosts: list[str] = field(default_factory=list)
    workspaces_dir: str = "/var/lib/sandbox-mcp/workspaces"
    # None = not set in the toml: use default_workspace_roots(). [] = custom workspaces off.
    allowed_workspace_roots: list[str] | None = None
    admin_key_path: str = ""


def default_workspace_roots(mnt_root: str = "/mnt") -> list[str]:
    """TecAdRiseBot workspaces folders on the Windows drives that WSL mounts under mnt_root."""
    return sorted(p for p in glob.glob(os.path.join(mnt_root, _BOT_WORKSPACES)) if os.path.isdir(p))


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
    if cfg.allowed_workspace_roots is None:
        cfg.allowed_workspace_roots = default_workspace_roots()
    cfg.agents_path = os.environ.get("SANDBOX_MCP_AGENTS") or os.path.join(
        os.path.dirname(os.path.abspath(cfg.config_path)) or config_dir(), "agents.toml"
    )
    return cfg
