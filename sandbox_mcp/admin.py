from __future__ import annotations

import argparse
import hmac
import os
import re
import secrets

from sandbox_mcp.config import Config, config_dir, load_config
from sandbox_mcp.logutil import log
from sandbox_mcp.registry import hash_token

ADMIN_KEY_FILE = "admin_key.sha256"
_IMAGE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def admin_key_path(cfg: Config) -> str:
    if cfg.admin_key_path:
        return cfg.admin_key_path
    base = os.path.dirname(os.path.abspath(cfg.config_path)) if cfg.config_path else config_dir()
    return os.path.join(base, ADMIN_KEY_FILE)


def _write_hash(path: str, digest: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(digest + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def new_admin_key(cfg: Config) -> str:
    """Make a new admin key, store only its sha256, and return the key (shown once)."""
    key = secrets.token_urlsafe(32)
    _write_hash(admin_key_path(cfg), hash_token(key))
    log("admin", "DONE", "new admin key stored as sha256 in %s" % admin_key_path(cfg))
    return key


def ensure_admin_key(cfg: Config) -> str | None:
    """Create the admin key on first use. Returns the key only when it was just made."""
    if os.path.isfile(admin_key_path(cfg)):
        return None
    return new_admin_key(cfg)


def is_admin_token(cfg: Config, token: str) -> bool:
    if not token:
        return False
    try:
        with open(admin_key_path(cfg), encoding="utf-8") as f:
            stored = f.read().strip().lower()
    except OSError:
        return False
    if not stored:
        return False
    return hmac.compare_digest(stored, hash_token(token))


def base_dir(cfg: Config) -> str:
    return os.path.dirname(os.path.abspath(cfg.base_image))


def default_image(cfg: Config) -> str:
    return os.path.splitext(os.path.basename(cfg.base_image))[0]


def list_images(cfg: Config) -> list[str]:
    try:
        names = os.listdir(base_dir(cfg))
    except OSError:
        return []
    out = []
    for n in names:
        stem, ext = os.path.splitext(n)
        if ext == ".ext4" and _IMAGE_RE.match(stem) and os.path.isfile(os.path.join(base_dir(cfg), n)):
            out.append(stem)
    return sorted(out)


def image_file(cfg: Config, name: str) -> str:
    """Path of a base image by name; raises ValueError for unknown names."""
    if name not in list_images(cfg):
        raise ValueError("unknown image %r, available: %s" % (name, ", ".join(list_images(cfg)) or "none"))
    return os.path.join(base_dir(cfg), name + ".ext4")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m sandbox_mcp.admin", description="Create or replace the sandbox-mcp admin key.")
    p.add_argument("command", choices=["init", "new-key"], help="init: create only if none exists; new-key: replace it")
    p.add_argument("--config", default=None)
    args = p.parse_args(argv)
    cfg = load_config(args.config)
    key = new_admin_key(cfg) if args.command == "new-key" else ensure_admin_key(cfg)
    if key is None:
        print("admin key already set (only its hash is stored). Use 'new-key' to replace it.")
        return 0
    print("Admin key (shown once, paste it into TecAdRiseBot Settings > Connectors > Sandbox MCP):")
    print(key)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
