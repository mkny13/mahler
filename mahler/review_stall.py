"""Durable detection of review/fix waits that hold a project's build queue."""

import json
from datetime import timedelta

from . import capacity, review
from .ledger import iso, parse, row_get

EPISODE_KEY = "review-stall:"
SCHEDULE_MAX_AGE = timedelta(minutes=15)


def verifying_items(led, project):
    """The scheduler's in-flight set: every item still in ``verifying``."""
    return led.items(project, ["verifying"])


def _json(led, key):
    try:
        value = json.loads(led.get_kv(key) or "null")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def current(ctx, project):
    """Return current stall evidence, or None unless the scheduler queue is held."""
    led, now = ctx.led, ctx.led.now()
    policy = ctx.policy(project)
    verifying = verifying_items(led, project)
    if len(verifying) < policy.get("max_parallel", 1):
        return None
    if any(run["project"] == project for run in led.active_runs()):
        return None

    snapshot = _json(led, "schedule_holds")
    try:
        age = now - parse(snapshot.get("at"))
    except (TypeError, ValueError):
        return None
    if not timedelta(0) <= age <= SCHEDULE_MAX_AGE:
        return None
    if not any(hold.get("kind") == "slot" and hold.get("project") == project
               for hold in snapshot.get("holds", []) if isinstance(hold, dict)):
        return None

    ready = {item["number"]: item for item in led.items(project, ["ready"])}
    observer_builds = {
        number: entry for (name, number, role), entry in capacity.of(ctx).obs.items()
        if name == project and role == "build" and number in ready
    }
    if observer_builds:
        blocked = [number for number, entry in observer_builds.items()
                   if entry.get("blockers") == ["in_flight"]]
    else:
        blocked = []
        for row in led.q("SELECT number, role, blockers, last_seen FROM capacity_intervals "
                         "WHERE project=? AND open=1", (project,)):
            if row["role"] != "build" or row["number"] not in ready:
                continue
            try:
                if json.loads(row["blockers"]) != ["in_flight"]:
                    continue
                if now - parse(row["last_seen"]) > SCHEDULE_MAX_AGE:
                    continue
            except (TypeError, ValueError):
                continue
            blocked.append(row["number"])
    if not blocked:
        return None

    active = {(run["number"], run["role"]) for run in led.active_runs()
              if run["project"] == project}
    for item in sorted(verifying, key=lambda value: value["number"]):
        number, pr = item["number"], row_get(item, "pr")
        if not pr or any((number, role) in active for role in ("review", "fix")):
            continue
        ci = _json(led, f"ci:{project}#{number}:{pr}")
        head = ci.get("sha")
        if not head:
            continue
        verdict = review.effective_for_item(led, project, number, pr=pr, sha=head)
        ci_reviewable = ci.get("state") in ("green", "none")
        if ci.get("state") == "red" or (ci_reviewable and verdict == "fail"):
            role, prefix = "fix", "reviewfix-status"
        elif ci_reviewable and verdict in (None, "pending", "unknown", "required"):
            role, prefix = "review", "review-wait"
        else:
            continue
        wait = _json(led, f"{prefix}:{project}#{number}")
        if (wait.get("state") == "capacity_wait" and wait.get("role") == role
                and wait.get("pr") == pr and wait.get("head") == head):
            return {"number": number, "pr": pr, "role": role, "head": head,
                    "build_numbers": sorted(set(blocked)), "reason": wait.get("reason", ""),
                    "recovery_at": wait.get("recovery_at")}
    return None


def episode(ctx, project):
    value = _json(ctx.led, EPISODE_KEY + project)
    try:
        if value.get("since"):
            parse(value["since"])
            return value
    except (TypeError, ValueError):
        pass
    return {}


def refresh(ctx, project):
    """Persist the start of the current conjunction; dry runs never mutate it."""
    if ctx.dry_run:
        return None
    led = ctx.led
    evidence = current(ctx, project)
    key = EPISODE_KEY + project
    if not evidence:
        if led.get_kv(key):
            led.set_kv(key, None)
        return None
    state = episode(ctx, project)
    if not state:
        state = {"since": iso(led.now()), "pinged": False}
    state.update(evidence)
    led.set_kv(key, json.dumps(state))
    return state
