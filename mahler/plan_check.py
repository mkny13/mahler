"""Deterministic plan-check gating and result handling."""

import json
import re

from .gh import GHError
from .ledger import iso
from . import router
from .router import SIZES


SKIP_REASON = "no eligible plan-check platform in project accounts"


def key(project, number):
    return f"plan-check:{project}#{number}"


def load(led, project, number):
    return json.loads(led.get_kv(key(project, number)) or "{}")


def save(led, project, number, record):
    led.set_kv(key(project, number), json.dumps(record))


def awaiting_revision(led, project, number):
    return bool(load(led, project, number).get("revising"))


def skip_unavailable(ctx, project, number):
    record = load(ctx.led, project, number)
    record.update(checked=True, skipped=SKIP_REASON)
    if not ctx.dry_run:
        save(ctx.led, project, number, record)
    ctx.say(f"{project}#{number}: plan-check skipped — {SKIP_REASON}")


def sorted_state(ctx, project, number, baseline=None):
    led = ctx.led
    item = led.item(project, number)
    record = load(led, project, number)
    if record.get("revising"):
        record["revising"] = False
        save(led, project, number, record)
        return "ready"
    parent = led.item(project, item["parent"]) if item["parent"] else None
    goal = bool(parent and "type:goal" in json.loads(parent["labels"] or "[]"))
    labels = json.loads(item["labels"] or "[]")
    if not record.get("checked") and should_check(
            labels, ctx.cfg.get("plan_check", {}).get("min_size", "m"), goal):
        if not router.permanent_candidates(ctx.cfg, ctx.policy(project), "plan-check"):
            skip_unavailable(ctx, project, number)
            return "ready"
        if baseline:
            record["baseline"] = baseline
            save(led, project, number, record)
        return "plan-check"
    return "ready"


def finish(e):
    record = load(e.led, e.project, e.number)
    if record.get("last_run") == e.run["id"]:
        return
    status, findings = parse_status(e.log["final"] or e.log["last_text"] or "")
    rounds = record.get("rounds", 0)
    record.update(checked=True, last_run=e.run["id"])
    if status == "REVISE":
        record.setdefault("comments", []).append({"run": e.run["id"], "findings": findings})
    if next_action(rounds, status) == "revise":
        record.update(rounds=1, revising=True, findings=findings)
        e.set_state("inbox", "plan check requested one revision", sorted_at=None)
    else:
        record["revising"] = False
        e.set_state("ready", "plan check complete", sorted_at=iso(e.led.now()))
    save(e.led, e.project, e.number, record)
    if status == "REVISE":
        e.defer(flush_comments, e.ctx, e.project, e.number)


def flush_comments(ctx, project, number):
    record = load(ctx.led, project, number)
    pending = record.get("comments", [])
    if not pending or ctx.dry_run:
        return
    try:
        gh = ctx.gh(project)
        existing = gh.issue_comments(number)
        for entry in list(pending):
            marker = f"<!-- mahler:plan-check:{entry['run']} -->"
            if not any(marker in c.get("body", "") for c in existing):
                findings = "\n".join(f"{i}. {f}" for i, f in enumerate(entry["findings"], 1))
                gh.comment(number, f"<!-- mahler:agent -->\n{marker}\n"
                           f"Plan check findings:\n{findings or 'No findings provided.'}")
            pending.remove(entry)
            save(ctx.led, project, number, record)
    except GHError as exc:
        ctx.say(f"{project}#{number}: plan-check comment deferred — {exc}")


def flush_project(ctx, project):
    for item in ctx.led.items(project):
        flush_comments(ctx, project, item["number"])


def should_check(labels, min_size, has_parent_goal):
    """Check goal children and items at or above the configured size."""
    threshold = SIZES[min_size]
    return has_parent_goal or any(
        SIZES.get(label.removeprefix("size:"), 0) >= threshold
        for label in labels if label.startswith("size:")
    )


def parse_status(final_text):
    """Read the last status line and numbered findings since the prior status."""
    lines = final_text.splitlines()
    status_lines = [i for i, line in enumerate(lines) if line.strip().startswith("STATUS:")]
    if not status_lines:
        return None, []
    last = status_lines[-1]
    match = re.fullmatch(r"STATUS: (PASS|REVISE)", lines[last].strip())
    if not match:
        return None, []
    start = status_lines[-2] + 1 if len(status_lines) > 1 else 0
    findings = []
    for line in lines[start:last]:
        finding = re.fullmatch(r"\s*\d+\.\s+(\S.*)", line)
        if finding:
            findings.append(finding.group(1).strip())
    return match.group(1), findings


def next_action(rounds_done, status):
    """A revision is allowed only before the first round has been used."""
    return "revise" if status == "REVISE" and rounds_done == 0 else "build"
