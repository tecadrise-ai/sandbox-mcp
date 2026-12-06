from __future__ import annotations


def clamp_timeout(requested, default_s: int, max_s: int) -> int:
    if requested is None:
        v = default_s
    else:
        v = int(requested)
    if v < 1:
        v = 1
    if v > max_s:
        v = max_s
    return v


def can_start(running_count: int, running_ram_mb: int, new_ram_mb: int, max_vms: int, total_ram_mb: int) -> str | None:
    """Return error message if start is refused, else None."""
    if running_count >= max_vms:
        return "max_vms reached (%s)" % max_vms
    if running_ram_mb + new_ram_mb > total_ram_mb:
        return "total_ram_mb exceeded (%s + %s > %s)" % (running_ram_mb, new_ram_mb, total_ram_mb)
    return None
