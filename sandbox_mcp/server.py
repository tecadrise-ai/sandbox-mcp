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

from sandbox_mcp.admin import default_image, image_file, is_admin_token, list_images
from sandbox_mcp.audit import audit
from sandbox_mcp.config import Config, load_config
from sandbox_mcp.limits import MAX_IDLE_MINUTES, MIN_RAM_MB, check_agent_settings, check_idle_minutes, clamp_timeout
from sandbox_mcp.logutil import log
from sandbox_mcp.paths import resolve_in_workspace, validate_custom_workspace
from sandbox_mcp.registry import (
    Agent,
    agent_for_token,
    get_agent,
    load_agents,
    new_token,
    next_vnc_port,
    register_agent,
    remove_agent,
    update_agent,
    valid_agent_id,
)
from sandbox_mcp.vm import Manager

current_agent: ContextVar[str] = ContextVar("current_agent", default="")
current_admin: ContextVar[bool] = ContextVar("current_admin", default=False)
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
    if current_admin.get():
        raise ToolError("this tool needs an agent token, not the admin key")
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
        if is_admin_token(get_cfg(), token):
            tok = current_admin.set(True)
            try:
                request.state.agent_id = "admin"
                return await call_next(request)
            finally:
                current_admin.reset(tok)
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
async def sandbox_config(
    vcpu: int | None = None,
    ram_mb: int | None = None,
    network: bool | None = None,
    idle_minutes: int | None = None,
) -> dict:
    """Read or change this agent's VM settings. Changes are saved and apply on the next sandbox_start.

    idle_minutes: stop the VM after this many minutes without tool calls (0 = never).
    """
    agent = _agent()
    cfg = get_cfg()
    t0 = time.time()
    args = {"vcpu": vcpu, "ram_mb": ram_mb, "network": network, "idle_minutes": idle_minutes}
    try:
        want = {
            "vcpu": agent.vcpu if vcpu is None else int(vcpu),
            "ram_mb": agent.ram_mb if ram_mb is None else int(ram_mb),
            "network": agent.network if network is None else bool(network),
            "idle_minutes": agent.idle_minutes if idle_minutes is None else int(idle_minutes),
        }
        err = check_agent_settings(want["vcpu"], want["ram_mb"], cfg.max_vcpu, min(cfg.max_ram_mb, cfg.total_ram_mb))
        err = err or check_idle_minutes(want["idle_minutes"])
        if err:
            _fail(err)
        changed = [k for k in ("vcpu", "ram_mb", "network", "idle_minutes") if want[k] != getattr(agent, k)]
        if changed:
            agent = await _in_thread(update_agent, cfg.agents_path, agent.agent_id, **{k: want[k] for k in changed})
        running = bool((await _in_thread(get_mgr().status, agent)).get("running"))
        audit(cfg.log_dir, agent.agent_id, "sandbox_config", args, "ok", int((time.time() - t0) * 1000))
        log("sandbox_config", "DONE", "agent=%s changed=%s" % (agent.agent_id, ",".join(changed) or "none"))
        default_ws = os.path.realpath(os.path.join(cfg.workspaces_dir, agent.agent_id))
        custom_ws = os.path.realpath(agent.workspace) != default_ws
        return {
            "ok": True,
            "vcpu": agent.vcpu,
            "ram_mb": agent.ram_mb,
            "network": "on" if agent.network else "off",
            "idle_minutes": agent.idle_minutes,
            "image": agent.base or default_image(cfg),
            "custom_workspace": custom_ws,
            "workspace_ro": bool(agent.workspace_ro),
            "changed": changed,
            "restart_needed": bool([k for k in changed if k != "idle_minutes"]) and running,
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
        if agent.workspace_ro:
            _fail("workspace is mounted read-only")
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


# Admin tools: callable only with the admin key (Settings > Connectors > Sandbox MCP in the app).


def _require_admin() -> None:
    if not current_admin.get():
        raise ToolError("admin key required for this tool")


def _limits() -> dict:
    cfg = get_cfg()
    return {
        "vcpu": [1, cfg.max_vcpu],
        "ram_mb": [MIN_RAM_MB, min(cfg.max_ram_mb, cfg.total_ram_mb)],
        "idle_minutes": [0, MAX_IDLE_MINUTES],
    }


async def _admin_call(tool: str, args: dict, fn):
    """Run an admin tool body with audit lines; tokens are never part of args."""
    _require_admin()
    cfg = get_cfg()
    t0 = time.time()
    try:
        out = await fn()
        audit(cfg.log_dir, "admin", tool, args, "ok", int((time.time() - t0) * 1000))
        log(tool, "DONE", "target=%s" % args.get("agent", "-"))
        return out
    except ToolError as e:
        audit(cfg.log_dir, "admin", tool, args, "error", int((time.time() - t0) * 1000))
        log(tool, "FAILED", "target=%s %s" % (args.get("agent", "-"), e))
        raise
    except Exception as e:
        audit(cfg.log_dir, "admin", tool, args, "error", int((time.time() - t0) * 1000))
        log(tool, "FAILED", "target=%s %s" % (args.get("agent", "-"), e))
        raise ToolError(str(e))


def _known(agent: str) -> Agent:
    rec = get_agent(load_agents(get_cfg().agents_path), agent)
    if rec is None:
        raise ToolError("not registered: %s" % agent)
    return rec


def _delete_disk(rec: Agent) -> bool:
    path = get_mgr().disk_path(rec) if hasattr(get_mgr(), "disk_path") else rec.image
    if path and os.path.isfile(path):
        os.remove(path)
        return True
    return False


@mcp.tool()
async def sandbox_images() -> dict:
    """List the VM base images on this server and the allowed setting ranges. Admin key only."""

    async def body():
        cfg = get_cfg()
        return {"ok": True, "images": list_images(cfg), "default": default_image(cfg), "limits": _limits()}

    return await _admin_call("sandbox_images", {}, body)


@mcp.tool()
async def sandbox_register(
    agent: str,
    image: str = "",
    vcpu: int = 2,
    ram_mb: int = 1024,
    network: bool = False,
    idle_minutes: int = 15,
    workspace: str = "",
    workspace_ro: bool = False,
) -> dict:
    """Register an agent and return its token (shown once). Admin key only.

    The server makes the agent's workspace folder itself unless workspace is given (must be inside allowed_workspace_roots).
    The VM disk is copied from the image on first start.
    """
    args = {
        "agent": agent,
        "image": image,
        "vcpu": vcpu,
        "ram_mb": ram_mb,
        "network": network,
        "idle_minutes": idle_minutes,
        "workspace": workspace,
    }

    async def body():
        cfg = get_cfg()
        if not valid_agent_id(agent):
            raise ToolError("agent must match [A-Za-z0-9._-]{1,64}")
        name = image or default_image(cfg)
        try:
            image_file(cfg, name)
        except ValueError as e:
            raise ToolError(str(e))
        lim = _limits()
        err = check_agent_settings(int(vcpu), int(ram_mb), lim["vcpu"][1], lim["ram_mb"][1])
        err = err or check_idle_minutes(int(idle_minutes))
        if err:
            raise ToolError(err)
        agents = load_agents(cfg.agents_path)
        if get_agent(agents, agent) is not None:
            raise ToolError("already registered: use sandbox_new_token to get a new token")
        if str(workspace or "").strip():
            try:
                ws = validate_custom_workspace(workspace, cfg.allowed_workspace_roots)
            except ValueError as e:
                raise ToolError(str(e))
        else:
            ws = os.path.join(cfg.workspaces_dir, agent)
            os.makedirs(ws, exist_ok=True)
            try:
                os.chown(ws, 1000, 1000)
            except OSError:
                pass
        try:
            token = await _in_thread(
                register_agent,
                cfg.agents_path,
                agent,
                ws,
                cfg.images_dir,
                vcpu=int(vcpu),
                ram_mb=int(ram_mb),
                vnc_port=next_vnc_port(agents),
                network=bool(network),
                base=name,
                idle_minutes=int(idle_minutes),
                workspace_ro=bool(workspace_ro) if str(workspace or "").strip() else False,
                replace=False,
            )
        except ValueError as e:
            raise ToolError(str(e))
        return {
            "ok": True,
            "agent": agent,
            "token": token,
            "image": name,
            "vcpu": int(vcpu),
            "ram_mb": int(ram_mb),
            "network": "on" if network else "off",
            "idle_minutes": int(idle_minutes),
            "custom_workspace": bool(str(workspace or "").strip()),
            "workspace_ro": bool(workspace_ro) if str(workspace or "").strip() else False,
        }

    return await _admin_call("sandbox_register", args, body)


@mcp.tool()
async def sandbox_new_token(agent: str) -> dict:
    """Give a registered agent a new token; the old one stops working. Disk, files and settings stay. Admin key only."""

    async def body():
        _known(agent)
        try:
            token = await _in_thread(new_token, get_cfg().agents_path, agent)
        except ValueError as e:
            raise ToolError("%s: %s" % (e, agent))
        return {"ok": True, "agent": agent, "token": token}

    return await _admin_call("sandbox_new_token", {"agent": agent}, body)


@mcp.tool()
async def sandbox_unregister(agent: str) -> dict:
    """Stop the agent's VM, delete its entry and its VM disk. Workspace files are kept. Admin key only."""

    async def body():
        rec = _known(agent)
        await _in_thread(get_mgr().stop, agent)
        deleted = await _in_thread(_delete_disk, rec)
        await _in_thread(remove_agent, get_cfg().agents_path, agent)
        return {"ok": True, "agent": agent, "disk_deleted": deleted}

    return await _admin_call("sandbox_unregister", {"agent": agent}, body)


@mcp.tool()
async def sandbox_reset_image(agent: str, image: str) -> dict:
    """Stop the VM, delete its disk and switch it to another base image. Installed software is lost;
    workspace files are kept. The token stays. Admin key only."""

    async def body():
        rec = _known(agent)
        try:
            image_file(get_cfg(), image)
        except ValueError as e:
            raise ToolError(str(e))
        await _in_thread(get_mgr().stop, agent)
        deleted = await _in_thread(_delete_disk, rec)
        await _in_thread(update_agent, get_cfg().agents_path, agent, base=image)
        return {"ok": True, "agent": agent, "image": image, "disk_deleted": deleted}

    return await _admin_call("sandbox_reset_image", {"agent": agent, "image": image}, body)


@mcp.tool()
async def sandbox_set_workspace(agent: str, workspace: str = "", read_only: bool = False) -> dict:
    """Switch an agent's /workspace mount between its default server folder (workspace="") and an allowed host folder.
    When read_only=True on a custom workspace, /workspace is mounted read-only. Stops the VM if running. Admin key only."""

    async def body():
        rec = _known(agent)
        cfg = get_cfg()
        custom = bool(str(workspace or "").strip())
        ro = bool(read_only) if custom else False
        if custom:
            try:
                ws = validate_custom_workspace(workspace, cfg.allowed_workspace_roots)
            except ValueError as e:
                raise ToolError(str(e))
        else:
            ws = os.path.join(cfg.workspaces_dir, agent)
            os.makedirs(ws, exist_ok=True)
            try:
                os.chown(ws, 1000, 1000)
            except OSError:
                pass
        was_running = bool((await _in_thread(get_mgr().status, rec)).get("running"))
        if was_running:
            await _in_thread(get_mgr().stop, agent)
        await _in_thread(update_agent, cfg.agents_path, agent, workspace=ws, workspace_ro=ro)
        return {"ok": True, "agent": agent, "custom_workspace": custom, "workspace_ro": ro, "stopped": was_running}

    return await _admin_call(
        "sandbox_set_workspace", {"agent": agent, "workspace": workspace, "read_only": bool(read_only)}, body
    )


def build_app(cfg: Config | None = None, mgr: Manager | None = None):
    global _cfg, _mgr
    _cfg = cfg or load_config()
    _mgr = mgr or Manager(_cfg)
    os.makedirs(_cfg.log_dir, exist_ok=True)
    os.makedirs(_cfg.run_dir, exist_ok=True)
    app = mcp.streamable_http_app()
    app.add_middleware(BearerAuth)
    return StripAgentId(app)
