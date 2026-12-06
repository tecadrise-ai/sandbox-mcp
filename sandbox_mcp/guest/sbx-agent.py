#!/usr/bin/env python3
"""Guest helper: virtio-vsock JSON-lines on port 5000. stdlib only."""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback

PORT = 5000
VNC_VSOCK_PORT = 5900
VNC_TCP = ("127.0.0.1", 5900)
STREAM_CAP = 64 * 1024
FILE_CAP = 1 * 1024 * 1024
WORKSPACE = "/workspace"
BROWSER_JS = "/usr/local/bin/sbx-browser.js"
NODE_PATH = "/usr/local/lib/node_modules:/usr/lib/node_modules"


def log(step: str, st: str, msg: str) -> None:
    now = time.time()
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
    ms = int((now % 1) * 1000)
    sys.stdout.write("[%s.%03d | %s | %s]: %s\n" % (ts, ms, step, st, msg))
    sys.stdout.flush()


def _safe_workspace_path(path: str) -> str:
    if not path:
        raise ValueError("empty path")
    ws = os.path.realpath(WORKSPACE)
    if not path.startswith("/"):
        cand = os.path.join(ws, path)
    else:
        cand = path
    real = os.path.realpath(cand)
    if real != ws and not real.startswith(ws + os.sep):
        raise ValueError("path escapes workspace")
    # reject symlink last component pointing out even if realpath is inside
    # (realpath already resolved; extra check on each component)
    probe = cand if path.startswith("/") else os.path.join(WORKSPACE, path)
    acc = "/"
    parts = probe.split("/")
    for p in parts:
        if not p:
            continue
        acc = os.path.join(acc, p)
        if os.path.islink(acc):
            target = os.path.realpath(acc)
            if target != ws and not target.startswith(ws + os.sep):
                raise ValueError("symlink escapes workspace")
    return real


def _clip(data: bytes, cap: int) -> tuple[str, bool]:
    truncated = len(data) > cap
    if truncated:
        data = data[:cap]
    try:
        text = data.decode("utf-8", errors="replace")
    except Exception:
        text = data.decode("latin-1", errors="replace")
    return text, truncated


def handle_exec(req: dict) -> dict:
    cmd = req.get("cmd") or ""
    timeout_s = int(req.get("timeout_s") or 60)
    cwd = req.get("cwd") or WORKSPACE
    if cwd != WORKSPACE:
        cwd = _safe_workspace_path(cwd)
    if not os.path.isdir(cwd):
        cwd = WORKSPACE
    timeout_s = max(1, min(timeout_s, 300))
    t0 = time.time()
    env = os.environ.copy()
    env["HOME"] = "/home/agent"
    env["DISPLAY"] = ":0"
    env["NODE_PATH"] = NODE_PATH
    # run as agent in its own process group so timeout can kill the tree
    inner = "cd %s && %s" % (_sh_quote(cwd), cmd)
    proc = subprocess.Popen(
        ["su", "-s", "/bin/sh", "agent", "-c", inner],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        preexec_fn=os.setsid,
        env=env,
    )
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        out, err = proc.communicate()
    stdout, t1 = _clip(out or b"", STREAM_CAP)
    stderr, t2 = _clip(err or b"", STREAM_CAP)
    return {
        "exit_code": -1 if timed_out else int(proc.returncode if proc.returncode is not None else -1),
        "stdout": stdout,
        "stderr": stderr,
        "truncated": bool(t1 or t2),
        "timed_out": timed_out,
        "duration_ms": int((time.time() - t0) * 1000),
    }


def _sh_quote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def handle_read(req: dict) -> dict:
    path = _safe_workspace_path(req.get("path") or "")
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    size = os.path.getsize(path)
    truncated = size > FILE_CAP
    with open(path, "rb") as f:
        data = f.read(FILE_CAP)
    text, _ = _clip(data, FILE_CAP)
    return {"content": text, "truncated": truncated, "bytes": len(data)}


