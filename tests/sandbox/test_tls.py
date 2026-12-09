from __future__ import annotations

import os
import socket
import ssl
import stat
import threading
import time

import httpx
import pytest
import uvicorn
from cryptography import x509

from sandbox_mcp.config import Config
from sandbox_mcp.server import build_app
from sandbox_mcp.tls import check_bind, ensure_cert, fingerprint, uvicorn_ssl_args


class FakeMgr:
    def stop_all(self):
        pass


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _cfg(tmp_path, **kw) -> Config:
    base = dict(
        log_dir=str(tmp_path / "log"),
        run_dir=str(tmp_path / "run"),
        agents_path=str(tmp_path / "agents.toml"),
        config_path=str(tmp_path / "sandbox-mcp.toml"),
        tls_dir=str(tmp_path / "tls"),
    )
    base.update(kw)
    return Config(**base)


def test_tls_is_on_by_default():
    assert Config().tls == "auto"


def test_ensure_cert_creates_cert_and_private_key(tmp_path):
    cert, key, fp = ensure_cert(str(tmp_path / "tls"), ["127.0.0.1", "localhost"])
    assert os.path.isfile(cert) and os.path.isfile(key)
    assert stat.S_IMODE(os.stat(key).st_mode) == 0o600
    assert fp.startswith("sha256:") and len(fp.split(":")) == 33


def test_ensure_cert_reuses_existing_cert(tmp_path):
    d = str(tmp_path / "tls")
    _, _, fp1 = ensure_cert(d, ["127.0.0.1"])
    _, _, fp2 = ensure_cert(d, ["127.0.0.1"])
    assert fp1 == fp2


def test_cert_san_covers_requested_hosts(tmp_path):
    cert, _, _ = ensure_cert(str(tmp_path / "tls"), ["127.0.0.1", "localhost", "sbx.example.org"])
    with open(cert, "rb") as f:
        c = x509.load_pem_x509_certificate(f.read())
    san = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    names = set(san.get_values_for_type(x509.DNSName)) | {str(i) for i in san.get_values_for_type(x509.IPAddress)}
    assert {"127.0.0.1", "localhost", "sbx.example.org"} <= names


def test_fingerprint_matches_file(tmp_path):
    cert, _, fp = ensure_cert(str(tmp_path / "tls"), ["127.0.0.1"])
    assert fingerprint(cert) == fp


def test_tls_off_allowed_only_on_loopback(tmp_path):
    check_bind(_cfg(tmp_path, tls="off", listen_host="127.0.0.1"))
    check_bind(_cfg(tmp_path, tls="off", listen_host="::1"))
    with pytest.raises(ValueError):
        check_bind(_cfg(tmp_path, tls="off", listen_host="0.0.0.0"))
    with pytest.raises(ValueError):
        check_bind(_cfg(tmp_path, tls="off", listen_host="10.0.0.5"))
    check_bind(_cfg(tmp_path, tls="auto", listen_host="0.0.0.0"))


def test_unknown_tls_mode_rejected(tmp_path):
    with pytest.raises(ValueError):
        check_bind(_cfg(tmp_path, tls="maybe"))


@pytest.fixture
def https_server(tmp_path):
    # lifespan off: the shared MCP session manager can only start once per process,
    # and these tests stop at auth (401) and the TLS handshake.
    port = _free_port()
    cfg = _cfg(tmp_path, listen_port=port)
    ssl_args, fp = uvicorn_ssl_args(cfg)
    app = build_app(cfg, FakeMgr())
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off", **ssl_args))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield {"port": port, "cert": ssl_args["ssl_certfile"], "fp": fp}
    server.should_exit = True
    t.join(5)


def test_https_with_pinned_cert_works(https_server):
    url = "https://127.0.0.1:%d/mcp" % https_server["port"]
    r = httpx.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, verify=ssl.create_default_context(cafile=https_server["cert"]))
    assert r.status_code == 401


def test_https_rejected_without_trusting_cert(https_server):
    url = "https://127.0.0.1:%d/mcp" % https_server["port"]
    with pytest.raises(httpx.ConnectError):
        httpx.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})


def test_plain_http_is_refused(https_server):
    url = "http://127.0.0.1:%d/mcp" % https_server["port"]
    with pytest.raises(httpx.TransportError):
        httpx.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, timeout=3)


def test_served_cert_matches_fingerprint(https_server):
    pem = ssl.get_server_certificate(("127.0.0.1", https_server["port"]))
    der = ssl.PEM_cert_to_DER_cert(pem)
    import hashlib

    hexd = hashlib.sha256(der).hexdigest().upper()
    assert https_server["fp"] == "sha256:" + ":".join(hexd[i : i + 2] for i in range(0, 64, 2))
