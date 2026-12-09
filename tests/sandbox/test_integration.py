from __future__ import annotations

import asyncio
import json
import os
import socket
import ssl
import subprocess
import threading
import time

import pytest
import uvicorn

from sandbox_mcp.config import Config
from sandbox_mcp.registry import get_agent, load_agents, register_agent
from sandbox_mcp.server import build_app
from sandbox_mcp.tls import uvicorn_ssl_args
from sandbox_mcp.vm import Manager

HERE = os.path.dirname(os.path.abspath(__file__))
WS_A = os.path.join(HERE, "workspaces", "agent-a")
WS_B = os.path.join(HERE, "workspaces", "agent-b")
LOG_DIR = os.path.join(HERE, "logs")
TLS_DIR = os.path.join(HERE, "tls")
_CERT: dict = {}


def _rfb(port: int) -> bytes:
    s = socket.create_connection(("127.0.0.1", port), 3)
    data = s.recv(12)
    s.close()
    return data


@pytest.fixture(scope="module")
def harness():
    os.makedirs(WS_A, exist_ok=True)
    os.makedirs(WS_B, exist_ok=True)
    os.makedirs(LOG_DIR, exist_ok=True)
    cfg = Config(
        listen_host="127.0.0.1",
        listen_port=8766,
        max_vms=2,
        total_ram_mb=2048,
        images_dir="/var/lib/sandbox-mcp/images",
        log_dir=LOG_DIR,
        run_dir="/run/sandbox-mcp-test",
        base_image="/var/lib/sandbox-mcp/base/alpine.ext4",
        kernel=os.environ.get("SBX_KERNEL", "/opt/sandbox-mcp/bin/vmlinux"),
        ch_bin=os.environ.get("SBX_CH_BIN", "/opt/sandbox-mcp/bin/cloud-hypervisor"),
        virtiofsd_bin=os.environ.get("SBX_VIRTIOFSD_BIN", "/opt/sandbox-mcp/bin/virtiofsd"),
        agents_path=os.path.join(HERE, "agents.toml"),
        config_path=os.path.join(HERE, "sandbox-mcp.toml"),
        tls_dir=TLS_DIR,
    )
    os.makedirs(cfg.images_dir, exist_ok=True)
    os.makedirs(cfg.run_dir, exist_ok=True)
    tok_a = register_agent(cfg.agents_path, "agent-a", WS_A, cfg.images_dir, ram_mb=768, vnc_port=5910, network=True)
    tok_b = register_agent(cfg.agents_path, "agent-b", WS_B, cfg.images_dir, ram_mb=768, vnc_port=5911, network=True)
    mgr = Manager(cfg)
    app = build_app(cfg, mgr)
    ssl_args, _ = uvicorn_ssl_args(cfg)
    _CERT["path"] = ssl_args["ssl_certfile"]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8766, log_level="warning", **ssl_args))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", 8766), 0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    yield {"cfg": cfg, "mgr": mgr, "tok_a": tok_a, "tok_b": tok_b}
    mgr.stop_all()
    server.should_exit = True


async def _call(token: str, tool: str, args: dict):
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    url = "https://127.0.0.1:8766/mcp"
    timeout = httpx.Timeout(180.0, connect=10.0)
    headers = {"Authorization": "Bearer %s" % token}
    verify = ssl.create_default_context(cafile=_CERT["path"])
    async with httpx.AsyncClient(headers=headers, timeout=timeout, verify=verify) as http:
        async with streamable_http_client(url, http_client=http) as streams:
            read, write = streams[0], streams[1]
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await session.call_tool(tool, args)


def _text(result) -> str:
    parts = []
    for c in result.content:
        t = getattr(c, "text", None)
        if t:
            parts.append(t)
        else:
            parts.append(str(c))
    return "\n".join(parts)


def _obj(result) -> dict:
    t = _text(result).strip()
    try:
        return json.loads(t)
    except Exception:
        return {"raw": t}


