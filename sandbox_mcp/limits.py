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


MIN_RAM_MB = 256


def check_agent_settings(vcpu: int, ram_mb: int, max_vcpu: int, max_ram_mb: int) -> str | None:
    """Return error message if per-agent VM settings are out of range, else None."""
    if vcpu < 1 or vcpu > max_vcpu:
        return "vcpu must be 1..%s (got %s)" % (max_vcpu, vcpu)
    if ram_mb < MIN_RAM_MB or ram_mb > max_ram_mb:
        return "ram_mb must be %s..%s (got %s)" % (MIN_RAM_MB, max_ram_mb, ram_mb)
    return None


def can_start(running_count: int, running_ram_mb: int, new_ram_mb: int, max_vms: int, total_ram_mb: int) -> str | None:
    """Return error message if start is refused, else None."""
    if running_count >= max_vms:
        return "max_vms reached (%s)" % max_vms
    if running_ram_mb + new_ram_mb > total_ram_mb:
        return "total_ram_mb exceeded (%s + %s > %s)" % (running_ram_mb, new_ram_mb, total_ram_mb)
    return None


MAX_IDLE_MINUTES = 1440


def check_idle_minutes(minutes: int) -> str | None:
    """0 means never stop on idle."""
    if minutes < 0 or minutes > MAX_IDLE_MINUTES:
        return "idle_minutes must be 0..%s (got %s, 0 = never)" % (MAX_IDLE_MINUTES, minutes)
    return None
