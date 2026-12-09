from __future__ import annotations

import asyncio
import json
import os
import time
from contextvars import ContextVar

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.utilities.types import Image

from sandbox_mcp.audit import audit
from sandbox_mcp.config import Config, load_config
from sandbox_mcp.limits import check_agent_settings, clamp_timeout
from sandbox_mcp.logutil import log
from sandbox_mcp.paths import resolve_in_workspace
from sandbox_mcp.registry import Agent, agent_for_token, load_agents, update_agent
from sandbox_mcp.vm import Manager

current_agent: ContextVar[str] = ContextVar("current_agent", default="")
_mgr: Manager | None = None
_cfg: Config | None = None
mcp = FastMCP("sandbox-mcp", stateless_http=True, json_response=True)


def get_mgr() -> Manager:
    assert _mgr is not None
    return _mgr


def get_cfg() -> Config:
    assert _cfg is not None
    return _cfg


def _agent() -> Agent:
    aid = current_agent.get()
    agents = load_agents(get_cfg().agents_path)
    for a in agents:
        if a.agent_id == aid:
            return a
    raise RuntimeError("unknown agent")


class StripAgentId:
    """Drop agent_id from MCP tool arguments so it is not in the schema and cannot steer tenancy."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        body = b""
        more = True
        while more:
            msg = await receive()
            body += msg.get("body") or b""
            more = bool(msg.get("more_body"))
        try:
            data = json.loads(body.decode("utf-8") or "null")
            if isinstance(data, dict):
                params = data.get("params")
                if isinstance(params, dict) and isinstance(params.get("arguments"), dict):
                    params["arguments"].pop("agent_id", None)
                    params["arguments"].pop("agentId", None)
                    body = json.dumps(data).encode("utf-8")
        except (ValueError, UnicodeDecodeError):
            pass

        async def new_receive():
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, new_receive, send)


class BearerAuth(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        hdr = request.headers.get("authorization") or ""
        token = ""
        if hdr.lower().startswith("bearer "):
            token = hdr[7:].strip()
        agents = load_agents(get_cfg().agents_path)
        rec = agent_for_token(agents, token) if token else None
        if rec is None:
            log("auth", "FAILED", "unknown or missing token path=%s" % request.url.path)
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        tok = current_agent.set(rec.agent_id)
        try:
            request.state.agent_id = rec.agent_id
            return await call_next(request)
        finally:
            current_agent.reset(tok)


async def _in_thread(fn, *args, **kwargs):
    return await asyncio.to_thread(fn, *args, **kwargs)


def _fail(msg: str) -> None:
    raise ToolError(msg)


def _helper_ok(resp: dict, timed_out_is_error: bool = False) -> dict:
    if not resp.get("ok"):
        _fail(str(resp.get("error") or "tool failed"))
    if timed_out_is_error and resp.get("timed_out"):
        _fail("exec timed out")
    return resp


@mcp.tool()
async def sandbox_start() -> dict:
    agent = _agent()
    t0 = time.time()
    try:
        out = await _in_thread(get_mgr().start, agent)
        audit(get_cfg().log_dir, agent.agent_id, "sandbox_start", {}, "ok", int((time.time() - t0) * 1000))
        return {"ok": True, **out}
    except ToolError:
        raise
    except Exception as e:
        audit(get_cfg().log_dir, agent.agent_id, "sandbox_start", {}, "error", int((time.time() - t0) * 1000))
        _fail(str(e))
        raise


@mcp.tool()
async def sandbox_stop() -> dict:
    agent = _agent()
    t0 = time.time()
    try:
        out = await _in_thread(get_mgr().stop, agent.agent_id)
        audit(get_cfg().log_dir, agent.agent_id, "sandbox_stop", {}, "ok", int((time.time() - t0) * 1000))
        return {"ok": True, **out}
    except ToolError:
        raise
    except Exception as e:
        audit(get_cfg().log_dir, agent.agent_id, "sandbox_stop", {}, "error", int((time.time() - t0) * 1000))
        _fail(str(e))
        raise


@mcp.tool()
async def sandbox_status() -> dict:
    agent = _agent()
    t0 = time.time()
    try:
        out = await _in_thread(get_mgr().status, agent)
        audit(get_cfg().log_dir, agent.agent_id, "sandbox_status", {}, "ok", int((time.time() - t0) * 1000))
        return {"ok": True, **out}
    except ToolError:
        raise
    except Exception as e:
        audit(get_cfg().log_dir, agent.agent_id, "sandbox_status", {}, "error", int((time.time() - t0) * 1000))
        _fail(str(e))
        raise


@mcp.tool()
async def sandbox_config(vcpu: int | None = None, ram_mb: int | None = None, network: bool | None = None) -> dict:
    """Read or change this agent's VM settings. Changes are saved and apply on the next sandbox_start."""
    agent = _agent()
    cfg = get_cfg()
    t0 = time.time()
    args = {"vcpu": vcpu, "ram_mb": ram_mb, "network": network}
    try:
        want = {
            "vcpu": agent.vcpu if vcpu is None else int(vcpu),
            "ram_mb": agent.ram_mb if ram_mb is None else int(ram_mb),
            "network": agent.network if network is None else bool(network),
        }
        err = check_agent_settings(want["vcpu"], want["ram_mb"], cfg.max_vcpu, min(cfg.max_ram_mb, cfg.total_ram_mb))
        if err:
            _fail(err)
        changed = [k for k in ("vcpu", "ram_mb", "network") if want[k] != getattr(agent, k)]
        if changed:
            agent = await _in_thread(update_agent, cfg.agents_path, agent.agent_id, **{k: want[k] for k in changed})
        running = bool((await _in_thread(get_mgr().status, agent)).get("running"))
        audit(cfg.log_dir, agent.agent_id, "sandbox_config", args, "ok", int((time.time() - t0) * 1000))
        log("sandbox_config", "DONE", "agent=%s changed=%s" % (agent.agent_id, ",".join(changed) or "none"))
        return {
            "ok": True,
            "vcpu": agent.vcpu,
            "ram_mb": agent.ram_mb,
            "network": "on" if agent.network else "off",
            "changed": changed,
            "restart_needed": bool(changed) and running,
        }
    except ToolError:
        audit(cfg.log_dir, agent.agent_id, "sandbox_config", args, "error", int((time.time() - t0) * 1000))
        raise
    except Exception as e:
        audit(cfg.log_dir, agent.agent_id, "sandbox_config", args, "error", int((time.time() - t0) * 1000))
        _fail(str(e))
        raise


