from __future__ import annotations

import os
from datetime import date

from sandbox_mcp.logutil import stamp


def _summarize(tool: str, args: dict) -> str:
    parts = []
    if "cmd" in args and args["cmd"] is not None:
        cmd = str(args["cmd"])[:200]
        parts.append("cmd=%s" % cmd)
    for k in ("path", "cwd", "url", "selector"):
        if args.get(k):
            parts.append("%s=%s" % (k, str(args[k])[:200]))
    if args.get("agent"):
        parts.append("target=%s" % str(args["agent"])[:64])
    if args.get("image"):
        parts.append("image=%s" % str(args["image"])[:64])
    for k in ("vcpu", "ram_mb", "network", "idle_minutes"):
        if args.get(k) is not None:
            parts.append("%s=%s" % (k, args[k]))
    if "text" in args:
        parts.append("text_len=%s" % len(str(args.get("text") or "")))
    if "content" in args:
        parts.append("content_len=%s" % len(str(args.get("content") or "")))
    return " ".join(parts) or tool


def audit(log_dir: str, agent_id: str, tool: str, args: dict, result: str, duration_ms: int) -> None:
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir, "audit-%s.log" % date.today().isoformat())
    line = "[%s | %s | %s]: agent=%s tool=%s %s result=%s duration_ms=%s\n" % (
        stamp(),
        tool,
        "DONE" if result == "ok" else "FAILED",
        agent_id,
        tool,
        _summarize(tool, args),
        result,
        duration_ms,
    )
    with open(path, "a", encoding="utf-8") as f:
        f.write(line)