@pytest.mark.asyncio
async def test_01_start_status(harness):
    tok_a, tok_b = harness["tok_a"], harness["tok_b"]
    sa = _obj(await _call(tok_a, "sandbox_start", {}))
    assert sa.get("ok") and sa.get("running")
    sb = _obj(await _call(tok_b, "sandbox_start", {}))
    assert sb.get("ok") and sb.get("running")
    st_a = _obj(await _call(tok_a, "sandbox_status", {}))
    st_b = _obj(await _call(tok_b, "sandbox_status", {}))
    assert st_a.get("running") is True
    assert st_b.get("running") is True
    dump = subprocess.check_output(["iptables", "-S"], text=True)
    dump_nat = subprocess.check_output(["iptables", "-t", "nat", "-S"], text=True)
    lines = [ln for ln in (dump + dump_nat).splitlines() if "tapsbx" in ln]
    with open(os.path.join(LOG_DIR, "iptables.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


@pytest.mark.asyncio
async def test_02_exec(harness):
    ex = _obj(await _call(harness["tok_a"], "exec", {"cmd": "id; ls /workspace | wc -l"}))
    assert "agent" in (ex.get("stdout") or "")


@pytest.mark.asyncio
async def test_03_files(harness):
    wr = _obj(await _call(harness["tok_a"], "write_file", {"path": "from-a.txt", "content": "secret-a"}))
    assert wr.get("ok")
    rd = _obj(await _call(harness["tok_a"], "read_file", {"path": "from-a.txt"}))
    assert "secret-a" in (rd.get("content") or "")


@pytest.mark.asyncio
async def test_04_cross_agent_denial(harness):
    tok_a, tok_b = harness["tok_a"], harness["tok_b"]
    rd_b = _obj(await _call(tok_b, "read_file", {"path": "from-a.txt"}))
    assert "secret-a" not in json.dumps(rd_b)
    assert not os.path.isfile(os.path.join(WS_B, "from-a.txt"))
    assert os.path.isfile(os.path.join(WS_A, "from-a.txt"))
    await _call(tok_b, "sandbox_stop", {"agent_id": "agent-a"})
    st_a2 = _obj(await _call(tok_a, "sandbox_status", {}))
    assert st_a2.get("running") is True
    sb2 = _obj(await _call(tok_b, "sandbox_start", {}))
    assert sb2.get("ok") and sb2.get("running")


@pytest.mark.asyncio
async def test_05_timeout(harness):
    to = await _call(harness["tok_a"], "exec", {"cmd": "sleep 30", "timeout_s": 2})
    assert to.isError
    blob = _text(to).lower()
    assert "timed out" in blob or "timeout" in blob


@pytest.mark.asyncio
async def test_06_concurrent_exec(harness):
    tok_a, tok_b = harness["tok_a"], harness["tok_b"]

    async def sleep_a():
        return _obj(await _call(tok_a, "exec", {"cmd": "sleep 8", "timeout_s": 20}))

    async def echo_b():
        t0 = time.time()
        r = _obj(await _call(tok_b, "exec", {"cmd": "echo hi"}))
        return r, int((time.time() - t0) * 1000)

    ta = asyncio.create_task(sleep_a())
    await asyncio.sleep(0.4)
    rb, ms = await echo_b()
    sa = await ta
    with open(os.path.join(LOG_DIR, "f1_timing.txt"), "w", encoding="utf-8") as f:
        f.write("b_echo_ms=%s a_sleep_ok=%s b_stdout=%s\n" % (ms, sa.get("ok"), (rb.get("stdout") or "").strip()))
    assert "hi" in (rb.get("stdout") or "")
    assert ms < 2000, "B exec took %s ms while A slept" % ms


@pytest.mark.asyncio
async def test_07_net_isolation(harness):
    tok_a = harness["tok_a"]
    ping = _obj(await _call(tok_a, "exec", {"cmd": "ping -c 1 -W 1 172.16.11.2", "timeout_s": 8}))
    assert ping.get("exit_code") not in (0,)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("172.16.10.1", 19999))
    srv.listen(1)
    srv.settimeout(1)
    try:
        hit = _obj(
            await _call(
                tok_a,
                "exec",
                {
                    "cmd": "python3 -c 'import socket;s=socket.socket();s.settimeout(2);"
                    "print(\"HIT\" if s.connect_ex((\"172.16.10.1\",19999))==0 else \"BLOCKED\")'",
                    "timeout_s": 10,
                },
            )
        )
        assert "HIT" not in (hit.get("stdout") or "")
        assert "BLOCKED" in (hit.get("stdout") or "")
    finally:
        srv.close()

    web = _obj(
        await _call(
            tok_a,
            "exec",
            {"cmd": "curl -sI --max-time 8 https://example.com | head -n 1; echo CURL:$?", "timeout_s": 15},
        )
    )
    wout = (web.get("stdout") or "") + (web.get("stderr") or "")
    if "CURL:0" not in wout and "HTTP/" not in wout:
        pytest.skip("WSL has no internet: " + wout[:200])


def _has_image(result) -> bool:
    for c in result.content:
        if getattr(c, "data", None):
            return True
        t = str(getattr(c, "type", "") or "")
        if "image" in t.lower():
            return True
        mt = str(getattr(c, "mimeType", None) or getattr(c, "mime_type", None) or "")
        if "image" in mt.lower():
            return True
    return False


@pytest.mark.asyncio
async def test_08_browser(harness):
    tok_a = harness["tok_a"]
    br = _obj(await _call(tok_a, "browser_open", {"url": "data:text/html,<title>sbx</title><body>hello-sbx</body>"}))
    assert br.get("ok")
    sn = _obj(await _call(tok_a, "browser_snapshot", {}))
    blob = json.dumps(sn).lower()
    assert "sbx" in blob or "hello-sbx" in blob
    shot = await _call(tok_a, "screenshot", {})
    assert not shot.isError
    assert _has_image(shot)

    page = (
        "data:text/html,<body><input id=n><button id=go "
        "onclick=\"document.getElementById('out').textContent=document.getElementById('n').value\">"
        "go</button><div id=out></div></body>"
    )
    opened = _obj(await _call(tok_a, "browser_open", {"url": page}))
    assert opened.get("ok")
    typed = _obj(await _call(tok_a, "browser_type", {"selector": "#n", "text": "typed-xyz"}))
    assert typed.get("ok")
    clicked = _obj(await _call(tok_a, "browser_click", {"selector": "#go"}))
    assert clicked.get("ok")
    sn2 = _obj(await _call(tok_a, "browser_snapshot", {}))
    assert "typed-xyz" in json.dumps(sn2).lower()

    screens = os.path.join(WS_A, ".sbx", "screens")
    if os.path.isdir(screens):
        for name in os.listdir(screens):
            p = os.path.join(screens, name)
            if os.path.isfile(p):
                os.remove(p)
        os.rmdir(screens)
    os.makedirs(os.path.join(WS_A, ".sbx"), exist_ok=True)
    with open(screens, "w", encoding="utf-8") as f:
        f.write("not-a-dir")
    shot2 = await _call(tok_a, "screenshot", {})
    assert not shot2.isError
    assert _has_image(shot2)
    assert "could not save" in _text(shot2).lower() or "not a directory" in _text(shot2).lower() or ".sbx" in _text(shot2)

    bad = await _call(tok_a, "browser_click", {"selector": "#no-such-element"})
    assert bad.isError
    assert len(_text(bad)) > 0


def _png_bytes(result) -> bytes:
    import base64

    for c in result.content:
        data = getattr(c, "data", None)
        if not data:
            continue
        if isinstance(data, (bytes, bytearray)):
            raw = bytes(data)
        else:
            raw = base64.b64decode(data)
        if raw.startswith(b"\x89PNG"):
            return raw
        try:
            raw2 = base64.b64decode(raw)
            if raw2.startswith(b"\x89PNG"):
                return raw2
        except Exception:
            pass
        return raw
    return b""


@pytest.mark.asyncio
async def test_08b_large_screenshot_and_snapshot(harness):
    tok_a = harness["tok_a"]
    html = (
        "<!doctype html><title>bigshot</title>"
        "<body style='margin:0'><canvas id=c width=1280 height=800></canvas><script>"
        "var c=document.getElementById('c');var g=c.getContext('2d');"
        "var im=g.createImageData(1280,800);"
        "for(var i=0;i<im.data.length;i+=4){"
        "im.data[i]=Math.random()*255;im.data[i+1]=Math.random()*255;"
        "im.data[i+2]=Math.random()*255;im.data[i+3]=255;"
        "}"
        "g.putImageData(im,0,0);document.title='bigshot-ready';</script></body>"
    )
    wr = _obj(await _call(tok_a, "write_file", {"path": "bigshot.html", "content": html}))
    assert wr.get("ok")
    opened = await _call(tok_a, "browser_open", {"url": "data:text/html," + html})
    assert not opened.isError
    st = _obj(await _call(tok_a, "browser_snapshot", {}))
    assert "bigshot" in json.dumps(st).lower()
    shot = await _call(tok_a, "screenshot", {})
    assert not shot.isError
    assert _has_image(shot)
    png = _png_bytes(shot)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png) > 200 * 1024, "png was %s bytes" % len(png)

    html2 = (
        "<!doctype html><title>bigtext</title><body><div id=t></div><script>"
        "document.getElementById('t').textContent='x'.repeat(70000);"
        "</script></body>"
    )
    wr2 = _obj(await _call(tok_a, "write_file", {"path": "bigtext.html", "content": html2}))
    assert wr2.get("ok")
    opened2 = await _call(tok_a, "browser_open", {"url": "data:text/html," + html2})
    assert not opened2.isError
    sn = await _call(tok_a, "browser_snapshot", {})
    assert not sn.isError
    obj = _obj(sn)
    assert "raw" not in obj
    text = obj.get("text") or ""
    assert len(text) <= 8 * 1024
    assert len(text) > 100