def handle_write(req: dict) -> dict:
    path = _safe_workspace_path(req.get("path") or "")
    content = req.get("content")
    if content is None:
        raise ValueError("missing content")
    if not isinstance(content, str):
        content = str(content)
    raw = content.encode("utf-8")
    truncated = len(raw) > FILE_CAP
    if truncated:
        raw = raw[:FILE_CAP]
    parent = os.path.dirname(path) or WORKSPACE
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    with open(path, "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chown(path, 1000, 1000)
    except OSError:
        pass
    return {"bytes": len(raw), "truncated": truncated}


def handle_browser(req: dict) -> dict:
    payload = json.dumps(req)
    env = os.environ.copy()
    env["HOME"] = "/home/agent"
    env["DISPLAY"] = ":0"
    env["NODE_PATH"] = NODE_PATH
    p = subprocess.run(
        ["su", "-s", "/bin/sh", "agent", "-c", "node %s" % _sh_quote(BROWSER_JS)],
        input=payload.encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=int(req.get("timeout_s") or 45),
        env=env,
    )
    out = (p.stdout or b"").decode("utf-8", errors="replace").strip()
    err = (p.stderr or b"").decode("utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError(err or out or "browser script failed")
    if not out:
        raise RuntimeError(err or "empty browser result")
    # last JSON line
    line = out.splitlines()[-1]
    return json.loads(line)


HANDLERS = {
    "ping": lambda _r: {"pong": True},
    "exec": handle_exec,
    "read_file": handle_read,
    "write_file": handle_write,
    "browser": handle_browser,
}


def handle_one(req: dict) -> dict:
    action = req.get("action")
    fn = HANDLERS.get(action)
    if not fn:
        return {"id": req.get("id"), "ok": False, "error": "unknown action %s" % action}
    try:
        result = fn(req)
        out = {"id": req.get("id"), "ok": True}
        out.update(result)
        return out
    except Exception as e:
        return {"id": req.get("id"), "ok": False, "error": str(e)}


def _recv_line(conn: socket.socket, limit: int = FILE_CAP + 4096) -> bytes:
    buf = b""
    while b"\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            break
        buf += chunk
        if len(buf) > limit:
            raise ValueError("request too large")
    if b"\n" in buf:
        line, _rest = buf.split(b"\n", 1)
        return line
    return buf


def serve_client(conn: socket.socket) -> None:
    try:
        raw = _recv_line(conn)
        if not raw:
            return
        req = json.loads(raw.decode("utf-8"))
        resp = handle_one(req)
        conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
    except Exception:
        try:
            conn.sendall(
                (json.dumps({"ok": False, "error": traceback.format_exc().splitlines()[-1]}) + "\n").encode()
            )
        except OSError:
            pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def splice(a: socket.socket, b: socket.socket) -> None:
    def one(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    t = threading.Thread(target=one, args=(b, a), daemon=True)
    t.start()
    one(a, b)
    t.join(timeout=1)


def vnc_proxy_loop() -> None:
    ls = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ls.bind((socket.VMADDR_CID_ANY, VNC_VSOCK_PORT))
    ls.listen(8)
    while True:
        conn, _addr = ls.accept()
        threading.Thread(target=_vnc_one, args=(conn,), daemon=True).start()


def _vnc_one(conn: socket.socket) -> None:
    try:
        tcp = socket.create_connection(VNC_TCP, timeout=5)
    except OSError:
        conn.close()
        return
    splice(conn, tcp)
    try:
        tcp.close()
    except OSError:
        pass
    try:
        conn.close()
    except OSError:
        pass


def main() -> None:
    if not hasattr(socket, "AF_VSOCK"):
        log("helper", "FAILED", "AF_VSOCK missing")
        sys.exit(1)
    threading.Thread(target=vnc_proxy_loop, daemon=True).start()
    ls = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ls.bind((socket.VMADDR_CID_ANY, PORT))
    ls.listen(16)
    log("helper", "DONE", "helper-ready vsock:%d" % PORT)
    print("helper-ready", flush=True)
    while True:
        conn, _addr = ls.accept()
        threading.Thread(target=serve_client, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
