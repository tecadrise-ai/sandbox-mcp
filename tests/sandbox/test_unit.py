from __future__ import annotations

import hashlib
import os

import pytest
from starlette.testclient import TestClient

from sandbox_mcp.config import Config
from sandbox_mcp.limits import can_start, clamp_timeout
from sandbox_mcp.paths import resolve_in_workspace
from sandbox_mcp.registry import Agent, register_agent, load_agents, agent_for_token
from mcp.server.fastmcp.exceptions import ToolError

from sandbox_mcp.server import build_app, current_agent, sandbox_stop, sandbox_start, write_file, exec as sandbox_exec, mcp


def test_token_hash_mapping(tmp_path):
    agents_path = str(tmp_path / "agents.toml")
    ws = tmp_path / "ws"
    ws.mkdir()
    tok = register_agent(agents_path, "a1", str(ws), str(tmp_path / "images"), vnc_port=5910)
    agents = load_agents(agents_path)
    rec = agent_for_token(agents, tok)
    assert rec is not None
    assert rec.agent_id == "a1"
    assert rec.token_sha256 == hashlib.sha256(tok.encode()).hexdigest()
    assert tok not in open(agents_path, encoding="utf-8").read()
    assert agent_for_token(agents, "nope") is None


def test_unknown_token_401(tmp_path):
    cfg = _cfg(tmp_path)
    app = build_app(cfg, FakeMgr())
    c = TestClient(app)
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401
    r2 = c.post("/mcp", headers={"Authorization": "Bearer dead"}, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r2.status_code == 401


def test_tool_schema_has_no_agent_id():
    for t in mcp._tool_manager.list_tools():
        raw = t.model_dump() if hasattr(t, "model_dump") else t.__dict__
        blob = str(raw)
        assert "agent_id" not in blob
        params = getattr(t, "parameters", None) or getattr(t, "inputSchema", None) or {}
        props = (params.get("properties") if isinstance(params, dict) else None) or {}
        assert "agent_id" not in props
        assert "agentId" not in props


@pytest.mark.asyncio
async def test_agent_id_argument_ignored(tmp_path):
    cfg = _cfg(tmp_path)
    mgr = FakeMgr()
    build_app(cfg, mgr)
    tok = current_agent.set("agent-a")
    try:
        out = await sandbox_stop()
        assert out["ok"] is True
        assert mgr.stopped == ["agent-a"]
        out2 = await sandbox_start()
        assert out2["ok"] is True
        assert mgr.started == ["agent-a"]
    finally:
        current_agent.reset(tok)


@pytest.mark.asyncio
async def test_write_file_escape_via_tool(tmp_path):
    cfg = _cfg(tmp_path)
    build_app(cfg, FakeMgr())
    tok = current_agent.set("agent-a")
    try:
        with pytest.raises(ToolError, match="escape"):
            await write_file(path="../secret.txt", content="x")
    finally:
        current_agent.reset(tok)


@pytest.mark.asyncio
async def test_exec_vm_not_running_is_tool_error(tmp_path):
    cfg = _cfg(tmp_path)
    mgr = FakeMgr()
    mgr.helper = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("VM is not running"))
    build_app(cfg, mgr)
    tok = current_agent.set("agent-a")
    try:
        with pytest.raises(ToolError, match="not running"):
            await sandbox_exec(cmd="echo x")
    finally:
        current_agent.reset(tok)


def test_register_warns_workspace_not_writable_by_uid_1000(tmp_path, capsys):
    ws = tmp_path / "locked"
    ws.mkdir()
    os.chmod(ws, 0o500)
    register_agent(str(tmp_path / "agents.toml"), "a1", str(ws), str(tmp_path / "images"), vnc_port=5910)
    err = capsys.readouterr().err
    assert "uid 1000" in err
    assert "writable" in err.lower()


def test_path_escape_rejected(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "ok.txt").write_text("x")
    outside = tmp_path / "secret.txt"
    outside.write_text("no")
    resolve_in_workspace(str(ws), "ok.txt")
    resolve_in_workspace(str(ws), "/workspace/ok.txt")
    with pytest.raises(ValueError):
        resolve_in_workspace(str(ws), "../secret.txt")
    with pytest.raises(ValueError):
        resolve_in_workspace(str(ws), "/etc/passwd")
    link = ws / "outlink"
    link.symlink_to(outside)
    with pytest.raises(ValueError):
        resolve_in_workspace(str(ws), "outlink")


def test_timeout_clamp():
    assert clamp_timeout(None, 60, 300) == 60
    assert clamp_timeout(9999, 60, 300) == 300
    assert clamp_timeout(0, 60, 300) == 1
    assert clamp_timeout(12, 60, 300) == 12


def test_max_vms_and_ram_refusal():
    assert can_start(2, 0, 768, 2, 4096) == "max_vms reached (2)"
    assert can_start(1, 1536, 768, 4, 2048).startswith("total_ram_mb exceeded")
    assert can_start(1, 768, 768, 4, 2048) is None


def test_start_idempotent_when_already_running_does_not_deadlock(tmp_path):
    from sandbox_mcp.vm import Manager, Runtime

    cfg = _cfg(tmp_path)
    mgr = Manager(cfg)
    agent = Agent(
        agent_id="agent-a",
        token_sha256="x",
        workspace=str(tmp_path / "ws"),
        image=str(tmp_path / "images" / "agent-a.ext4"),
        vcpu=2,
        ram_mb=1024,
        network=True,
        vnc_port=5910,
        idle_minutes=15,
    )
    mgr.running[agent.agent_id] = Runtime(
        agent_id=agent.agent_id,
        pid=os.getpid(),
        vfs_pid=0,
        slot=0,
        cid=3,
        started=0.0,
        vcpu=2,
        ram_mb=1024,
        vnc_port=5910,
        network=True,
        vsock="",
        run_dir="",
    )
    # Calling start() on an already-running VM must return status without self-deadlocking mgr.lock.
    out = mgr.start(agent)
    assert out["running"] is True
    assert out["agent_id"] == "agent-a"


class FakeMgr:
    def __init__(self):
        self.stopped = []
        self.started = []

    def start(self, agent: Agent):
        self.started.append(agent.agent_id)
        return {"running": True, "agent_id": agent.agent_id}

    def stop(self, aid: str):
        self.stopped.append(aid)
        return {"running": False, "agent_id": aid}

    def status(self, agent: Agent):
        return {"running": True, "agent_id": agent.agent_id}

    def helper(self, aid, req, timeout):
        return {"ok": True, "agent": aid}


def _cfg(tmp_path) -> Config:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    agents = tmp_path / "agents.toml"
    cfg = Config(
        listen_host="127.0.0.1",
        listen_port=8766,
        max_vms=2,
        total_ram_mb=2048,
        images_dir=str(tmp_path / "images"),
        log_dir=str(tmp_path / "log"),
        run_dir=str(tmp_path / "run"),
        agents_path=str(agents),
        config_path=str(tmp_path / "sandbox-mcp.toml"),
    )
    os.makedirs(cfg.log_dir, exist_ok=True)
    tok = register_agent(str(agents), "agent-a", str(ws), cfg.images_dir, vnc_port=5910)
    (tmp_path / "token-a").write_text(tok)
    return cfg