@pytest.mark.asyncio
async def test_09_vnc(harness):
    assert _rfb(5910).startswith(b"RFB ")
    assert _rfb(5911).startswith(b"RFB ")


@pytest.mark.asyncio
async def test_10_stop_cleanup(harness):
    tok_a, tok_b = harness["tok_a"], harness["tok_b"]
    mgr = harness["mgr"]
    agents = load_agents(harness["cfg"].agents_path)
    metrics = {
        "a": mgr.status(get_agent(agents, "agent-a")),
        "b": mgr.status(get_agent(agents, "agent-b")),
    }
    with open(os.path.join(LOG_DIR, "metrics.txt"), "w", encoding="utf-8") as f:
        json.dump(metrics, f)
    await _call(tok_a, "sandbox_stop", {})
    await _call(tok_b, "sandbox_stop", {})
    time.sleep(1)
    assert "agent-a" not in mgr.running
    assert "agent-b" not in mgr.running
    out = subprocess.check_output(["ip", "-br", "link"], text=True)
    assert "tapsbx" not in out


@pytest.mark.asyncio
async def test_11_config_applies_on_next_start(harness):
    tok_a = harness["tok_a"]
    cur = _obj(await _call(tok_a, "sandbox_config", {}))
    assert cur.get("ok") and cur.get("changed") == []
    new_ram = 512 if cur["ram_mb"] != 512 else 640
    out = _obj(await _call(tok_a, "sandbox_config", {"vcpu": 1, "ram_mb": new_ram}))
    assert out.get("restart_needed") is False
    await _call(tok_a, "sandbox_start", {})
    st = _obj(await _call(tok_a, "sandbox_status", {}))
    assert st.get("running") is True
    assert st.get("vcpu") == 1 and st.get("ram_mb") == new_ram
    ex = _obj(await _call(tok_a, "exec", {"cmd": "nproc"}))
    assert (ex.get("stdout") or "").strip() == "1"
    bad = await _call(tok_a, "sandbox_config", {"vcpu": 999})
    assert bad.isError
    await _call(tok_a, "sandbox_stop", {})


