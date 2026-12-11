from __future__ import annotations

import os

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from sandbox_mcp.config import Config
from sandbox_mcp.limits import check_agent_settings
from sandbox_mcp.registry import Agent, get_agent, load_agents, register_agent
from sandbox_mcp.server import build_app, current_agent, sandbox_config


class FakeMgr:
    def __init__(self, running: bool = False):
        self.is_running = running

    def status(self, agent: Agent):
        return {"running": self.is_running, "agent_id": agent.agent_id}


def _cfg(tmp_path) -> Config:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    agents = str(tmp_path / "agents.toml")
    cfg = Config(
        max_vms=2,
        total_ram_mb=2048,
        max_vcpu=4,
        max_ram_mb=1536,
        images_dir=str(tmp_path / "images"),
        log_dir=str(tmp_path / "log"),
        run_dir=str(tmp_path / "run"),
        agents_path=agents,
        config_path=str(tmp_path / "sandbox-mcp.toml"),
        tls_dir=str(tmp_path / "tls"),
    )
    register_agent(agents, "agent-a", str(ws), cfg.images_dir, vnc_port=5910)
    register_agent(agents, "agent-b", str(ws), cfg.images_dir, vnc_port=5911)
    return cfg


async def _as(agent_id: str, **kw):
    tok = current_agent.set(agent_id)
    try:
        return await sandbox_config(**kw)
    finally:
        current_agent.reset(tok)


def test_check_agent_settings_limits():
    assert check_agent_settings(2, 768, 4, 1536) is None
    assert "vcpu" in check_agent_settings(0, 768, 4, 1536)
    assert "vcpu" in check_agent_settings(5, 768, 4, 1536)
    assert "ram_mb" in check_agent_settings(2, 128, 4, 1536)
    assert "ram_mb" in check_agent_settings(2, 2048, 4, 1536)


@pytest.mark.asyncio
async def test_config_without_args_returns_current_settings(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    out = await _as("agent-a")
    assert out == {
        "ok": True,
        "vcpu": 2,
        "ram_mb": 1024,
        "network": "off",
        "idle_minutes": 15,
        "image": "alpine",
        "custom_workspace": True,
        "workspace_ro": False,
        "changed": [],
        "restart_needed": False,
    }


@pytest.mark.asyncio
async def test_config_updates_and_persists(tmp_path):
    cfg = _cfg(tmp_path)
    before = get_agent(load_agents(cfg.agents_path), "agent-a")
    build_app(cfg, FakeMgr())
    out = await _as("agent-a", vcpu=1, ram_mb=512, network=True)
    assert out["changed"] == ["vcpu", "ram_mb", "network"]
    assert out["network"] == "on"
    after = get_agent(load_agents(cfg.agents_path), "agent-a")
    assert (after.vcpu, after.ram_mb, after.network) == (1, 512, True)
    assert after.token_sha256 == before.token_sha256
    assert after.workspace == before.workspace
    assert after.vnc_port == before.vnc_port


@pytest.mark.asyncio
async def test_config_only_changes_calling_agent(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    await _as("agent-a", vcpu=3)
    b = get_agent(load_agents(cfg.agents_path), "agent-b")
    assert (b.vcpu, b.ram_mb, b.network) == (2, 1024, False)


@pytest.mark.asyncio
async def test_config_out_of_range_is_rejected_and_not_saved(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    raw = open(cfg.agents_path, encoding="utf-8").read()
    for kw in ({"vcpu": 0}, {"vcpu": 5}, {"ram_mb": 100}, {"ram_mb": 4096}):
        with pytest.raises(ToolError):
            await _as("agent-a", **kw)
    assert open(cfg.agents_path, encoding="utf-8").read() == raw


@pytest.mark.asyncio
async def test_config_restart_needed_only_when_running_and_changed(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr(running=True))
    assert (await _as("agent-a", vcpu=2))["restart_needed"] is False
    assert (await _as("agent-a", vcpu=1))["restart_needed"] is True
    build_app(cfg, FakeMgr(running=False))
    assert (await _as("agent-a", vcpu=3))["restart_needed"] is False


@pytest.mark.asyncio
async def test_config_is_audited(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    await _as("agent-a", ram_mb=1536)
    logs = "".join(open(os.path.join(cfg.log_dir, f), encoding="utf-8").read() for f in os.listdir(cfg.log_dir))
    assert "tool=sandbox_config" in logs
    assert "ram_mb=1536" in logs


def _bot_ws(mnt, user):
    d = mnt / "c" / "Users" / user / "AppData" / "Roaming" / "TecAdRiseBot" / "workspaces"
    d.mkdir(parents=True)
    return str(d)


def test_default_workspace_roots_finds_tecadrisebot_folders_in_wsl(tmp_path):
    from sandbox_mcp.config import default_workspace_roots

    mnt = tmp_path / "mnt"
    found = _bot_ws(mnt, "alice")
    (mnt / "c" / "Users" / "bob").mkdir(parents=True)
    assert default_workspace_roots(str(mnt)) == [found]


def test_default_workspace_roots_empty_without_wsl_drives(tmp_path):
    from sandbox_mcp.config import default_workspace_roots

    assert default_workspace_roots(str(tmp_path / "missing")) == []


def test_load_config_uses_default_roots_when_key_absent(tmp_path, monkeypatch):
    import sandbox_mcp.config as config

    monkeypatch.setattr(config, "default_workspace_roots", lambda mnt_root="/mnt": ["/mnt/c/x/workspaces"])
    path = tmp_path / "sandbox-mcp.toml"
    path.write_text("max_vms = 2\n", encoding="utf-8")
    assert config.load_config(str(path)).allowed_workspace_roots == ["/mnt/c/x/workspaces"]


def test_load_config_explicit_empty_roots_keeps_mounting_off(tmp_path, monkeypatch):
    import sandbox_mcp.config as config

    monkeypatch.setattr(config, "default_workspace_roots", lambda mnt_root="/mnt": ["/mnt/c/x/workspaces"])
    path = tmp_path / "sandbox-mcp.toml"
    path.write_text("allowed_workspace_roots = []\n", encoding="utf-8")
    assert config.load_config(str(path)).allowed_workspace_roots == []
