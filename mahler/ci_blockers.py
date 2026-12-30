"""Durable, project-scoped dependencies reported by build and fix runs."""
import json
import re

from . import config
from .gh import close_words, dependency_target, depends_of
from .ledger import FINISHED_STATES, iso

_REFERENCE = re.compile(
    r"\b(?:waiting for|blocked by|blocked on|depends on|tracked in(?:\s+open)?|"
    r"blocked due to(?:\s+open)?|open)"
    r"(?:\s+issue)?\s+"
    r"(?:(?P<project>[\w./-]+)#|#)(?P<number>\d+)\b", re.IGNORECASE)
_PR_PREFIX = re.compile(r"\b(?:pr|pull\s+request)\s+$", re.IGNORECASE)
PARKED_STATES = ("needs_you", "failed", "parked")

REPO_WIDE = re.compile(r"\b(?:all prs|every pr|repo-wide|broken on main)\b", re.IGNORECASE)


def references(led, project, number, reason, repo):
    """Only explicit dependencies on known local items; never guess PR numbers."""
    result = []
    for match in _REFERENCE.finditer(reason or ""):
        if _PR_PREFIX.search(reason[:match.start()]):
            continue
        qualifier = match['project']
        n = int(match['number'])
        if qualifier and qualifier.casefold() not in {project.casefold(), repo.casefold()}:
            continue
        item = led.item(project, n)
        if n != number and n not in result and item is not None and item['state'] not in FINISHED_STATES:
            result.append(n)
    return result


def recorded(led, project, number):
    return json.loads(led.get_kv(f"blocked-deps:{project}#{number}") or "[]")


def pending(led, project, number):
    return [n for n in recorded(led, project, number)
            if not resolved(led, project, n)]


def resolved(led, project, number):
    """Merged or completed. Closed as not planned or duplicate is neither (D4)."""
    item = led.item(project, number)
    return (item is not None and item['state'] in FINISHED_STATES
            and (project, number) not in led.closed_unbuilt())


def stalled(led, project, number):
    """Why nobody is repairing this blocker ("failed", "closed as duplicate"), or ""."""
    item = led.item(project, number)
    if item is not None and item['state'] in PARKED_STATES:
        return item['state']
    reason = led.closed_unbuilt().get((project, number))
    return f"closed as {close_words(reason)}" if reason else ""


def unbuilt_dependents(cfg, led):
    """{(project, number): [(project, number), ...]}: every issue closed as not
    planned or duplicate that unfinished items still depend on, with those items."""
    unbuilt = led.closed_unbuilt()
    if not unbuilt:
        return {}
    enabled = config.enabled_projects(cfg)
    out = {}
    for p in enabled:
        for it in led.items(p["name"]):
            if it["state"] in FINISHED_STATES:
                continue
            for target in {dependency_target(d, p["name"], enabled)
                           for d in json.loads(it["depends"] or "[]")}:
                if target in unbuilt:
                    out.setdefault(target, []).append((p["name"], it["number"]))
    return out


def only_run_reported(cfg, led, project, number, target):
    """True when item `number` waits for `target` only because a run said so. Its
    issue has no body or native dependency to remove: the owner's `/mahler go`
    drops the wait."""
    if target[0] != project or target[1] not in recorded(led, project, number):
        return False
    item = led.item(project, number)
    enabled = config.enabled_projects(cfg)
    native = json.loads(led.get_kv(f"native-deps:{project}#{number}") or "[]")
    declared = depends_of(item["issue_body"] if item else "") + native
    return target not in {dependency_target(d, project, enabled) for d in declared}


def active(led, project, *, clear=True):
    key = f"ci_blocker:{project}"
    record = json.loads(led.get_kv(key) or "null")
    number = (record.get('number') or record.get('parked_number')) if record else None
    if number and resolved(led, project, number):
        if clear:
            clear_hold(led, project, record)
        return None
    if number:
        item = led.item(project, number)
        if item is not None:
            previous = dict(record)
            if stalled(led, project, number):
                # Keep the cause for diagnostics, but never exempt a parked or
                # unbuilt item as though it were an active repair. Refresh may
                # adopt a fix.
                record['parked_number'] = number
                record['number'] = None
            elif record.get('parked_number'):
                record['number'] = record.pop('parked_number')
            if clear and record != previous:
                led.set_kv(key, json.dumps(record))
    return record


def clear_hold(led, project, record):
    """End a hold; PR heads seen red under it must not re-trigger detection."""
    led.set_kv(f"ci_blocker:{project}", None)
    led.set_kv(f"ci_blocker_stale:{project}", json.dumps((record or {}).get('heads') or {}))


def record(ending, numbers):
    """Called inside finalization's fenced transaction, including its refund."""
    e = ending
    deps = json.loads(e.led.item(e.project, e.number)['depends'] or '[]')
    reported = recorded(e.led, e.project, e.number)
    for n in numbers:
        if n not in deps:
            deps.append(n)
        if n not in reported:
            reported.append(n)
    e.led.set_kv(f"blocked-deps:{e.project}#{e.number}", json.dumps(reported))
    if REPO_WIDE.search(e.rest):
        unresolved = [n for n in numbers if not resolved(e.led, e.project, n)]
        if unresolved:
            e.led.set_kv(f"ci_blocker:{e.project}", json.dumps({
                'number': unresolved[0], 'reason': e.rest, 'since': iso(e.led.now())}))
            active(e.led, e.project)
    return deps


def holds(blocker, number):
    """True when a project hold applies to item `number` (the blocker item is exempt)."""
    return bool(blocker) and (blocker.get('number') is None or blocker['number'] != number)


def label(blocker):
    return [blocker.get('number') or blocker.get('parked_number') or blocker.get('bot_pr') or blocker.get('check')]


def repo_wide_checks(red_by_pr, base_red):
    """Checks failing on >=2 open PRs, or on the base branch: facts, not prose."""
    counts = {}
    for names in red_by_pr.values():
        for name in set(names):
            counts[name] = counts.get(name, 0) + 1
    found = [n for n, c in sorted(counts.items()) if c >= 2]
    return found + [n for n in base_red if n not in found]