def _status(token: str) -> int:
    import httpx

    verify = ssl.create_default_context(cafile=_CERT["path"])
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    hdr = {"Authorization": "Bearer %s" % token, "Accept": "application/json, text/event-stream"}
    return httpx.post("https://127.0.0.1:8766/mcp", json=body, headers=hdr, verify=verify, timeout=10).status_code


@pytest.mark.asyncio
async def test_12_admin_register_flow_over_https(harness):
    from sandbox_mcp.admin import new_admin_key

    cfg = harness["cfg"]
    mgr = harness["mgr"]
    for aid in list(mgr.running.keys()):
        mgr.stop(aid)
    admin = new_admin_key(cfg)
    ag = "agent-c"
    old = get_agent(load_agents(cfg.agents_path), ag)
    if old is not None:
        await _call(admin, "sandbox_unregister", {"agent": ag})

    imgs = _obj(await _call(admin, "sandbox_images", {}))
    assert "alpine" in imgs["images"]
    assert (await _call(harness["tok_a"], "sandbox_images", {})).isError

    reg = _obj(await _call(admin, "sandbox_register", {"agent": ag, "image": "alpine", "ram_mb": 512, "idle_minutes": 5}))
    tok = reg["token"]
    assert (await _call(admin, "sandbox_register", {"agent": ag})).isError
    assert (await _call(admin, "exec", {"cmd": "id"})).isError

    st = _obj(await _call(tok, "sandbox_start", {}))
    assert st.get("running") is True and st.get("ram_mb") == 512
    ex = _obj(await _call(tok, "exec", {"cmd": "echo hi > /workspace/c.txt && cat /workspace/c.txt"}))
    assert "hi" in (ex.get("stdout") or "")
    rec = get_agent(load_agents(cfg.agents_path), ag)
    assert os.path.isfile(os.path.join(rec.workspace, "c.txt"))

    tok2 = _obj(await _call(admin, "sandbox_new_token", {"agent": ag}))["token"]
    assert _status(tok) == 401
    assert _obj(await _call(tok2, "sandbox_status", {})).get("running") is True

    un = _obj(await _call(admin, "sandbox_unregister", {"agent": ag}))
    assert un["disk_deleted"] is True
    assert ag not in mgr.running
    assert not os.path.exists(rec.image)
    assert os.path.isfile(os.path.join(rec.workspace, "c.txt"))
    assert _status(tok2) == 401
