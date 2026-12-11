"""Shared deterministic ordering for scheduler candidates."""

from datetime import datetime, timezone

from . import config
from .ledger import parse


def order_candidates(work, priority_projects, boosted_project, sorts_wait):
    def key(candidate):
        project, role, item = candidate
        name = project["name"]
        project_index = (priority_projects.index(name) if name in priority_projects
                         else len(priority_projects))
        rank = item["queue_rank"]
        return (0 if name == boosted_project else 1,
                1 if project.get("background") else 0,
                rank is None, rank if rank is not None else 0,
                item["priority"],
                1 if role == "sort" and all(sorts_wait[a] for a in
                                             config.accounts_of(project)) else 0,
                project_index,
                parse(item["state_changed_at"]) or datetime.min.replace(tzinfo=timezone.utc),
                name, item["number"])

    work.sort(key=key)


def defer(candidate, started):
    """Unranked work keeps the legacy one-start-per-project round."""
    project, _role, item = candidate
    return project["name"] in started and item["queue_rank"] is None


def sequence(work):
    """Deal the candidate order into project-fair rounds."""
    foreground = [candidate for candidate in work if not candidate[0].get("background")]
    background = [candidate for candidate in work if candidate[0].get("background")]
    result = []
    while foreground:
        started = set()
        for candidate in list(foreground):
            if defer(candidate, started):
                continue
            foreground.remove(candidate)
            result.append(candidate)
            started.add(candidate[0]["name"])
    return result + background


def snapshot(cfg, led, *, holds=None):
    """Preview scheduler attempts, followed by candidates beyond current capacity."""
    from . import scheduler, tick
    ctx = scheduler.Ctx(cfg, led, dry_run=True)
    projects = config.enabled_projects(cfg)
    st = tick._init_schedule_state(ctx, projects)
    work = tick._candidates(ctx, projects)
    tick._order_candidates(ctx, work, st, projects)
    attempted = []
    tick.schedule(ctx, projects, visit=attempted.append, prepared=(st, list(work)))
    if holds is not None:
        holds.extend(ctx.holds)
    seen = {(p["name"], it["number"]) for p, _role, it in attempted}
    return attempted + [candidate for candidate in sequence(work)
                        if (candidate[0]["name"], candidate[2]["number"]) not in seen]


def lane(cfg, led, target):
    work = snapshot(cfg, led)
    selected = next((candidate for candidate in work
                     if (candidate[0]["name"], candidate[2]["number"]) == target), None)
    if selected is None:
        raise ValueError("item is no longer eligible for the backlog")
    boost = led.priority_boost()
    boosted = boost["project"] if boost else None
    def lane_key(candidate):
        project = candidate[0]
        return bool(project.get("background")), project["name"] == boosted
    selected_key = lane_key(selected)
    return [(project["name"], item["number"]) for project, _role, item in work
            if lane_key((project, _role, item)) == selected_key]
