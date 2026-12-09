from __future__ import annotations

import datetime
import hashlib
import ipaddress
import os

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from sandbox_mcp.config import Config
from sandbox_mcp.logutil import log

TLS_MODES = ("auto", "off")
CERT_NAME = "cert.pem"
KEY_NAME = "key.pem"
_LOOPBACK = ("127.0.0.1", "::1", "localhost")
_WILDCARD = ("0.0.0.0", "::", "")
_VALID_DAYS = 3650


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_bind(cfg: Config) -> None:
    """Refuse an unknown TLS mode, and plain HTTP on anything but loopback."""
    if cfg.tls not in TLS_MODES:
        raise ValueError("tls must be one of %s, got %r" % (", ".join(TLS_MODES), cfg.tls))
    if cfg.tls == "off" and not _is_loopback(cfg.listen_host):
        raise ValueError("tls = \"off\" is only allowed when listen_host is loopback, got %r" % cfg.listen_host)


def tls_dir(cfg: Config) -> str:
    if cfg.tls_dir:
        return cfg.tls_dir
    base = os.path.dirname(os.path.abspath(cfg.config_path)) if cfg.config_path else ""
    return os.path.join(base or os.environ.get("SANDBOX_MCP_HOME", "/opt/sandbox-mcp"), "tls")


def cert_hosts(cfg: Config) -> list[str]:
    hosts = list(_LOOPBACK)
    if cfg.listen_host not in _WILDCARD and cfg.listen_host not in hosts:
        hosts.append(cfg.listen_host)
    for h in cfg.tls_hosts:
        if h not in hosts:
            hosts.append(h)
    return hosts


def _fingerprint_der(der: bytes) -> str:
    h = hashlib.sha256(der).hexdigest().upper()
    return "sha256:" + ":".join(h[i : i + 2] for i in range(0, 64, 2))


def fingerprint(cert_path: str) -> str:
    with open(cert_path, "rb") as f:
        cert = x509.load_pem_x509_certificate(f.read())
    return _fingerprint_der(cert.public_bytes(serialization.Encoding.DER))


def _san_names(cert: x509.Certificate) -> set[str]:
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return set()
    return set(san.get_values_for_type(x509.DNSName)) | {str(i) for i in san.get_values_for_type(x509.IPAddress)}


def _covers(cert_path: str, hosts: list[str]) -> bool:
    with open(cert_path, "rb") as f:
        cert = x509.load_pem_x509_certificate(f.read())
    names = _san_names(cert)
    for h in hosts:
        try:
            h = str(ipaddress.ip_address(h))
        except ValueError:
            pass
        if h not in names:
            return False
    return cert.not_valid_after_utc > datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=30)


def _san_entry(host: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        return x509.DNSName(host)


def _generate(cert_path: str, key_path: str, hosts: list[str]) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "sandbox-mcp")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=_VALID_DAYS))
        .add_extension(x509.SubjectAlternativeName([_san_entry(h) for h in hosts]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True,
                crl_sign=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    key_bytes = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    fd = os.open(key_path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key_bytes)
    os.chmod(key_path + ".tmp", 0o600)
    with open(cert_path + ".tmp", "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    os.replace(key_path + ".tmp", key_path)
    os.replace(cert_path + ".tmp", cert_path)


def ensure_cert(directory: str, hosts: list[str]) -> tuple[str, str, str]:
    """Create a self-signed cert on first use and reuse it afterwards.

    A new cert (and fingerprint) is made only when files are missing, a host is
    not covered, or the cert expires within 30 days.
    """
    os.makedirs(directory, mode=0o700, exist_ok=True)
    cert_path = os.path.join(directory, CERT_NAME)
    key_path = os.path.join(directory, KEY_NAME)
    if os.path.isfile(cert_path) and os.path.isfile(key_path) and _covers(cert_path, hosts):
        log("tls", "DONE", "reusing cert hosts=%s" % ",".join(hosts))
    else:
        log("tls", "START", "generating cert hosts=%s" % ",".join(hosts))
        _generate(cert_path, key_path, hosts)
        log("tls", "DONE", "new cert, clients must re-pin the fingerprint")
    return cert_path, key_path, fingerprint(cert_path)


def uvicorn_ssl_args(cfg: Config) -> tuple[dict, str]:
    """Return uvicorn ssl kwargs and the cert fingerprint ({} and "" when tls is off)."""
    check_bind(cfg)
    if cfg.tls == "off":
        return {}, ""
    cert, key, fp = ensure_cert(tls_dir(cfg), cert_hosts(cfg))
    return {"ssl_certfile": cert, "ssl_keyfile": key}, fp


def main() -> int:
    from sandbox_mcp.config import load_config

    cfg = load_config()
    _, fp = uvicorn_ssl_args(cfg)
    print(fp or "tls is off")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
