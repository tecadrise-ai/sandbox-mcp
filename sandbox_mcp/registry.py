from __future__ import annotations

import hashlib
import os
import re
import secrets
import threading
import tomllib
from dataclasses import dataclass, asdict

from sandbox_mcp.logutil import log


@dataclass
class Agent:
    agent_id: str
    token_sha256: str
    workspace: str
    image: str = ""
    vcpu: int = 2
    ram_mb: int = 1024
    vnc_port: int = 5910
    network: bool = False
    base: str = ""
    idle_minutes: int = 15
    workspace_ro: bool = False


def _dump_agents(agents: list[Agent]) -> str:
    parts = []
    for a in agents:
        parts.append("[[agents]]")
        parts.append('agent_id = %s' % _toml_str(a.agent_id))
        parts.append("token_sha256 = %s" % _toml_str(a.token_sha256))
        parts.append("workspace = %s" % _toml_str(a.workspace))
        parts.append("image = %s" % _toml_str(a.image))
        parts.append("vcpu = %s" % int(a.vcpu))
        parts.append("ram_mb = %s" % int(a.ram_mb))
        parts.append("vnc_port = %s" % int(a.vnc_port))
        parts.append("network = %s" % ("true" if a.network else "false"))
        parts.append("base = %s" % _toml_str(a.base))
        parts.append("idle_minutes = %s" % int(a.idle_minutes))
        parts.append("workspace_ro = %s" % ("true" if a.workspace_ro else "false"))
        parts.append("")
    return "\n".join(parts)


def _toml_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def load_agents(path: str) -> list[Agent]:
    if not os.path.isfile(path):
        return []
    with open(path, "rb") as f:
        data = tomllib.load(f)
    out = []
    for row in data.get("agents") or []:
        out.append(
            Agent(
                agent_id=str(row["agent_id"]),
                token_sha256=str(row["token_sha256"]).lower(),
                workspace=str(row["workspace"]),
                image=str(row.get("image") or ""),
                vcpu=int(row.get("vcpu") or 2),
                ram_mb=int(row.get("ram_mb") or 1024),
                vnc_port=int(row.get("vnc_port") or 5910),
                network=bool(row.get("network")),
                base=str(row.get("base") or ""),
                idle_minutes=int(row["idle_minutes"]) if "idle_minutes" in row else 15,
                workspace_ro=bool(row.get("workspace_ro")),
            )
        )
    return out


def save_agents(path: str, agents: list[Agent]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(_dump_agents(agents))
    os.replace(tmp, path)


_update_lock = threading.Lock()


def update_agent(path: str, agent_id: str, **changes) -> Agent:
    """Change settings for one agent and save agents.toml atomically."""
    allowed = {"vcpu", "ram_mb", "network", "idle_minutes", "base", "workspace", "workspace_ro"}
    bad = set(changes) - allowed
    if bad:
        raise ValueError("cannot change %s" % ", ".join(sorted(bad)))
    with _update_lock:
        agents = load_agents(path)
        rec = get_agent(agents, agent_id)
        if rec is None:
            raise ValueError("unknown agent")
        for k, v in changes.items():
            setattr(rec, k, v)
        save_agents(path, agents)
    return rec


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def agent_for_token(agents: list[Agent], token: str) -> Agent | None:
    h = hash_token(token)
    for a in agents:
        if a.token_sha256.lower() == h:
            return a
    return None


def get_agent(agents: list[Agent], agent_id: str) -> Agent | None:
    for a in agents:
        if a.agent_id == agent_id:
            return a
    return None


_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _writable_by_uid_1000(path: str) -> bool:
    try:
        st = os.stat(path)
    except OSError:
        return False
    mode = st.st_mode
    if st.st_uid == 1000 and mode & 0o200:
        return True
    if st.st_gid == 1000 and mode & 0o020:
        return True
    if mode & 0o002:
        return True
    return False


def register_agent(
    path: str,
    agent_id: str,
    workspace: str,
    images_dir: str,
    vcpu: int = 2,
    ram_mb: int = 1024,
    vnc_port: int = 5910,
    network: bool = False,
    image: str = "",
    base: str = "",
    idle_minutes: int = 15,
    workspace_ro: bool = False,
    replace: bool = True,
) -> str:
    if not _ID_RE.match(agent_id):
        raise ValueError("invalid agent_id")
    if not os.path.isdir(workspace):
        raise ValueError("workspace does not exist")
    if not _writable_by_uid_1000(workspace):
        log(
            "register",
            "DONE",
            "warning: workspace is not writable by uid 1000; screenshot copies under /workspace/.sbx/screens will fail (the PNG is still returned)",
        )
    with _update_lock:
        agents = load_agents(path)
        if not replace and get_agent(agents, agent_id) is not None:
            raise ValueError("already registered")
        token = secrets.token_urlsafe(32)
        rec = Agent(
        agent_id=agent_id,
        token_sha256=hash_token(token),
        workspace=os.path.abspath(workspace),
            image=image or os.path.join(images_dir, agent_id + ".ext4"),
            vcpu=vcpu,
            ram_mb=ram_mb,
            vnc_port=vnc_port,
            network=network,
            base=base,
            idle_minutes=idle_minutes,
            workspace_ro=bool(workspace_ro),
        )
        agents = [a for a in agents if a.agent_id != agent_id]
        agents.append(rec)
        save_agents(path, agents)
    log("register", "DONE", "agent_id=%s workspace=%s" % (agent_id, rec.workspace))
    return token


def valid_agent_id(agent_id: str) -> bool:
    return bool(_ID_RE.match(agent_id or ""))


def next_vnc_port(agents: list[Agent], start: int = 5910) -> int:
    used = {a.vnc_port for a in agents}
    port = start
    while port in used:
        port += 1
    return port


def new_token(path: str, agent_id: str) -> str:
    """Replace one agent's token; everything else (disk, workspace, settings) stays."""
    with _update_lock:
        agents = load_agents(path)
        rec = get_agent(agents, agent_id)
        if rec is None:
            raise ValueError("not registered")
        token = secrets.token_urlsafe(32)
        rec.token_sha256 = hash_token(token)
        save_agents(path, agents)
    log("register", "DONE", "new token agent_id=%s" % agent_id)
    return token


def remove_agent(path: str, agent_id: str) -> Agent:
    with _update_lock:
        agents = load_agents(path)
        rec = get_agent(agents, agent_id)
        if rec is None:
            raise ValueError("not registered")
        save_agents(path, [a for a in agents if a.agent_id != agent_id])
    log("register", "DONE", "removed agent_id=%s" % agent_id)
    return rec
