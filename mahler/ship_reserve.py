"""Run slots held for fixes and reviews that could launch (DESIGN D63, mahler#2328).

`schedule` runs before `ship`, so without a reservation new sorts and plan-checks
take every slot a waiting fix or review needs. Before dealing slots, `schedule`
asks here what `ship` could start this tick and leaves that much room (and that
platform slot) free. After `ship`, `backfill` hands back whatever it did not use.

Everything here up to `backfill` is read-only, from ledger evidence: no GitHub
calls, no leases, no holds. It may overestimate (the PR moved since the last
ship pass); `backfill` covers that within the same tick.
"""

import json
from datetime import datetime, timezone

from . import ci_blockers, host_pressure, launch_health, router, waits
from .ledger import CONDUCTOR, parse, row_get

# The roles that yield to a reservation. Builds keep their own gates.
YIELDING_ROLES = ("sort", "plan-check")


def _due_capacity_waits(ctx, project):
    """Waiting items whose capacity wait `ship` re-checks this tick: a fix or
    review that resumes and launches as soon as there is room for it."""
    led = ctx.led
    out = []
    for item in led.items(project, ["waiting"]):
        if waits.capacity_wait_due(ctx, project, item):
            out.append(item)
    return out


def candidate_age(ctx, project, item, role):
    """First timestamp of this item's current fix/review capacity wait."""
    led, number = ctx.led, item["number"]
    record = waits.load(led, project, number)
    if (record and record.get("cause") == "capacity"
            and record.get("resume") == "verifying"
            and record.get("bound_at") == item["state_changed_at"]
            and (record.get("wake") or {}).get("role") in (None, role)):
        since = parse(record.get("since"))
        if since:
            return since
    key = f"{'review-wait' if role == 'review' else 'reviewfix-status'}:{project}#{number}"
    try:
        status = json.loads(led.get_kv(key) or "{}")
    except ValueError:
        status = {}
    if (status.get("role") == role
            and status.get("state") in ("capacity_wait", "capacity_wait_expired")):
        at = parse(status.get("at"))
        if at:
            return at
    return parse(item["state_changed_at"]) or datetime.min.replace(tzinfo=timezone.utc)


def order_candidates(ctx, candidates):
    """Apply shipping priority rules, then durable wait age, deterministically."""
    cfg, led = ctx.cfg, ctx.led
    preference = cfg.get("scheduling", {}).get("priority_projects", ["mahler"])
    boost = led.priority_boost()
    boosted = boost["project"] if boost else None

    def key(candidate):
        project, item, role = candidate[:3]
        name = project["name"]
        project_index = preference.index(name) if name in preference else len(preference)
        rank = row_get(item, "queue_rank")
        return (
            name != boosted,
            1 if project.get("background") else 0,
            rank is None, rank if rank is not None else 0,
            row_get(item, "priority", 2),
            {"fix": 0, "review": 1}.get(role, 2),
            project_index,
            candidate_age(ctx, name, item, role),
            name, item["number"],
        )

    return sorted(candidates, key=key)


def attempt_candidates(ctx, projects):
    """All verifying items in the same global order used for reservations."""
    from . import ci_failures, review_fix, review_gate

    candidates = []
    for project in projects:
        name = project["name"]
        try:
            items = ctx.led.items(name, ["verifying"])
            roles = {}
            helpers = ((ci_failures, "fix"), (review_fix, "fix"),
                       (review_gate, "review"))
            for helper, role in helpers:
                for item, _route in helper.launchable(ctx, name, items):
                    roles.setdefault(item["number"], role)
            candidates.extend((project, item, roles.get(item["number"], "other"))
                              for item in items)
        except Exception as exc:  # noqa: BLE001 — one project must not stop shipping
            ctx.say(f"{name}: shipping queue preparation failed — {exc}")
    return order_candidates(ctx, candidates)


def router_busy(ctx):
    from .tick import busy_platforms
    return busy_platforms(ctx.cfg, ctx.led.active_runs())


def capacity_wait_state(ctx, project, item, role):
    """Local, network-free state for a capacity wait: ready, occupied or blocked."""
    from . import ci_failures, review_fix, review_gate

    led, cfg = ctx.led, ctx.cfg
    if role == "review":
        launchable = review_gate.launchable(ctx, project, [item])
    else:
        launchable = (ci_failures.launchable(ctx, project, [item])
                      + review_fix.launchable(ctx, project, [item]))
    launchable = [(candidate, route) for candidate, route in launchable
                  if candidate["number"] == item["number"]]
    if not launchable:
        return "blocked"
    active = led.active_runs()
    if any(r["project"] == project and r["number"] == item["number"] for r in active):
        return "blocked"
    lease = led.lease(project, item["number"])
    if lease and not (lease["holder"] == CONDUCTOR or lease["holder"].endswith("/conductor")):
        return "blocked"
    if launch_health.blocked(led, project) or ci_blockers.pending(led, project, item["number"]):
        return "blocked"
    if len(active) >= host_pressure.effective_cap(cfg, led, ctx):
        return "occupied"
    if _build_slot_taken(led, project, item["number"], ctx.policy(project)["max_parallel"]):
        return "occupied"
    busy = router_busy(ctx)
    occupied_route = False
    for _, route in launchable:
        if callable(route):
            route = route(busy)
        platform = _platform(ctx, project, item, role, route, busy)
        if platform:
            return "ready"
        if _platform(ctx, project, item, role, route, set()) in busy:
            occupied_route = True
    if occupied_route:
        return "occupied"
    return "blocked"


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
    candidates = []
    seen = set()
    for p in projects:
        name = p["name"]
        try:
            if launch_health.blocked(led, name):
                continue
            items = led.items(name, ["verifying"]) + _due_capacity_waits(ctx, name)
            waiting = [("fix", item, route) for helper in (ci_failures, review_fix)
                       for item, route in helper.launchable(ctx, name, items)]
            waiting += [("review", item, route)
                        for item, route in review_gate.launchable(ctx, name, items)]
            for role, item, route in waiting:
                key = (name, item["number"], role)
                if key not in seen:
                    seen.add(key)
                    candidates.append((p, item, role, route))
        except Exception as e:                  # noqa: BLE001 — one project must not stop the tick
            ctx.say(f"{name}: slot reservation failed — {e}")
    mine = {}
    for p, item, role, route in order_candidates(
            ctx, [(p, item, role, route) for p, item, role, route in candidates]):
        name, n = p["name"], item["number"]
        if len(held) >= free:
            break
        if (name, n) in active or ci_blockers.pending(led, name, n):
            continue
        lease = led.lease(name, n)
        if lease and not (lease["holder"] == CONDUCTOR
                          or lease["holder"].endswith("/conductor")):
            continue
        if _build_slot_taken(led, name, n, ctx.policy(name)["max_parallel"] - mine.get(name, 0)):
            continue
        busy = with_held(cfg, st, held)["busy"]
        if callable(route):
            route = route(busy)
        platform = _platform(ctx, name, item, role, route, busy)
        if not platform:
            continue
        held.append({"project": name, "number": n, "role": role, "platform": platform})
        mine[name] = mine.get(name, 0) + 1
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
