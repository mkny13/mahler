"""Inspect and clear explicit platform holds.

Holds are distinct from real quota readings: ``finalize`` writes a ``hold``
pseudo-window, and an unmetered credit/quota failure may also write synthetic
100% 5h/weekly rows until the same retry time.  Clearing a hold must not erase
another platform's state or a metered platform's genuine usage.
"""

import json

from . import api_credits, router, model_availability


def _credit_state(led, platform):
    try:
        state = json.loads(led.get_kv(f"credit_state:{platform}") or "{}")
    except (TypeError, ValueError):
        state = {}
    return state if isinstance(state, dict) else {}


def inspect(cfg, led, platform):
    """Describe exactly what ``clear`` would remove for one platform."""
    if platform not in cfg.get("platforms", {}):
        raise ValueError(f"unknown platform {platform!r}")
    pconf = cfg["platforms"][platform]
    usage = led.usage(platform)
    hold = usage.get(router.HOLD)
    windows = [router.HOLD] if hold else []

    # The unmetered adapters have no genuine percentage reading: their 100%
    # rows are penalty-box rows written after an error.  For a metered adapter,
    # remove a 100% row only when it shares the explicit hold's retry time;
    # otherwise it is a real reading and must survive the manual unhold.
    for window in router.WINDOWS:
        row = usage.get(window)
        if not hold or not row or row["used_pct"] < 100:
            continue
        same_hold = bool(hold and row.get("resets_at") == hold.get("resets_at"))
        if not router.is_metered(led, platform, pconf) or same_hold:
            windows.append(window)

    pool = pconf.get("credit_pool")
    pool_hold = api_credits.active_hold(led, pool["group"]) if pool else None
    hold_reason = led.get_kv(f"hold_reason:{platform}")
    until = hold.get("resets_at") if hold else None
    if pool_hold:
        hold_reason = hold_reason or pool_hold.get("reason") or "no_credit"
        until = until or pool_hold.get("until")

    return {
        "model_block": model_availability.blocked(led, platform, pconf, migrate=False),
        "platform": platform,
        "windows": windows,
        "hold_reason": hold_reason,
        "credit_state": _credit_state(led, platform),
        "credit_pool_holds": pool_hold.get("kinds", []) if pool_hold else [],
        "until": until,
    }


def clear(cfg, led, platform, *, by):
    """Clear one platform's explicit hold and record who requested it."""
    found = inspect(cfg, led, platform)
    pconf = cfg["platforms"][platform]
    model_availability.blocked(led, platform, pconf)
    pool = pconf.get("credit_pool")
    with led._tx():
        led.clear_usage(platform, found["windows"])
        led.set_kv(f"hold_reason:{platform}", None)
        led.set_kv(f"credit_state:{platform}", "{}")
        cleared_pool = api_credits.clear_hold(led, pool["group"]) if pool else []
        led.event("hold_cleared", detail={
            "platform": platform,
            "windows": found["windows"],
            "credit_pool_holds": cleared_pool,
            "reason": found["hold_reason"],
            "by": by,
        })
    return found
