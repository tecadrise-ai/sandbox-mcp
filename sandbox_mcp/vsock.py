from __future__ import annotations

import json
import os
import socket
import time


def _read_connect_reply(sock: socket.socket) -> bytes:
    """Consume optional 'OK <port>\\n' from Cloud Hypervisor; keep leftover bytes."""
    sock.settimeout(1.5)
    buf = b""
    try:
        while b"\n" not in buf and len(buf) < 80:
            b1 = sock.recv(1)
            if not b1:
                break
            buf += b1
    except socket.timeout:
        return buf
    if buf.startswith(b"OK "):
        return b""
    return buf


def connect_vsock(uds_path: str, port: int, timeout: float = 5.0) -> tuple[socket.socket, bytes]:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect(uds_path)
    sock.sendall(("CONNECT %s\n" % port).encode("ascii"))
    leftover = _read_connect_reply(sock)
    sock.settimeout(timeout)
    return sock, leftover


def call_helper(uds_path: str, req: dict, timeout: float = 60.0) -> dict:
    sock, leftover = connect_vsock(uds_path, 5000, timeout=min(timeout, 30.0))
    try:
        sock.settimeout(timeout)
        sock.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        buf = leftover
        while b"\n" not in buf:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > 8 * 1024 * 1024:
                raise RuntimeError("helper response too large")
        if b"\n" not in buf:
            raise RuntimeError("helper closed without response")
        line = buf.split(b"\n", 1)[0]
        return json.loads(line.decode("utf-8"))
    finally:
        try:
            sock.close()
        except OSError:
            pass


def wait_helper(uds_path: str, timeout_s: float = 45.0) -> float:
    t0 = time.time()
    last = ""
    while time.time() - t0 < timeout_s:
        if not os.path.exists(uds_path):
            time.sleep(0.2)
            continue
        try:
            resp = call_helper(uds_path, {"id": "ping", "action": "ping"}, timeout=3.0)
            if resp.get("ok") and resp.get("pong"):
                return time.time() - t0
            last = str(resp)
        except Exception as e:
            last = str(e)
            time.sleep(0.3)
    raise TimeoutError("helper not ready: %s" % last)

