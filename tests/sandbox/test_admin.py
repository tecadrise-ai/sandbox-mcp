from __future__ import annotations

import os

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from sandbox_mcp.admin import admin_key_path, ensure_admin_key, is_admin_token, list_images, new_admin_key
from sandbox_mcp.config import Config
from sandbox_mcp.registry import agent_for_token, get_agent, hash_token, load_agents
from sandbox_mcp.server import (
    build_app,
    current_admin,
    current_agent,
    sandbox_config,
    sandbox_images,
    sandbox_new_token,
    sandbox_register,
    sandbox_reset_image,
    sandbox_set_workspace,
    sandbox_unregister,
)
from sandbox_mcp.vm import Manager


class FakeMgr:
    def __init__(self):
        self.stopped: list[str] = []
        self.running: set[str] = set()

    def status(self, agent):
        return {"running": agent.agent_id in self.running, "agent_id": agent.agent_id}

    def stop(self, agent_id):
        self.stopped.append(agent_id)
        self.running.discard(agent_id)
        return {"running": False, "agent_id": agent_id}


def _cfg(tmp_path) -> Config:
    base = tmp_path / "base"
    base.mkdir()
    (base / "alpine.ext4").write_bytes(b"a" * 10)
    (base / "alpine-dev.ext4").write_bytes(b"b" * 10)
    (base / "notes.txt").write_text("not an image")
    return Config(
        max_vms=2,
        total_ram_mb=2048,
        max_vcpu=4,
        max_ram_mb=1536,
        images_dir=str(tmp_path / "images"),
        log_dir=str(tmp_path / "log"),
        run_dir=str(tmp_path / "run"),
        base_image=str(base / "alpine.ext4"),
        workspaces_dir=str(tmp_path / "workspaces"),
        agents_path=str(tmp_path / "agents.toml"),
        config_path=str(tmp_path / "sandbox-mcp.toml"),
        tls_dir=str(tmp_path / "tls"),
    )


async def _admin(fn, **kw):
    tok = current_admin.set(True)
    try:
        return await fn(**kw)
    finally:
        current_admin.reset(tok)


async def _as(agent_id, fn, **kw):
    tok = current_agent.set(agent_id)
    try:
        return await fn(**kw)
    finally:
        current_agent.reset(tok)


def _logs(cfg) -> str:
    return "".join(open(os.path.join(cfg.log_dir, f), encoding="utf-8").read() for f in os.listdir(cfg.log_dir))


# admin key


def test_admin_key_created_once_and_only_hash_stored(tmp_path):
    cfg = _cfg(tmp_path)
    key = ensure_admin_key(cfg)
    assert key and len(key) >= 40
    stored = open(admin_key_path(cfg), encoding="utf-8").read().strip()
    assert stored == hash_token(key)
    assert key not in stored
    assert oct(os.stat(admin_key_path(cfg)).st_mode & 0o777) == "0o600"
    assert ensure_admin_key(cfg) is None
    assert is_admin_token(cfg, key)
    assert not is_admin_token(cfg, "wrong")
    assert not is_admin_token(cfg, "")


def test_new_admin_key_replaces_old(tmp_path):
    cfg = _cfg(tmp_path)
    old = ensure_admin_key(cfg)
    new = new_admin_key(cfg)
    assert new != old
    assert is_admin_token(cfg, new)
    assert not is_admin_token(cfg, old)


def test_no_admin_key_file_means_nobody_is_admin(tmp_path):
    cfg = _cfg(tmp_path)
    assert not is_admin_token(cfg, "anything")


# images


def test_list_images_only_ext4_sorted(tmp_path):
    cfg = _cfg(tmp_path)
    assert list_images(cfg) == ["alpine", "alpine-dev"]


