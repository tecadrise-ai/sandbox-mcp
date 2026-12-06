from __future__ import annotations

import os

GUEST_ROOT = "/workspace"


def guest_to_rel(path: str) -> str:
    path = str(path).replace("\\", "/")
    if path == GUEST_ROOT:
        return "."
    if path.startswith(GUEST_ROOT + "/"):
        return path[len(GUEST_ROOT) + 1 :]
    return path


def resolve_in_workspace(workspace: str, path: str) -> str:
    """Resolve a guest path inside the host workspace. Reject .., abs outside, symlink out."""
    if path is None or str(path) == "":
        raise ValueError("empty path")
    path = guest_to_rel(str(path))
    if os.path.isabs(path):
        raise ValueError("path escapes workspace")
    ws = os.path.realpath(workspace)
    if not os.path.isdir(ws):
        raise ValueError("workspace missing")
    prefix = ws if ws.endswith(os.sep) else ws + os.sep
    rel_parts = path.replace("\\", "/").split("/")
    cur = ws
    for p in rel_parts:
        if p in ("", "."):
            continue
        if p == "..":
            raise ValueError("path escapes workspace")
        nxt = os.path.join(cur, p)
        if os.path.islink(nxt):
            target = os.path.realpath(nxt)
            if target != ws and not target.startswith(prefix):
                raise ValueError("symlink escapes workspace")
        cur = nxt
    real = os.path.realpath(os.path.join(ws, path))
    if real != ws and not real.startswith(prefix):
        raise ValueError("path escapes workspace")
    return real
