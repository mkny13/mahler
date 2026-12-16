"""Host-wide launch back-off, independent of platform quota and health."""

import json
import os


def state(led):
    try:
        value = json.loads(led.get_kv("host_pressure") or "{}")
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def effective_cap(cfg, led, ctx=None):
    total = cfg.get("concurrency", {}).get("total", 2)
    if total < 1:
        return total
    saved = getattr(ctx, "_host_pressure", None) if ctx is not None else None
    value = (saved if saved is not None else state(led)).get("effective_cap", total)
    return max(1, min(total, value if type(value) is int else total))


def evaluate(ctx, volume_probe_seconds=0, volume_failed=False):
    cfg, led = ctx.cfg, ctx.led
    total = cfg["concurrency"]["total"]
    previous = state(led)
    current = effective_cap(cfg, led)
    host = cfg.get("host", {})
    max_load = host.get("max_load") or 2 * (os.cpu_count() or 1)
    load5 = os.getloadavg()[1]
    raw_tick = led.get_kv("last_tick_seconds")
    try:
        prev_tick = float(raw_tick) if raw_tick is not None else None
    except (TypeError, ValueError):
        prev_tick = None
    budget = cfg.get("tick", {}).get("max_minutes", 10) * 60
    measured = {"load5": load5, "max_load": max_load,
                "prev_tick_seconds": prev_tick, "tick_budget_seconds": budget,
                "volume_probe_seconds": volume_probe_seconds,
                "volume_failed": volume_failed}
    reasons = []
    if load5 > max_load:
        reasons.append("load")
    if prev_tick is not None and prev_tick > budget:
        reasons.append("tick")
    if volume_failed or volume_probe_seconds > host.get("volume_slow_seconds", 2.0):
        reasons.append("volume")
    cap = max(1, current // 2) if reasons else min(total, current + 1)
    engaged = bool(reasons) or cap < total
    result = {"effective_cap": cap, "engaged": engaged,
              "reasons": reasons, "measured": measured}
    ctx._host_pressure = result
    if not ctx.dry_run:
        led.set_kv("host_pressure", json.dumps(result))
        if engaged != bool(previous.get("engaged")):
            title = "Mahler host pressure back-off engaged" if engaged else "Mahler host pressure back-off cleared"
            ctx.ping(title, f"Launch cap {cap}/{total}; {measured}")
    return result