@pytest.mark.asyncio
async def test_images_tool_lists_images_and_limits(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    out = await _admin(sandbox_images)
    assert out["images"] == ["alpine", "alpine-dev"]
    assert out["default"] == "alpine"
    assert out["limits"]["vcpu"] == [1, 4]
    assert out["limits"]["ram_mb"] == [256, 1536]
    assert out["limits"]["idle_minutes"] == [0, 1440]


# admin only


@pytest.mark.asyncio
async def test_admin_tools_refuse_agent_tokens_and_no_token(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    for fn, kw in (
        (sandbox_images, {}),
        (sandbox_register, {"agent": "x1"}),
        (sandbox_new_token, {"agent": "x1"}),
        (sandbox_unregister, {"agent": "x1"}),
        (sandbox_reset_image, {"agent": "x1", "image": "alpine"}),
    ):
        with pytest.raises(ToolError, match="admin"):
            await fn(**kw)
        with pytest.raises(ToolError, match="admin"):
            await _as("agent-a", fn, **kw)
    assert load_agents(cfg.agents_path) == []


@pytest.mark.asyncio
async def test_agent_tools_refuse_admin_key(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    with pytest.raises(Exception):
        await _admin(sandbox_config)


# register


@pytest.mark.asyncio
async def test_register_saves_all_settings_and_returns_token(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    out = await _admin(
        sandbox_register, agent="a7316dfa-890b", image="alpine-dev", vcpu=1, ram_mb=512, network=True, idle_minutes=30
    )
    assert out["ok"] is True
    token = out["token"]
    rec = agent_for_token(load_agents(cfg.agents_path), token)
    assert rec is not None and rec.agent_id == "a7316dfa-890b"
    assert (rec.base, rec.vcpu, rec.ram_mb, rec.network, rec.idle_minutes) == ("alpine-dev", 1, 512, True, 30)
    assert rec.workspace == os.path.join(cfg.workspaces_dir, "a7316dfa-890b")
    assert os.path.isdir(rec.workspace)
    assert token not in open(cfg.agents_path, encoding="utf-8").read()
    assert "workspace" not in out


@pytest.mark.asyncio
async def test_register_defaults_to_default_image(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    out = await _admin(sandbox_register, agent="a1")
    rec = get_agent(load_agents(cfg.agents_path), "a1")
    assert out["image"] == "alpine" and rec.base == "alpine"
    assert (rec.vcpu, rec.ram_mb, rec.network, rec.idle_minutes) == (2, 1024, False, 15)


@pytest.mark.asyncio
async def test_register_gives_each_agent_its_own_vnc_port(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    await _admin(sandbox_register, agent="a1")
    await _admin(sandbox_register, agent="a2")
    agents = load_agents(cfg.agents_path)
    assert len({a.vnc_port for a in agents}) == 2


@pytest.mark.asyncio
async def test_register_twice_says_already_registered_and_keeps_token(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    first = await _admin(sandbox_register, agent="a1")
    with pytest.raises(ToolError, match="already registered"):
        await _admin(sandbox_register, agent="a1")
    assert agent_for_token(load_agents(cfg.agents_path), first["token"]) is not None


@pytest.mark.asyncio
async def test_register_rejects_bad_input_and_saves_nothing(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    for kw in (
        {"agent": "../etc"},
        {"agent": ""},
        {"agent": "a1", "image": "missing"},
        {"agent": "a1", "image": "../base/alpine"},
        {"agent": "a1", "vcpu": 9},
        {"agent": "a1", "ram_mb": 100},
        {"agent": "a1", "idle_minutes": -1},
        {"agent": "a1", "idle_minutes": 5000},
    ):
        with pytest.raises(ToolError):
            await _admin(sandbox_register, **kw)
    assert load_agents(cfg.agents_path) == []


# new token


@pytest.mark.asyncio
async def test_new_token_replaces_token_and_keeps_the_rest(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    old = (await _admin(sandbox_register, agent="a1", vcpu=3))["token"]
    before = get_agent(load_agents(cfg.agents_path), "a1")
    new = (await _admin(sandbox_new_token, agent="a1"))["token"]
    agents = load_agents(cfg.agents_path)
    after = get_agent(agents, "a1")
    assert new != old
    assert agent_for_token(agents, old) is None
    assert agent_for_token(agents, new).agent_id == "a1"
    assert (after.workspace, after.image, after.base, after.vcpu, after.vnc_port) == (
        before.workspace, before.image, before.base, before.vcpu, before.vnc_port
    )


@pytest.mark.asyncio
async def test_new_token_unknown_agent(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    with pytest.raises(ToolError, match="not registered"):
        await _admin(sandbox_new_token, agent="nope")


# unregister


@pytest.mark.asyncio
async def test_unregister_stops_vm_deletes_entry_and_disk_keeps_files(tmp_path):
    cfg = _cfg(tmp_path)
    mgr = FakeMgr()
    build_app(cfg, mgr)
    await _admin(sandbox_register, agent="a1")
    await _admin(sandbox_register, agent="a2")
    rec = get_agent(load_agents(cfg.agents_path), "a1")
    os.makedirs(os.path.dirname(rec.image), exist_ok=True)
    open(rec.image, "wb").write(b"disk")
    open(os.path.join(rec.workspace, "keep.txt"), "w").write("x")
    out = await _admin(sandbox_unregister, agent="a1")
    assert out["ok"] is True and out["disk_deleted"] is True
    assert mgr.stopped == ["a1"]
    assert not os.path.exists(rec.image)
    assert os.path.isfile(os.path.join(rec.workspace, "keep.txt"))
    agents = load_agents(cfg.agents_path)
    assert [a.agent_id for a in agents] == ["a2"]


@pytest.mark.asyncio
async def test_unregister_unknown_agent(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    with pytest.raises(ToolError, match="not registered"):
        await _admin(sandbox_unregister, agent="nope")


# reset image


@pytest.mark.asyncio
async def test_reset_image_deletes_disk_and_switches_base(tmp_path):
    cfg = _cfg(tmp_path)
    mgr = FakeMgr()
    build_app(cfg, mgr)
    tok = (await _admin(sandbox_register, agent="a1"))["token"]
    rec = get_agent(load_agents(cfg.agents_path), "a1")
    os.makedirs(os.path.dirname(rec.image), exist_ok=True)
    open(rec.image, "wb").write(b"disk")
    out = await _admin(sandbox_reset_image, agent="a1", image="alpine-dev")
    assert out["image"] == "alpine-dev"
    assert mgr.stopped == ["a1"]
    assert not os.path.exists(rec.image)
    after = get_agent(load_agents(cfg.agents_path), "a1")
    assert after.base == "alpine-dev"
    assert agent_for_token(load_agents(cfg.agents_path), tok) is not None


def test_manager_copies_the_agents_base_image(tmp_path):
    cfg = _cfg(tmp_path)
    mgr = Manager(cfg)
    from sandbox_mcp.registry import Agent

    a = Agent(agent_id="a1", token_sha256="x", workspace=str(tmp_path), image=str(tmp_path / "images" / "a1.ext4"), base="alpine-dev")
    assert mgr.base_path(a) == os.path.join(os.path.dirname(cfg.base_image), "alpine-dev.ext4")
    b = Agent(agent_id="b1", token_sha256="x", workspace=str(tmp_path))
    assert mgr.base_path(b) == cfg.base_image


# config idle_minutes


@pytest.mark.asyncio
async def test_config_changes_idle_minutes_and_shows_image(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    await _admin(sandbox_register, agent="a1", image="alpine-dev")
    out = await _as("a1", sandbox_config, idle_minutes=60)
    assert out["idle_minutes"] == 60 and "idle_minutes" in out["changed"]
    assert out["image"] == "alpine-dev"
    assert get_agent(load_agents(cfg.agents_path), "a1").idle_minutes == 60
    with pytest.raises(ToolError):
        await _as("a1", sandbox_config, idle_minutes=-5)


# idle stop


def test_reap_idle_stops_only_idle_vms(tmp_path):
    from sandbox_mcp.registry import Agent

    cfg = _cfg(tmp_path)
    mgr = Manager(cfg)
    stopped = []
    mgr.stop = lambda aid: stopped.append(aid)
    mgr.running = {"old": object(), "fresh": object(), "never": object()}
    now = 10_000.0
    mgr.last_used = {"old": now - 16 * 60, "fresh": now - 60, "never": now - 99 * 60}
    agents = [
        Agent(agent_id="old", token_sha256="x", workspace="/w", idle_minutes=15),
        Agent(agent_id="fresh", token_sha256="x", workspace="/w", idle_minutes=15),
        Agent(agent_id="never", token_sha256="x", workspace="/w", idle_minutes=0),
    ]
    mgr.busy = {"old": 1}
    assert mgr.reap_idle(agents, now=now) == []
    mgr.busy = {}
    assert mgr.reap_idle(agents, now=now) == ["old"]
    assert stopped == ["old"]


# audit


@pytest.mark.asyncio
async def test_admin_tools_are_audited_without_tokens(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    tok = (await _admin(sandbox_register, agent="a1", idle_minutes=20))["token"]
    tok2 = (await _admin(sandbox_new_token, agent="a1"))["token"]
    await _admin(sandbox_unregister, agent="a1")
    logs = _logs(cfg)
    for t in ("sandbox_register", "sandbox_new_token", "sandbox_unregister"):
        assert "tool=%s" % t in logs
    assert "agent=admin" in logs and "target=a1" in logs and "idle_minutes=20" in logs
    assert tok not in logs and tok2 not in logs


@pytest.mark.asyncio
async def test_custom_workspace_disabled_by_default_and_enforces_allowed_roots(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    allowed_root = tmp_path / "host_workspaces"
    agent_dir = allowed_root / "a1"
    other_dir = tmp_path / "outside"
    agent_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)

    # Disabled by default
    with pytest.raises(ToolError, match="disabled"):
        await _admin(sandbox_register, agent="a1", workspace=str(agent_dir))

    # Enable allowed root
    cfg.allowed_workspace_roots = [str(allowed_root)]
    # Root itself is rejected
    with pytest.raises(ToolError, match="outside allowed_workspace_roots"):
        await _admin(sandbox_register, agent="a1", workspace=str(allowed_root))
    # Outside root is rejected
    with pytest.raises(ToolError, match="outside allowed_workspace_roots"):
        await _admin(sandbox_register, agent="a1", workspace=str(other_dir))
    # Subdirectory inside root succeeds
    reg = await _admin(sandbox_register, agent="a1", workspace=str(agent_dir))
    assert reg["custom_workspace"] is True
    rec = get_agent(load_agents(cfg.agents_path), "a1")
    assert rec is not None and rec.workspace == os.path.realpath(str(agent_dir))

    # Toggle back to default server workspace and then back to custom
    mgr = FakeMgr()
    mgr.running.add("a1")
    build_app(cfg, mgr)
    off = await _admin(sandbox_set_workspace, agent="a1", workspace="")
    assert off["custom_workspace"] is False and off["stopped"] is True
    assert "a1" in mgr.stopped
    rec2 = get_agent(load_agents(cfg.agents_path), "a1")
    assert rec2 is not None and rec2.workspace == os.path.join(cfg.workspaces_dir, "a1")

    on = await _admin(sandbox_set_workspace, agent="a1", workspace=str(agent_dir))
    assert on["custom_workspace"] is True
    rec3 = get_agent(load_agents(cfg.agents_path), "a1")
    assert rec3 is not None and rec3.workspace == os.path.realpath(str(agent_dir))