@mcp.tool()
async def exec(cmd: str, timeout_s: int | None = None, cwd: str | None = None) -> dict:
    agent = _agent()
    cfg = get_cfg()
    to = clamp_timeout(timeout_s, cfg.exec_timeout_default_s, cfg.exec_timeout_max_s)
    t0 = time.time()
    args = {"cmd": cmd, "timeout_s": to, "cwd": cwd}

    def _do():
        return get_mgr().helper(
            agent.agent_id,
            {"id": "exec", "action": "exec", "cmd": cmd, "timeout_s": to, "cwd": cwd},
            timeout=to + 5,
        )

    try:
        resp = await _in_thread(_do)
        if not resp.get("ok") or resp.get("timed_out"):
            audit(cfg.log_dir, agent.agent_id, "exec", args, "error", int((time.time() - t0) * 1000))
            _helper_ok(resp, timed_out_is_error=True)
        audit(cfg.log_dir, agent.agent_id, "exec", args, "ok", int((time.time() - t0) * 1000))
        return resp
    except ToolError:
        raise
    except Exception as e:
        audit(cfg.log_dir, agent.agent_id, "exec", args, "error", int((time.time() - t0) * 1000))
        _fail(str(e))
        raise


@mcp.tool()
async def read_file(path: str) -> dict:
    agent = _agent()
    t0 = time.time()
    try:
        resolve_in_workspace(agent.workspace, path)

        def _do():
            return get_mgr().helper(
                agent.agent_id, {"id": "read", "action": "read_file", "path": path}, timeout=30
            )

        resp = await _in_thread(_do)
        if not resp.get("ok"):
            audit(get_cfg().log_dir, agent.agent_id, "read_file", {"path": path}, "error", int((time.time() - t0) * 1000))
            _helper_ok(resp)
        audit(get_cfg().log_dir, agent.agent_id, "read_file", {"path": path}, "ok", int((time.time() - t0) * 1000))
        return resp
    except ToolError:
        raise
    except Exception as e:
        audit(get_cfg().log_dir, agent.agent_id, "read_file", {"path": path}, "error", int((time.time() - t0) * 1000))
        _fail(str(e))
        raise


