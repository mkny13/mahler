"""Run slots held for fixes and reviews that could launch (DESIGN D63, mahler#2328).

`schedule` runs before `ship`, so without a reservation new sorts and plan-checks
take every slot a waiting fix or review needs. Before dealing slots, `schedule`
asks here what `ship` could start this tick and leaves that much room (and that
platform slot) free. After `ship`, `backfill` hands back whatever it did not use.

Everything here up to `backfill` is read-only, from ledger evidence: no GitHub
calls, no leases, no holds. It may overestimate (the PR moved since the last
ship pass); `backfill` covers that within the same tick.
"""

from . import ci_blockers, host_pressure, launch_health, router, waits
from .ledger import CONDUCTOR, parse

# The roles that yield to a reservation. Builds keep their own gates.
YIELDING_ROLES = ("sort", "plan-check")


def _due_capacity_waits(led, project):
    """Waiting items whose capacity wait `ship` re-checks this tick: a fix or
    review that resumes and launches as soon as there is room for it."""
    out = []
    for item in led.items(project, ["waiting"]):
        record = waits.load(led, project, item["number"])
        if (not record or record.get("cause") != "capacity"
                or record.get("resume") != "verifying"
                or record.get("bound_at") != item["state_changed_at"]):
            continue
        if (record.get("wake") or {}).get("role") not in (None, "fix", "review"):
            continue
        next_at = parse(record.get("next_at"))
        if next_at and led.now() < next_at:
            continue
        out.append(item)
    return out


def _build_slot_taken(led, project, number, limit):
    """True when `limit` other items already hold project capacity, so a fix or
    review on `number` could not claim its lease."""
    others = ({r["number"] for r in led.active_runs() if r["project"] == project}
              | {i["number"] for i in led.items(project, ["working"])}) - {number}
    held = sum(1 for n in others
               if (lease := led.lease(project, n)) and lease["capacity"])
    return held >= limit


def _platform(ctx, project, item, role, route, busy):
    """The platform `ship` would start this fix or review on now, or None."""
    from . import review_fix, review_gate

    led, cfg = ctx.led, ctx.cfg
    pol = ctx.policy(project)
    route = dict(route)
    resume_key = route.pop("resume_key", None)
    if resume_key:
        source = review_fix._resume_source(
            ctx, project, item, item["branch"], resume_key, busy,
            route["size"], route["min_tier"])
        if source:
            return source["platform"]
    platform, _ = router.pick_for_project(
        cfg, led, pol, role, busy=busy, burst_lines=ctx.burst_lines,
        scorecard_rows=getattr(ctx, "scorecard_rows", None), item=item, **route)
    if not platform:
        # The stall rule (#1815) may spend a soft-quota platform on this item.
        platform, _, _ = review_gate._stall_soft_candidate(
            ctx, project, item, role, route.get("pin"), busy, route["size"],
            route["min_tier"], route.get("exclude", ()))
    return platform


def with_held(cfg, st, held):
    """The scheduler's occupancy `st` as a sort or plan-check must see it: each
    reserved platform slot already taken."""
    from . import tick

    view = {**st, "per_group": dict(st["per_group"]), "busy": set(st["busy"]),
            "tiers": list(st["tiers"])}
    for entry in held:
        pconf = cfg["platforms"][entry["platform"]]
        group = pconf.get("quota_group", entry["platform"])
        view["per_group"][group] = view["per_group"].get(group, 0) + 1
        if view["per_group"][group] >= pconf.get("max_runs", 1):
            view["busy"] |= {name for name, other in cfg["platforms"].items()
                             if other.get("quota_group", name) == group}
        view["tiers"].append(router.tier_of(pconf))
    view["busy"] |= tick.tier_budget_busy(cfg, view["tiers"])
    return view


def reservations(ctx, projects, st):
    """[{project, number, role, platform}]: the fix and review runs `ship`
    could start this tick, never more than the host cap has room for."""
    from . import ci_failures, review_fix, review_gate

    led, cfg = ctx.led, ctx.cfg
    free = host_pressure.effective_cap(cfg, led, ctx) - st["total"]
    held = []
    active = {(r["project"], r["number"]) for r in led.active_runs()}
    for p in projects:
        name = p["name"]
        if len(held) >= free:
            break
        try:
            if launch_health.blocked(led, name):
                continue
            items = led.items(name, ["verifying"]) + _due_capacity_waits(led, name)
            waiting = [("fix", item, route) for helper in (ci_failures, review_fix)
                       for item, route in helper.launchable(ctx, name, items)]
            waiting += [("review", item, route)
                        for item, route in review_gate.launchable(ctx, name, items)]
            limit = ctx.policy(name)["max_parallel"]
            mine = 0
            for role, item, route in waiting:
                n = item["number"]
                if len(held) >= free:
                    break
                if (name, n) in active or ci_blockers.pending(led, name, n):
                    continue
                lease = led.lease(name, n)
                if lease and not (lease["holder"] == CONDUCTOR
                                  or lease["holder"].endswith("/conductor")):
                    continue
                if _build_slot_taken(led, name, n, limit - mine):
                    continue
                busy = with_held(cfg, st, held)["busy"]
                if callable(route):
                    route = route(busy)
                platform = _platform(ctx, name, item, role, route, busy)
                if not platform:
                    continue
                held.append({"project": name, "number": n, "role": role,
                             "platform": platform})
                mine += 1
        except Exception as e:                  # noqa: BLE001 — one project must not stop the tick
            ctx.say(f"{name}: slot reservation failed — {e}")
    return held


def blocked_by(cfg, st, held, project, max_parallel, cap):
    """Why the slot count keeps a sort or plan-check of `project` waiting, or
    None. "slot": every unreserved slot is taken. "build_slot": the project's
    build slot is held by one of the reserved items, so its triage never takes
    the last unreserved slot."""
    taken = st["total"] + len(held)
    if taken >= cap:
        return "slot"
    if (taken >= cap - 1 and any(e["project"] == project for e in held)
            and st["in_flight"].get(project, 0) >= max_parallel):
        return "build_slot"
    return None


def backfill(ctx):
    """After `ship`: give the reserved slots it did not use to the sorts and
    plan-checks that waited for them, so no slot idles for a whole tick."""
    from . import tick

    pending, ctx.ship_reservation = ctx.ship_reservation, None
    if not pending or ctx.dry_run or ctx.led.paused():
        return False
    held, skipped, projects = pending
    running = {(r["project"], r["number"]) for r in ctx.led.active_runs()
               if r["role"] in ("fix", "review")}
    unused = sum(1 for e in held if (e["project"], e["number"]) not in running)
    if not unused:
        return False
    st = tick._init_schedule_state(ctx, projects)
    tick.schedule(ctx, projects, prepared=(st, skipped), limit=unused)
    started = {(r["project"], r["number"]) for r in ctx.led.active_runs()
               if r["role"] in YIELDING_ROLES}
    ctx.holds = [h for h in ctx.holds if not (
        h["kind"] == "ship_reserved" and (h["project"], h["number"]) in started)]
    return True
