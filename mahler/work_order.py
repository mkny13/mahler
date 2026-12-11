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