@mcp.tool()
async def write_file(path: str, content: str) -> dict:
    agent = _agent()
    t0 = time.time()
    try:
        resolve_in_workspace(agent.workspace, path)

        def _do():
            return get_mgr().helper(
                agent.agent_id,
                {"id": "write", "action": "write_file", "path": path, "content": content},
                timeout=30,
            )

        resp = await _in_thread(_do)
        if not resp.get("ok"):
            audit(
                get_cfg().log_dir,
                agent.agent_id,
                "write_file",
                {"path": path, "content": content},
                "error",
                int((time.time() - t0) * 1000),
            )
            _helper_ok(resp)
        audit(
            get_cfg().log_dir,
            agent.agent_id,
            "write_file",
            {"path": path, "content": content},
            "ok",
            int((time.time() - t0) * 1000),
        )
        return resp
    except ToolError:
        raise
    except Exception as e:
        audit(get_cfg().log_dir, agent.agent_id, "write_file", {"path": path}, "error", int((time.time() - t0) * 1000))
        _fail(str(e))
        raise


async def _browser(agent: Agent, browser_action: str, extra: dict) -> dict:
    t0 = time.time()
    req = {"id": "br", "action": "browser", "browser_action": browser_action, **extra}

    def _do():
        return get_mgr().helper(agent.agent_id, req, timeout=60)

    try:
        resp = await _in_thread(_do)
        if not resp.get("ok"):
            audit(
                get_cfg().log_dir,
                agent.agent_id,
                "browser_" + browser_action,
                extra,
                "error",
                int((time.time() - t0) * 1000),
            )
            _helper_ok(resp)
        audit(
            get_cfg().log_dir,
            agent.agent_id,
            "browser_" + browser_action,
            extra,
            "ok",
            int((time.time() - t0) * 1000),
        )
        return resp
    except ToolError:
        raise
    except Exception as e:
        audit(get_cfg().log_dir, agent.agent_id, "browser_" + browser_action, extra, "error", int((time.time() - t0) * 1000))
        _fail(str(e))
        raise


@mcp.tool()
async def browser_open(url: str) -> dict:
    return await _browser(_agent(), "open", {"url": url})


@mcp.tool()
async def browser_click(selector: str) -> dict:
    return await _browser(_agent(), "click", {"selector": selector})


@mcp.tool()
async def browser_type(selector: str, text: str) -> dict:
    return await _browser(_agent(), "type", {"selector": selector, "text": text})


@mcp.tool()
async def browser_snapshot() -> dict:
    return await _browser(_agent(), "snapshot", {})


@mcp.tool()
async def screenshot():
    resp = await _browser(_agent(), "screenshot", {})
    b64 = resp.pop("png_b64", None)
    if not b64:
        _fail("screenshot returned no image")
    import base64

    png = base64.b64decode(b64)
    notes = []
    saved = resp.get("path") or ""
    if saved:
        notes.append("saved %s" % saved)
    warn = resp.get("warning") or ""
    if warn:
        notes.append(warn)
    return [Image(data=png, format="png"), " ".join(notes)] if notes else Image(data=png, format="png")


def build_app(cfg: Config | None = None, mgr: Manager | None = None):
    global _cfg, _mgr
    _cfg = cfg or load_config()
    _mgr = mgr or Manager(_cfg)
    os.makedirs(_cfg.log_dir, exist_ok=True)
    os.makedirs(_cfg.run_dir, exist_ok=True)
    app = mcp.streamable_http_app()
    app.add_middleware(BearerAuth)
    return StripAgentId(app)
