"""The tick's own work: due maintenance, lease expiry, and handing out slots.

Everything here is decided from the ledger alone — which items could run,
which platform can afford them, and what to start. The passes that react to
the outside world live in watchdog.py, sync.py, finalize.py and ship.py.
"""

import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from . import capacity, ci_blockers, cline_free, config, host_pressure, model_availability, launch_health, platforms, presence, prompt, review_stall, router, runner, ship_reserve, waits
from .gh import GHError, close_words, dependency_target
from .ledger import CONDUCTOR, iso, parse, resume_state, row_get
from .usage import compute_burst


def notice_burst_override_expiry(ctx):
    if ctx.dry_run:
        return
    override = ctx.cfg.get("_burst_override", {})
    if override.get("state") != "expired":
        return
    try:
        until = override["until"]
        key = f"burst_override_reverted:{until}"
        if ctx.led.get_kv(key):
            return
        message = (f"Burn-week override ended at {until}; Mahler is back on normal settings. "
                   "You can delete [burst_override] from config.")
        ctx.led.event("burst_override_reverted", detail={"until": until})
        ctx.led.set_kv(key, iso(ctx.led.now()))
        ctx.say(message)
        if not ctx.ping("Burn-week override ended", message):
            ctx.say("burst override expiry notification was not delivered")
    except Exception as e:  # noqa: BLE001 — expiry diagnostics must not abort the tick
        ctx.say(f"burst override expiry notice failed: {e}")


MAINTENANCE_TEXT = {
    "security": ("Security & Surface Area Audit", "Security & Surface Area Audit — credential boundaries (`.env` leaks, unpooled URLs), subshell executions (`subprocess.run` argument sanitization), permission boundaries, denial list checks, dependency scans."),
    "health": ("Codebase Health & Refactoring Pass", "Codebase Health & Refactoring Pass — unclosed resource leaks (DB connections, file descriptors), dead code / orphaned helpers, cyclomatic complexity hotspots."),
    "drift": ("Architecture & Specification Drift Audit", "Architecture & Specification Drift Audit — comparing implementation against `DESIGN.md` / `ARCHITECTURE.md` / `ROADMAP.md`, cleaning up zombie abstractions."),
    "tests": ("Test Suite Health & Flakiness Audit", "Test Suite Health & Flakiness Audit — test isolation, false-green tests, execution time creep (run `tests/run_timing.py` in this pass, and for each avoidable slow test it finds file or reuse one deduplicated issue, not only a list of candidates), `ResourceWarning` checks; fixtures hand-written to match the decoder rather than recorded from the real upstream service; no scheduled check that upstream API shapes still match (couch-tour#405)."),
    "gate-coverage": ("Shipped-Artifact Gate Coverage Audit", """Inventory every artifact/target the project ships from release workflows, build scripts,
package manifests and release documentation. Inspect the effective project `verify`
command supplied to the run, the repository verify contract, and PR CI workflows
(including called scripts, target selection, triggers, path filters and conditions).
Distinguish PR checks from checks run only at release; testing a shared library does
not prove its app target compiles (couch-tour#402).

Report an evidence-backed artifacts × gates table with columns:
| Artifact/target | verify | PR CI | release-only |
For each cell cite the exact command and file/workflow path that builds or exercises
that artifact, or mark it uncovered, unknown, or not applicable with the reason.
Do not infer coverage from a green badge or a workflow name. Identify release-only
coverage explicitly; compilation first attempted at release is too late to gate PRs.
If the effective verify command or other evidence is unavailable, report that
uncertainty rather than guessing coverage.

For each uncovered artifact/gate gap, search existing issues and file one deduplicated
issue (reuse and link an existing issue for the same gap), linked back to this audit.
Include the artifact, missing gate, evidence, recommended command/workflow change,
and acceptance check. Link the resulting issues in the report; explain any project
non-applicability. This is an audit and recommendation pass: do not automatically
change workflows, build scripts, or verify commands, or run release-only jobs.
Never edit `~/.mahler/config.toml`. Changing the operator's `verify` is an owner
decision; propose the exact change for the owner. Repository fixes go through normal
issues and PRs."""),
    "token-economy": ("Token Economy/Quota & Performance Hygiene", "Token Economy/Quota & Performance Hygiene — prompt context bloat in recipes/rules, run duration outliers, excessive polling overhead, DB query efficiency."),
    "guidance": ("Agent Guidance & Rule Calibration", "Agent Guidance & Rule Calibration — reviewing `AGENTS.md` / `CLAUDE.md` / `recipes` against observed failure modes, pruning obsolete instructions. Flag `AGENTS.md` well over ~150 lines, directory tree dumps, and style rules already enforced by linters."),
    "backlog": ("Issue Backlog Pruning Pass", "Issue Backlog Pruning Pass — parent/goal issues whose sub-issues are all closed but the parent itself wasn't, issues superseded by a later split or refactor (check against current module boundaries, not the description text), duplicate or overlapping issues covering the same ground, and stale mahler:parked items worth reviving or closing."),
    "bugs": ("Correctness Bug Scan", "Correctness Bug Scan — logic errors, off-by-one and boundary conditions, incorrect error handling or silently-swallowed exceptions, race conditions between concurrent runs, and edge cases (None/empty/malformed input) found by close reading or targeted tests. Not style, structure or refactoring — that's the health pass."),
    "escapes": ("Escaped-Bug Gate Improvement Review", """Inspect only `type:bug` issues closed in the review interval below, using their
closedAt timestamps (paginate results), bodies, comments and linked fixes. Respect
this project's scope label when applicable. Read `Escape cause` and `Check that now
catches it`; missing analysis is unknown, not proof of coverage. Group source bugs
by escape cause / failure class, and assess the mechanical checks now in place.

For each uncovered class, search existing open and closed gate-improvement issues
and links from the source bugs. Reuse and link existing adequate work instead of
re-filing it. File one proposed mechanical-check issue per uncovered class, citing
and linking every source bug in that class and this audit. Specify the missing
gate, proposed test, CI step, lint, contract check or smoke journey, and a concrete
acceptance check. Propose gates, not guidance. If no feasible mechanical check
exists, explain why. Report classes, source links, existing coverage and reused or
new issue links; if no bugs or gaps qualify, say so without filing filler work.
This pass proposes checks; implementing them belongs to separate project issues."""),
    "lessons": ("Repo Lesson Curation & Gate Promotion", """Curate this project's repo lessons (`.agents/skills/lesson-*`, DESIGN D44) using
the inventory below. Lessons are advisory candidates; nothing here is a merge gate.

Lifecycle, in UTC days since last use (`max(created, updated, latest cited run)`; a
never-cited lesson ages from created/updated; exposure alone does not refresh it):
stale at >=14 days, archive-eligible at >=30. In ONE ordinary builder PR, archive each
archive-eligible lesson by moving its directory to `.agents/skills-archive/<name>/`.
Never delete a lesson; keep its `name` and `mahler-id` unchanged so identity and history
survive; reruns must be idempotent (skip lessons already archived). Before any merge,
rewrite or dedupe of lessons, first write a verbatim snapshot of every affected lesson
to `.agents/skills-archive/_snapshots/<UTC timestamp>/` in the same PR. Two lessons
sharing one `mahler-id` are merged, never both kept.

Promotion to gates: per `mahler-id`, count distinct evidence events in the trailing 90
days (merged runs that patched the lesson; cited runs whose fix PR followed a regression
in the same area; reopened or `Escape cause` issues naming the lesson). At >=3 events
across >=2 distinct issues, file or reuse exactly one `mahler`-labelled proposal issue
per durable key (`lesson-gate:<project>:<mahler-id>`; put the key in the body and search
open and closed issues for it first). Reuse an open one; re-file a closed one only after
3 new events. Name the lesson, link each event, and name one mechanical gate (test, CI
step, lint, contract check or smoke journey) with a path, command and executable
acceptance check. Skip lessons whose adequate named gate already ships, and lessons
below threshold; if no gate can be named, report that rather than guessing. The lesson
stays advisory and loaded until the gate PR ships, and that PR archives it.
Proposal only (D39): do not edit workflows, verify commands, `~/.mahler/config.toml` or
protection settings."""),
    "docs": ("Documentation Accuracy & Onboarding Review", "Documentation Accuracy & Onboarding Review — verify README setup and safety guidance from a fresh-user perspective; compare commands, examples, architecture, roadmap status, and operator/agent documentation with the current code and CLI help; fix stale claims, broken links, machine-specific examples, and undocumented configuration or behavior. Preserve historical decisions as history, but clearly distinguish shipped behavior from plans."),
}


def _lessons_inventory(ctx, p, now):
    """Bounded per-project inventory block for the lessons pass; never raises."""
    from . import lessons
    try:
        pol = ctx.policy(p["name"])
        base = pol.get("base") or "main"
        # Archiving changes the shared repo, so a cite on any authorized
        # account must reset the clock. Keep each ledger query project-scoped.
        stats = {}
        for acct in dict.fromkeys(config.accounts_of(pol)):
            for name, usage in ctx.led.lesson_usage_stats(p["name"], acct).items():
                total = stats.setdefault(name, {"count": 0, "last_used": ""})
                total["count"] += usage["count"]
                total["last_used"] = max(total["last_used"], usage["last_used"])
        rows = lessons.inventory(
            p["name"], lessons.read_base(pol["path"], f"origin/{base}"), stats,
            now.date().isoformat())
    except Exception as e:
        return f"\n\nLesson inventory unavailable ({type(e).__name__}); inspect the repo directly."
    if not rows:
        return "\n\nLesson inventory: no scan-passed lessons at the base ref; nothing to curate."
    lines = [f"- `{r['name']}` id={r['mahler_id']} state={r['state']} unused_days={r['unused_days']} "
             f"cited_runs={r['cited_runs']} gate_key={r['gate_key']}" for r in rows]
    return f"\n\nLesson inventory (as of {now.date().isoformat()} UTC):\n" + "\n".join(lines)


def configured_default_models(cfg):
    """Configured defaults for enabled base platforms, preserving model roles."""
    return {
        name: {key: pconf.get(key) for key in (
            ("build_model", "sort_model") if pconf.get("kind") == "claude"
            else ("model",))}
        for name, pconf in cfg.get("platforms", {}).items()
        if pconf.get("enabled", True) and "slot" not in pconf
    }


def queue_maintenance(ctx, projects):
    """File due maintenance passes as issues (deduped)."""
    led, now = ctx.led, ctx.led.now()
    models = json.dumps(configured_default_models(ctx.cfg), sort_keys=True)
    previous_models = led.get_kv("platform_default_models")
    models_changed_at = parse(led.get_kv("platform_models_changed_at"))
    if models != previous_models:
        # First observation establishes a baseline, not a model release.
        if previous_models is not None:
            models_changed_at = now
        if not ctx.dry_run:
            led.set_kv("platform_default_models", models)
            if previous_models is not None:
                led.set_kv("platform_models_changed_at", iso(now))
    for p in projects:
        pol = config.maintenance_policy(ctx.cfg, p["name"])
        if not pol["enabled"] or p["name"] in ctx.passes_filed:
            continue
        definitions = {**MAINTENANCE_TEXT, **{
            key: (entry["title"], entry["text"])
            for key, entry in pol["custom"].items()
        }}
        passes = pol["passes"]
        if not passes:
            continue
        
        pol_full = ctx.policy(p["name"])
        scope_label = pol_full.get("scope_label") if pol_full.get("scope") == "label" else None
        
        items = led.items(p["name"])
        
        # Count each open maintenance item once, including manual audits
        # with matching titles (issue #204).
        #
        # Note on scope matching (issue #204): we match maintenance pass labels
        # and exact/normalized configured pass titles. Free-form manual audit
        # titles with different wording (e.g. #57 vs #81) are intentionally not
        # heuristically guessed here to avoid false positives against unrelated
        # type:goal / feature items; manual audits should use the canonical pass
        # title or carry a pass:<name> label.
        pass_titles = {text[0].strip().lower() for text in definitions.values()}
        pass_labels = {f"pass:{name}" for name in definitions}
        in_flight = 0
        for it in items:
            if it["state"] == "done":
                continue
            labels = json.loads(it["labels"] or "[]")
            title = (it["title"] or "").strip().lower()
            if pass_labels.intersection(labels) or title in pass_titles:
                in_flight += 1
        if in_flight >= pol["max_in_flight"]:
            continue
        
        due = []
        for pass_name in passes:
            label = f"pass:{pass_name}"
            pass_title = definitions[pass_name][0].strip().lower()
            skip = False
            for it in items:
                labels = json.loads(it["labels"] or "[]")
                title = (it["title"] or "").strip().lower()
                if label not in labels and title != pass_title:
                    continue
                if it["state"] != "done":
                    skip = True
                    break
                # If this pass item has a parent that isn't done, skip
                if it["parent"] is not None:
                    parent = led.item(p["name"], it["parent"])
                    if parent and parent["state"] != "done":
                        skip = True
                        break
                changed_at = parse(it["state_changed_at"])
                if changed_at and now - changed_at < timedelta(days=pol["cooldown_days"]):
                    skip = True
                    break
            
            if skip:
                continue
            
            last_filed_at = parse(
                led.maintenance_checkpoint(p["name"], pass_name)["last_filed_at"])
            model_change_due = False
            if pass_name == "guidance" and models_changed_at is not None:
                model_change_due = last_filed_at is None or last_filed_at < models_changed_at
            if not model_change_due and not led.maintenance_due(p["name"], pass_name, policy=pol):
                continue

            due.append((last_filed_at, pass_name, model_change_due))

        # Stable sorting preserves the configured pass order for equal timestamps.
        due.sort(key=lambda entry: (entry[0] is not None,
                                    entry[0] or datetime.min.replace(tzinfo=timezone.utc)))
        for _, pass_name, model_change_due in due:
            label = f"pass:{pass_name}"
            title, body = definitions[pass_name]
            if model_change_due:
                body += ("\n\nTriggered by a platform default model update: review and prune "
                         "instructions compensating for older models.")
            if pass_name == "escapes":
                previous = led.maintenance_checkpoint(p["name"], pass_name)["last_filed_at"]
                start = previous or iso(now - timedelta(days=pol["cadence_days"]))
                body += (f"\n\nReview interval: {start} < closedAt <= {iso(now)} (UTC). "
                         + ("Start is the previous escapes pass filing checkpoint."
                            if previous else
                            "First pass: no prior checkpoint; review one cadence window."))
            if pass_name == "lessons":
                body += _lessons_inventory(ctx, p, now)
            issue_labels = ["type:chore", "size:l", "p2", label]
            if scope_label is not None:
                issue_labels.append(scope_label)
            
            ctx.say(f"{p['name']}: queuing {pass_name} pass")
            if not ctx.dry_run:
                try:
                    ctx.gh(p["name"]).ensure_pass_label(pass_name)
                    ctx.gh(p["name"]).create_issue(title, body, issue_labels)
                    if pass_name == "escapes":
                        # Keep successive review intervals contiguous even when
                        # filing requests or earlier projects take time.
                        led.set_maintenance_checkpoint(p["name"], pass_name,
                                                       last_filed_at=now)
                    else:
                        led.reset_maintenance(p["name"], pass_name)
                except GHError as e:
                    ctx.say(f"{p['name']}: failed to file {pass_name} pass — {e}")
                    continue
            # Sync will not see the new issue until the next tick.
            ctx.passes_filed.add(p["name"])
            break


def busy_platforms(cfg, active):
    """Count active runs per quota group (quota_group or platform name).

    A platform is busy when its group's count reaches that platform's
    max_runs (default 1), or when it isn't available(). Platforms sharing
    a quota_group share one slot (DESIGN D21).
    """
    per_group = {}
    for r in active:
        pname = r["platform"]
        pconf = cfg["platforms"].get(pname, {})
        group = pconf.get("quota_group", pname)
        per_group[group] = per_group.get(group, 0) + 1
    busy = set()
    for pname, pconf in cfg["platforms"].items():
        group = pconf.get("quota_group", pname)
        if per_group.get(group, 0) >= pconf.get("max_runs", 1):
            busy.add(pname)
        if not platforms.available(pconf):
            busy.add(pname)
    return busy


def tier_budget_busy(cfg, tiers):
    """Platforms whose tier bucket has hit its concurrency budget
    (`concurrency.by_tier`, optional, mahler#200): a budget keyed at tier T
    caps concurrent runs at tier T *or above* — a scarcer run also counts
    against a laxer budget, so it can't dodge a tier-3-and-up cap by running
    at tier 4. `tiers` is the list of tiers of every active-or-just-started
    run this tick. Layered under `concurrency.total`, never a replacement for
    it: an absent/empty `by_tier` returns an empty set every time.
    """
    by_tier = cfg["concurrency"].get("by_tier") or {}
    exhausted = [int(t) for t, cap in by_tier.items()
                 if sum(1 for x in tiers if x >= int(t)) >= cap]
    if not exhausted:
        return set()
    floor = min(exhausted)
    return {name for name, pconf in cfg["platforms"].items()
            if router.tier_of(pconf) >= floor}


def sweep_orphans(ctx):
    """Orphan sweep keyed on items (not just expiring leases):
    1. Items in 'working' with no lease row and no active run -> resume the state
       they were claimed from (`ledger.resume_state`).
    2. Mirror case: items in 'ready'/'done' with a live lease row -> drop the lease row.
    """
    led = ctx.led
    for item in led.orphan_working_items():
        project, n = item["project"], item["number"]
        state = resume_state(item)
        led.end_claim(project, n, "resume",
                      why=f"orphan: working with no lease or run returned to {state}")
        led.event("orphan_recovered", project, n, {"reason": "working with no lease or run"})
        ctx.say(f"{project}#{n}: orphan working item (no lease, no active run) returned to {state}")

    for lease in led.orphan_lease_rows():
        project, n = lease["project"], lease["number"]
        led.release(project, n, holder=lease["holder"], epoch=lease["epoch"], to_state=None)
        led.event("orphan_lease_released", project, n,
                  {"holder": lease["holder"], "item_state": lease["item_state"]})
        ctx.say(f"{project}#{n}: orphan lease by {lease['holder']} on {lease['item_state']} item released")


def expire(ctx):
    led = ctx.led
    for lease in led.expired_leases():
        project, n = lease["project"], lease["number"]
        if lease["kind"] == "auto":
            live = [r for r in led.active_runs(project) if r["id"] == lease["run_id"]]
            if live:
                continue            # the watchdog owns running runs
        pol = ctx.policy(project)
        if lease["kind"] == "interactive":
            last = presence.last_claude_activity(pol["path"]) if pol.get("path") else None
            if (last and led.now() - last < timedelta(minutes=pol["interactive_lease_minutes"])
                    and led.resume_lease(project, n, lease["holder"], lease["epoch"],
                                         pol["interactive_lease_minutes"],
                                         max_parallel=pol.get("max_parallel"))):
                continue
        led.release(project, n, holder=lease["holder"], epoch=lease["epoch"],
                    to_state="ready" if lease["kind"] == "auto" else "resume",
                    why=f"{lease['kind']} lease expired")
        ctx.say(f"{project}#{n}: {lease['kind']} lease by {lease['holder']} expired")
    sweep_orphans(ctx)


def _size_label(it):
    return next((l.split(":", 1)[1] for l in json.loads(row_get(it, "labels", "[]"))
                 if l.startswith("size:")), None)


def _observe(ctx, p, role, it, *blockers, **kw):
    """Record one waiting candidate for the capacity history (mahler#734)."""
    routing_role = ("plan" if role == "sort" and needs_plan(row_get(it, "labels", "[]"))
                    else role)
    capacity.of(ctx).observe(p["name"], it["number"], role, blockers=blockers,
                             routing_role=routing_role, size=_size_label(it), **kw)


def _raw_post_merge_blocked(ctx, project, item, enabled, done):
    body = row_get(item, "issue_body", "") or ""
    if "<!-- mahler:post-merge-failure" not in body or re.search(r"^##\s+Plan\b", body, re.M | re.I):
        return False
    deps = [d for d in json.loads(item["depends"] or "[]")
            if dependency_target(d, project, enabled) not in done]
    if not deps:
        return False
    ctx.hold("upstream_cause", project=project, number=item["number"], on=deps)
    return True


def _parked_ping(ctx, key, title, message, project, number, card=True):
    if not ctx.dry_run and not ctx.led.get_kv(key):
        ctx.ping(title, message, project=project, number=number, tags="warning", card=card)
        ctx.led.set_kv(key, iso(ctx.led.now()))


def notify_closed_blockers(ctx):
    """Ping once per issue closed as not planned or duplicate that other items still
    depend on, naming all of them (D4, mahler#2363).

    `_candidates` holds those items; this reads the ledger directly, so items it
    passes over (still settling, or in a paused project) are named too. The board
    has no card move for this, so the ping is sent with a board configured as well."""
    led = ctx.led
    unbuilt = led.closed_unbuilt()
    for (project, number), waiting in ci_blockers.unbuilt_dependents(ctx.cfg, led).items():
        blocker = f"{project}#{number}"
        declared, reported = [], []
        for p, n in waiting:
            only_run = ci_blockers.only_run_reported(ctx.cfg, led, p, n, (project, number))
            (reported if only_run else declared).append(f"{p}#{n}")
        stops, remedies = "No build that depends on it will start", []
        if declared:
            remedies.append("remove the dependency"
                            + (f" from {', '.join(declared)}" if reported else ""))
        if reported:
            stops += " and no PR held on it will ship"
            remedies.append(f"comment /mahler go on {', '.join(reported)} "
                            "(a run reported that wait; the issue doesn't list it)")
        _parked_ping(ctx, f"dep_closed_ping:{project}:{number}",
                     f"{blocker} closed as {close_words(unbuilt[project, number])}, "
                     "but others depend on it",
                     f"Waiting on it: {', '.join(f'{p}#{n}' for p, n in waiting)}. {stops} until "
                     f"you {', '.join(remedies)}, or reopen {blocker} and finish it.",
                     project, number, card=False)


def _detect_cycle(led, project, enabled):
    """Detect dependency cycles among ready items in `project`.

    Returns a dict mapping each cycle member's issue number to the sorted
    list of issue numbers in its cycle, or None if no cycles exist.
    """
    dep_graph = {}
    for item in led.items(project, ["ready"]):
        n = item["number"]
        try:
            deps = json.loads(row_get(item, "depends", "[]") or "[]")
        except (json.JSONDecodeError, TypeError):
            deps = []
        dep_numbers = []
        for dep in deps:
            target = dependency_target(dep, project, enabled)
            if target and target[0] == project:
                dep_numbers.append(target[1])
        dep_graph[n] = dep_numbers

    cycle_map = {}
    state = {n: 0 for n in dep_graph}

    def dfs(node, path):
        state[node] = 1
        path.append(node)
        for dep in dep_graph.get(node, []):
            if dep in dep_graph:
                if state[dep] == 1 and dep in path:
                    cycle_nodes = path[path.index(dep):]
                    for cn in cycle_nodes:
                        cycle_map.setdefault(cn, set()).update(cycle_nodes)
                elif state[dep] == 0:
                    dfs(dep, path)
        path.pop()
        state[node] = 2

    for n in dep_graph:
        if state[n] == 0:
            dfs(n, [])
    if not cycle_map:
        return None
    return {n: sorted(members) for n, members in cycle_map.items()}

def retry_unpushed_work(ctx, projects):
    """Retry the push of finished work kept in a worktree (mahler#2323);
    exception-safe per item."""
    from . import finalize
    if ctx.dry_run:
        return
    for p in projects:
        for it in ctx.led.items(p["name"], ["ready"]):
            if not ctx.led.get_kv(finalize.unpushed_key(p["name"], it["number"])):
                continue
            try:
                finalize.retry_unpushed(ctx, p["name"], it)
            except Exception as err:    # noqa: BLE001
                ctx.say(f"{p['name']}#{it['number']}: unpushed-work retry crashed — {err}")


def _candidates(ctx, projects):
    """One global candidate list of (pol, role, item) across all enabled
    projects — sorts and settled builds compete for the same slots (mahler#9)."""
    led = ctx.led
    work = []
    enabled = config.enabled_projects(ctx.cfg)
    # Merged is enough to build on: UAT catches up after the fact (mahler#683).
    # Closed as not planned or duplicate is not: nothing was built (mahler#2363).
    done = {(p["name"], i["number"]) for p in enabled
            for i in led.items(p["name"], ["shipped", "done"])} - led.closed_unbuilt().keys()
    planning = {(r["project"], r["number"]) for r in led.active_runs()
                if r["role"] == "sort"}
    pending_parks = {}
    for action in led.open_actions("attention"):
        payload = json.loads(action["payload"])
        if payload.get("op") == "park":
            pending_parks[(action["project"], action["number"])] = payload
    for p in projects:
        name = p["name"]
        if led.get_kv(config.project_pause_key(name)) == "1":
            ctx.hold("project_paused", project=name)
            continue  # Active runs continue; this project supplies no new work.
        for it in led.items(name, ["inbox"]):
            pending = pending_parks.get((name, it["number"]))
            if pending and pending.get("expect") == it["state"] and pending.get("since") == it["state_changed_at"]:
                ctx.hold("park_pending", project=name, number=it["number"])
                continue
            if _raw_post_merge_blocked(ctx, name, it, enabled, done):
                _observe(ctx, p, "sort", it, "upstream_cause")
                continue
            if (name, it["parent"]) in planning:
                continue  # The parent planner is still writing this child.
            work.append((p, "sort", it))
        for it in led.items(name, ["plan-check"]):
            pending = pending_parks.get((name, it["number"]))
            if pending and pending.get("expect") == it["state"] and pending.get("since") == it["state_changed_at"]:
                ctx.hold("park_pending", project=name, number=it["number"])
                continue
            if not led.lease(name, it["number"]) and not router.permanent_candidates(ctx.cfg, p, "plan-check"):
                from . import plan_check
                plan_check.skip_unavailable(ctx, name, it["number"])
                if not ctx.dry_run:
                    led.set_state(name, it["number"], "ready", plan_check.SKIP_REASON)
                continue
            work.append((p, "plan-check", it))
        blocker = ci_blockers.active(led, name, clear=not ctx.dry_run)
        parked = blocker and (blocker.get("parked_number") or blocker.get("number"))
        stalled = ci_blockers.stalled(led, name, parked) if parked else ""
        for it in led.items(name, ["ready"]):
            pending = pending_parks.get((name, it["number"]))
            if pending and pending.get("expect") == it["state"] and pending.get("since") == it["state_changed_at"]:
                ctx.hold("park_pending", project=name, number=it["number"])
                continue
            if _raw_post_merge_blocked(ctx, name, it, enabled, done):
                _observe(ctx, p, "build", it, "upstream_cause")
                continue
            if ci_blockers.holds(blocker, it["number"]):
                ctx.hold("ci_blocker", project=name, number=it["number"], on=ci_blockers.label(blocker))
                if stalled:
                    held = "Held items: " + ", ".join(
                        f"#{i['number']}" for i in led.items(name, ["ready"])
                        if ci_blockers.holds(blocker, i['number']))
                    if stalled in ci_blockers.PARKED_STATES:
                        _parked_ping(ctx, f"ci_blocker_parked_ping:{name}:{parked}",
                                     f"{name}: queue held behind parked CI blocker #{parked}",
                                     held, name, parked)
                    else:       # closed unbuilt: no board card moves to announce it
                        _parked_ping(ctx, f"ci_blocker_closed_ping:{name}:{parked}",
                                     f"{name}: queue held behind CI blocker #{parked}, {stalled}",
                                     f"{held}. Reopen #{parked} and finish it; the hold also "
                                     "ends once CI on the base branch is green.",
                                     name, parked, card=False)
                continue
            if led.get_kv(f"unpushed_worktree:{name}#{it['number']}"):
                ctx.hold("unpushed_work", project=name, number=it["number"])
                continue  # Finished commits wait in a kept worktree: retry the push, never relaunch.
            kids = led.open_children(name, it["number"])
            if kids:
                ctx.hold("open_children", project=name, number=it["number"], on=kids)
                _observe(ctx, p, "build", it, "open_children")
                continue
            sorted_at = parse(it["sorted_at"])
            if sorted_at and led.now() - sorted_at < timedelta(minutes=p["settle_minutes"]):
                ctx.hold("settling", project=name, number=it["number"],
                         until=iso(sorted_at + timedelta(minutes=p["settle_minutes"])))
                _observe(ctx, p, "build", it, "settling")
                continue
            deps = [d for d in json.loads(it["depends"] or "[]")
                    if dependency_target(d, name, enabled) not in done]
            if deps:
                cur = led.item(name, it["number"])
                if cur is not None and cur["state"] != "ready":
                    continue
                cycle_items = _detect_cycle(led, name, enabled)
                if cycle_items and it["number"] in cycle_items:
                    members = cycle_items[it["number"]]
                    newest_in_cycle = max(
                        members,
                        key=lambda n: (
                            parse(row_get(led.item(name, n), "state_changed_at"))
                            or datetime.min.replace(tzinfo=timezone.utc),
                            n,
                        ),
                    )
                    other_members = [f"#{n}" for n in members if n != newest_in_cycle]
                    question = (
                        f"Dependency cycle detected involving #{newest_in_cycle}"
                        + (f" and {', '.join(other_members)}" if other_members else "")
                        + ". Please resolve by removing the reverse dependency."
                    )
                    ctx.hold("cycle_detected", project=name, number=newest_in_cycle,
                             on=other_members)
                    if not ctx.dry_run:
                        led.set_state(
                            name, newest_in_cycle, "needs_you",
                            f"dependency cycle with {', '.join(other_members)}",
                            question=question, sorted_at=None,
                        )
                        _parked_ping(
                            ctx,
                            f"cycle_detected:{name}:{'-'.join(str(n) for n in members)}",
                            f"{name}: dependency cycle detected (#{newest_in_cycle})",
                            question,
                            name, newest_in_cycle,
                        )
                    ctx.say(f"{name}#{newest_in_cycle}: held due to dependency cycle")
                    if newest_in_cycle == it["number"]:
                        continue

                ctx.hold("deps", project=name, number=it["number"], on=deps)
                for dep in deps:
                    target = dependency_target(dep, name, enabled)
                    item = led.item(*target) if target else None
                    if item is not None and item["state"] in ci_blockers.PARKED_STATES:
                        dep_project, dep_number = target
                        _parked_ping(ctx,
                                     f"dep_parked_ping:{name}#{it['number']}:{dep_project}#{dep_number}",
                                     f"{name} #{it['number']} held behind parked dependency #{dep_number}",
                                     f"{dep_project}#{dep_number} is {item['state']}.", name, it['number'])
                _observe(ctx, p, "build", it, "deps")
                continue
            work.append((p, "build", it))
    return work


def _headroom(ctx, role, per_group, busy, burst_lines=None, account=config.DEFAULT_ACCOUNT):
    """Routing platforms for `role` that could take a new run right now:
    enabled, under its quota_group's max_runs (shared across every variant of
    a platform slot, D21/#420), reachable and under its soft lines. Burst
    lines (D23) raise Claude's soft lines when a window is about to reset.
    The peak window (D22) removes Claude platforms from headroom entirely while
    it's active, so the `sorts_wait` logic stays right: a sort that would pick
    Claude must not be counted as having a free builder available.
    """
    cfg, led = ctx.cfg, ctx.led
    peak_active, _ = router.peak_state(cfg, led)
    free = []
    for name in router.candidates(cfg, role, burst_lines=burst_lines, account=account):
        pc = cfg["platforms"][name]
        group = pc.get("quota_group", name)
        if name in busy or per_group.get(group, 0) >= pc.get("max_runs", 1):
            continue
        if peak_active and pc.get("kind") == "claude":
            continue
        claude_lines = burst_lines if pc.get("kind") == "claude" else None
        if router.usage_state(led, name, pc, burst_lines=claude_lines)[0] != "ok":
            continue
        free.append(name)
    return free


def area_of(labels_json):
    """The item's `area:<name>` label, or None (soft mutual exclusion, D6):
    items sharing an area aren't run concurrently, even though neither blocks
    the other's `depends`."""
    try:
        labels = json.loads(labels_json or "[]")
    except json.JSONDecodeError:
        return None
    for label in labels:
        if label.startswith("area:"):
            return label.split(":", 1)[1]
    return None


def files_of(files_json):
    """The item's planned file list, parsed from its `## Plan` section's
    `Files:` line at sync time (`gh.files_of`, mahler#210) — mechanical
    mutual exclusion alongside `area_of`'s label-based one: two items whose
    planned files intersect aren't run concurrently, even when neither
    carries an `area:` label. `area:` stays as a manual override for overlap
    the file list doesn't capture."""
    try:
        return json.loads(files_json or "[]")
    except json.JSONDecodeError:
        return []


needs_plan = router.needs_plan


def _init_schedule_state(ctx, projects):
    """Collect all mutable scheduling state before the main loop.

    Returns a dict with: total, in_project, per_group, busy, tiers,
    busy_areas, busy_files, in_flight, hot, burst_lines.
    """
    led, cfg = ctx.led, ctx.cfg
    active = led.active_runs()
    in_project, per_group = {}, {}
    for r in active:
        if r["role"] != "sort":      # sorts take no project build slot (D19)
            in_project[r["project"]] = in_project.get(r["project"], 0) + 1
        group = cfg["platforms"].get(r["platform"], {}).get("quota_group", r["platform"])
        per_group[group] = per_group.get(group, 0) + 1
    busy = busy_platforms(cfg, active)
    busy |= {r["platform"] for r in active if model_availability.probe_pending(led, r["platform"])}
    # concurrency.by_tier (mahler#200): a finer-grained cap layered under
    # `total` — tracked as a running list of tiers so it can be recomputed
    # after each start this pass, same as the quota-group busy set below.
    tiers = [router.tier_of(cfg["platforms"][r["platform"]])
             for r in active if r["platform"] in cfg["platforms"]]
    busy |= tier_budget_busy(cfg, tiers)

    # area: label collision (D6): items sharing an area within a project
    # aren't run concurrently. File paths are project-local too (mahler#231).
    # Planned-file collision (mahler#210): same idea, mechanical — seed
    # busy_files from the same running/verifying items' `## Plan` Files: list.
    busy_areas = defaultdict(set)
    busy_files = defaultdict(set)
    for r in active:
        r_item = led.item(r["project"], r["number"])
        if r_item:
            area = area_of(row_get(r_item, "labels", "[]"))
            if area:
                busy_areas[r["project"]].add(area)
            busy_files[r["project"]].update(files_of(row_get(r_item, "files", "[]")))

    # a finished build keeps its project's build slot until it merges (D19)
    in_flight = {}
    dep_waits = {}        # project -> {verifying number: {pending CI-blocker deps}}
    claims = defaultdict(list)  # project -> [(verifying number | None, area, files)]
    for r in active:
        r_item = led.item(r["project"], r["number"])
        if r_item:
            claims[r["project"]].append((
                None, area_of(row_get(r_item, "labels", "[]")),
                files_of(row_get(r_item, "files", "[]"))))
    for p in projects:
        verifying = review_stall.verifying_items(led, p["name"])
        in_flight[p["name"]] = len(verifying)
        dep_waits[p["name"]] = {}
        for it in verifying:
            claims[p["name"]].append((
                it["number"], area_of(row_get(it, "labels", "[]")),
                files_of(row_get(it, "files", "[]"))))
            waits_on = set(ci_blockers.pending(led, p["name"], it["number"]))
            if waits_on:
                dep_waits[p["name"]][it["number"]] = waits_on
        # ...and from verifying items too: a merged-but-unverified change
        # still holds its area against a race with a moving base (D19).
        for it in verifying:
            area = area_of(row_get(it, "labels", "[]"))
            if area:
                busy_areas[p["name"]].add(area)
            busy_files[p["name"]].update(files_of(row_get(it, "files", "[]")))

    hot = {}
    for p in projects:
        hot[p["name"]] = False
        if p.get("hot_hold") and ctx.hot_hold:
            window = timedelta(minutes=p["hot_hold_minutes"])
            last = presence.hot_hold_activity(
                led, p["name"], p["path"], window, retire=not ctx.dry_run)
            hot[p["name"]] = bool(last and led.now() - last < window)

    burst_lines = compute_burst(ctx, projects)
    return {"total": len(active), "in_project": in_project, "per_group": per_group,
            "busy": busy, "tiers": tiers, "busy_areas": busy_areas,
            "busy_files": busy_files, "in_flight": in_flight, "hot": hot,
            "dep_waits": dep_waits, "claims": claims, "burst_lines": burst_lines, "probe_led": led}


def _order_candidates(ctx, work, st, projects):
    """Deterministic sort: timed project boost → background (last) → priority → scarcity →
    configured priority projects → oldest state_changed_at."""
    cfg = ctx.cfg
    # each account has its own builders, so "a sort must not eat the last
    # builder" is judged per account (D25); a multi-account project competes
    # in every bucket it can draw from (D26)
    buckets = {acct for p in projects for acct in config.accounts_of(p)}

    def _headroom_groups(account):
        # _headroom lists available platform *variants*; several variants of
        # the same platform can share one quota_group slot (D21/#420), so
        # counting variants overstates capacity — dedupe to distinct groups
        # before judging whether a sort would take the last builder.
        free = _headroom(ctx, "sort", st["per_group"], st["busy"],
                         st["burst_lines"], account)
        return {cfg["platforms"][name].get("quota_group", name) for name in free}

    sorts_wait = {acct: len(_headroom_groups(acct)) <= 1 for acct in buckets}
    priority_projects = cfg.get("scheduling", {}).get("priority_projects", ["mahler"])
    boost = ctx.led.priority_boost()
    boosted_project = boost["project"] if boost else None

    from . import work_order
    work_order.order_candidates(work, priority_projects, boosted_project, sorts_wait)


def reconcile_priority_boost(ctx):
    """Expire timed project priority once per tick, even without candidates."""
    try:
        ctx.led.expire_priority_boost()
    except Exception as exc:
        ctx.say(f"couldn't reconcile project priority boost — {exc}")


def _check_eligible(ctx, p, role, it, st):
    """Per-candidate eligibility gates: capacity, in-flight slot, hot hold,
    area/file collision, lease, remote-error.

    Returns (eligible, area, item_files) — eligible is False when the
    candidate is ineligible (a hold or skip was emitted).  area and
    item_files are passed through to _account_start on success.
    """
    led, name, n = ctx.led, p["name"], it["number"]
    if role != "sort" and st["in_project"].get(name, 0) >= p["max_parallel"]:
        if name not in st["said"]:
            st["said"].add(name)
            holders = [{"number": r["number"], "label": router.lease_label(led, lease)}
                       for r in led.active_runs() if r["project"] == name
                       if (lease := led.lease(name, r["number"])) and lease["capacity"]]
            detail = ("; ".join(h["label"] for h in holders)
                      or f"{st['in_project'].get(name, 0)} running or planned")
            ctx.say(f"{name}: at capacity ({detail})")
            ctx.hold("capacity", project=name, max_parallel=p["max_parallel"],
                     holders=holders)
        _observe(ctx, p, role, it, "project_slots")
        return False, None, []
    # A verifying item held on a recorded CI-blocker dependency doesn't hold
    # the in-flight gate, or its area/file claims, against that dependency's
    # own build (mahler#2253): otherwise the two wait on each other forever.
    exempt = ({a for a, deps in st["dep_waits"].get(name, {}).items() if n in deps}
              if role == "build" else set())
    if role == "build" and st["in_project"].get(name, 0) + st["in_flight"][name] - len(exempt) >= p["max_parallel"]:
        if name not in st["said"]:
            st["said"].add(name)
            ctx.say(f"{name}: builds wait — {st['in_flight'][name]} finished change(s) "
                    "not merged yet")
            ctx.hold("slot", project=name, verifying=[
                v["number"] for v in led.items(name, ["verifying"])])
        _observe(ctx, p, role, it, "in_flight")
        return False, None, []
    # Hot hold (D6 layer 2): no new *code-writing* starts while an
    # untracked Claude session is active in the project — running work
    # continues, and the hold lifts hot_hold_minutes after the last
    # detected edit (mtime for unknown transcripts). Sorts are read-only triage (no worktree, no
    # files) and fixes repair an item already in flight, so neither
    # competes with the human's work; only builds are gated.
    if role == "build" and st["hot"][name]:
        ctx.say(f"{name}#{n}: hot hold — a Claude session is active in this project")
        ctx.hold("hot_hold", project=name, number=n)
        _observe(ctx, p, role, it, "hot_hold")
        return False, None, []
    busy_areas, busy_files = st["busy_areas"][name], st["busy_files"][name]
    if exempt:
        kept = [c for c in st.get("claims", {}).get(name, []) if c[0] not in exempt]
        busy_areas = {a for _, a, _f in kept if a}
        busy_files = {f for _, _a, fs in kept for f in fs}
        ctx.say(f"{name}#{n}: in-flight slot waived — "
                f"{', '.join('#%d' % a for a in sorted(exempt))} waiting on it")
    area = area_of(row_get(it, "labels", "[]")) if role in ("build", "fix") else None
    if area and area in busy_areas:
        ctx.say(f"{name}#{n}: waiting — area:{area} already in progress")
        ctx.hold("area", project=name, number=n, area=area)
        _observe(ctx, p, role, it, "area")
        return False, None, []
    item_files = files_of(row_get(it, "files", "[]")) if role in ("build", "fix") else []
    file_overlap = set(busy_files).intersection(item_files)
    if file_overlap:
        ctx.say(f"{name}#{n}: waiting — files already in progress: "
                f"{', '.join(sorted(file_overlap))}")
        ctx.hold("files", project=name, number=n, files=sorted(file_overlap))
        _observe(ctx, p, role, it, "files")
        return False, None, []
    if led.lease(name, n):
        return False, None, []
    remote_error = getattr(led, "remote_error", lambda _project: None)(name)
    if remote_error:
        ctx.say(f"{name}: canonical lease host unavailable — project skipped this tick")
        ctx.hold("lease_host", project=name)
        _observe(ctx, p, role, it, "lease_host")
        return False, None, []
    return True, area, item_files


def _route_inputs(it, role):
    """-> (routing_role, pin, effective_min_tier, effective_size) for one candidate."""
    size = _size_label(it)
    routing_role = "plan" if (role == "sort" and needs_plan(row_get(it, "labels", "[]"))) else role
    pin = it["pin"] if role in ("build", "fix", "sort", "plan") else None
    effective_min_tier = (max(row_get(it, "esc_tier", 0),
                              router.risk_min_tier(row_get(it, "title", "")))
                          if role in ("build", "fix", "sort", "plan") else 0)
    effective_size = size
    if role in ("build", "fix") and effective_min_tier >= 2 and effective_size == "s":
        effective_size = "m"
    return routing_role, pin, effective_min_tier, effective_size


_HOST_PROBLEM_LIMIT = 2


def _end_launch_failure(ctx, project, n, item, run_id, lease, prep, pol, outcome, event_detail):
    """Shared cleanup for a launch that never got a pid: release the lease,
    clean up the worktree, end the run, record the failure, and count it
    toward launch_health."""
    led = ctx.led
    runner.reap_run(run_id)
    runner.cleanup_cli_state(ctx, project, run_id)
    if prep is not None:
        branch = prep.get("branch")
        own_branch = (branch if branch and branch.endswith(f"-r{run_id}") else None)
        try:
            reaped = runner.remove_worktree(
                pol["path"], prep.get("worktree"), own_branch, runner.worktree_root(pol))
            runner.log_reaped_worktree_processes(
                ctx, {"id": run_id, "project": project, "number": n}, reaped)
        except Exception as cleanup_error:    # noqa: BLE001 — preserve launch error
            ctx.say(f"{project}#{n}: launch cleanup failed — {cleanup_error}")
    led.release(project, n, holder=f"run:{run_id}")
    led.update_run(run_id, status="ended", outcome=outcome[:300],
                   ended_at=iso(led.now()))
    led.event("launch_failed", project, n, event_detail[:500])
    ctx.say(f"{project}#{n}: launch failed — {event_detail}")
    launch_health.failed(ctx, project, n, run_id, Exception(event_detail))
    _item_launch_backoff(ctx, project, n, item, Exception(event_detail))


def _report_host_problem(ctx, project, n, operation, path):
    """Track stalled operations across projects, items and consecutive ticks."""
    led = ctx.led
    key = "host_problem"
    now = led.now()
    try:
        records = json.loads(led.get_kv(key) or "{}")
    except ValueError:
        records = {}
    rec = records.get(operation, {})
    tick_id = getattr(ctx, "tick_id", None)
    last_tick = rec.get("last_tick")
    if tick_id is None or last_tick != tick_id:
        consecutive = tick_id is None or (isinstance(tick_id, int)
                                           and isinstance(last_tick, int)
                                           and last_tick == tick_id - 1)
        rec["count"] = rec.get("count", 0) + 1 if consecutive else 1
        rec["last_tick"] = tick_id
    rec["last_path"] = path
    rec["last_at"] = iso(now)
    records[operation] = rec

    if rec["count"] >= _HOST_PROBLEM_LIMIT and not ctx.dry_run and not rec.get("alerted"):
        rec["alerted"] = iso(now)
        led.set_kv(key, json.dumps(records))
        ctx.ping(
            f"Launch stalled on {project}#{n} — host problem",
            (f"The same filesystem operation stalled on {_HOST_PROBLEM_LIMIT} "
             f"consecutive ticks: {operation} on {path}. "
             "Check the Mac mini screen for a macOS permission dialog "
             "(e.g. removable-volume access). No platform is being held "
             "for this; launches resume once the stall clears."),
            project=project, number=n, tags="warning")
    else:
        led.set_kv(key, json.dumps(records))


def _clear_host_problem(ctx):
    """A launch succeeded: drop host-problem tracking for the host."""
    ctx.led.set_kv("host_problem", "")


def _diagnose(ctx, p, role, it, st):
    """Read-only per-platform eligibility, or None if the diagnosis itself failed."""
    routing_role, pin, min_tier, size = _route_inputs(it, role)
    try:
        return router.diagnose(ctx.cfg, ctx.led, p, routing_role, pin, st["busy"], size=size,
                               burst_lines=st["burst_lines"], min_tier=min_tier)
    except Exception as e:                       # noqa: BLE001 — telemetry only
        ctx.say(f"{p['name']}#{it['number']}: capacity diagnosis failed — {e}")
        return None


def _route(ctx, p, role, it, st):
    """Routing decision: returns (platform, explore, effective_size) or
    (None, False, None) when no platform is available."""
    cfg, led, name, n = ctx.cfg, ctx.led, p["name"], it["number"]
    routing_role, pin, effective_min_tier, effective_size = _route_inputs(it, role)

    # D26: route within the project's declared accounts: fallback
    # order, equal round-robin, or an explicit cross-account priority.
    platform = router.explore_for_project(
        cfg, led, p, it, routing_role, st["busy"], size=effective_size,
        scorecard_rows=getattr(ctx, "scorecard_rows", None),
        burst_lines=st["burst_lines"], min_tier=effective_min_tier)
    explore = platform is not None
    reasons = []
    if explore:
        ctx.say(f"{name}#{n}: trying {platform} ({routing_role} exploration)")
    else:
        platform, reasons = router.pick_for_project(
            cfg, led, p, routing_role, pin, st["busy"], size=effective_size,
            scorecard_rows=getattr(ctx, "scorecard_rows", None),
            burst_lines=st["burst_lines"], min_tier=effective_min_tier, item=it)
    _observe(ctx, p, role, it, *(() if platform else ("no_platform",)),
             diag=_diagnose(ctx, p, role, it, st), effective_size=effective_size,
             required_tier=effective_min_tier)
    if not platform:
        ctx.hold("no_platform", project=name, number=n, role=routing_role,
                 size=effective_size or "m", blockers=router.reason_groups(reasons))
        if routing_role == "plan":
            ctx.say(f"{name}#{n}: waits for planning (routing.plan) — {'; '.join(reasons)}")
        else:
            ctx.say(f"{name}#{n}: no platform for {role} — {'; '.join(reasons)}")
        return None, False, None
    return platform, explore, effective_size


def _account_start(cfg, platform, name, area, item_files, st, role="build"):
    """Update quota-group, tier, project, area, and file occupancy after a
    successful (or dry-run) start — one place for all post-start bookkeeping."""
    st["total"] += 1
    if role != "sort":
        st["in_project"][name] = st["in_project"].get(name, 0) + 1
    if area:
        st["busy_areas"][name].add(area)
    st["busy_files"][name].update(item_files)
    st.setdefault("claims", defaultdict(list))[name].append((None, area, list(item_files)))
    group = cfg["platforms"][platform].get("quota_group", platform)
    st["per_group"][group] = st["per_group"].get(group, 0) + 1
    if st["per_group"][group] >= cfg["platforms"][platform].get("max_runs", 1):
        for pname in cfg["platforms"]:
            if cfg["platforms"][pname].get("quota_group", pname) == group:
                st["busy"].add(pname)
    if st.get("probe_led") is not None and model_availability.probe_pending(st["probe_led"], platform):
        st["busy"].add(platform)  # one classification launch after a legacy hold
    st["tiers"].append(router.tier_of(cfg["platforms"][platform]))
    st["busy"] |= tier_budget_busy(cfg, st["tiers"])


def _observe_pin_block(ctx, p, it, st):
    """Persist hard pin waits independently of available launch slots (D25)."""
    if ctx.dry_run:
        return
    led, name, n, pin = ctx.led, p["name"], it["number"], it["pin"]
    reason = None
    pc = ctx.cfg["platforms"].get(pin) if pin else None
    if pin:
        if pc is None:
            reason = "platform is not configured"
        elif not pc.get("enabled", True):
            reason = "platform is disabled"
        elif config.account_of(pc) not in config.accounts_of(p):
            reason = (f"platform account {config.account_of(pc)} is not allowed "
                      "by this project's account policy")
        else:
            state, detail = router.usage_state(led, pin, pc, st["burst_lines"])
            if state in ("hard", "no_credit", "blocked"):
                reason = f"{state}: {detail}"

    prefix = f"pin-blocked:{name}#{n}:"
    alert_prefix = f"pin-blocked-alerted:{name}#{n}:"
    # Remove the previous pin's episode, or all tracking on recovery/removal.
    for base in (prefix, alert_prefix):
        led.con.execute(
            "DELETE FROM kv WHERE substr(key, 1, ?) = ? AND key != ?",
            (len(base), base, base + pin if reason else ""))
    if not reason:
        return
    key, alert_key = prefix + pin, alert_prefix + pin
    since = led.get_kv(key)
    if not since:
        since = iso(led.now())
        led.set_kv(key, since)
    if led.now() - parse(since) < timedelta(hours=4):
        return
    delivered = json.loads(led.get_kv(alert_key) or "{}")
    message = (
        f"{name}#{n} has waited at least 4 hours for pinned platform {pin}: {reason}. "
        "Resolve the refusal (for API credits, confirm an active grant with "
        f"`mahler grant`; for disabled platforms, enable the platform; for quotas, "
        f"wait for recovery), or remove the `platform:{pin}` label to allow "
        "normal routing within the project's allowed accounts. The pin is unchanged.")
    # Include the episode so a later, distinct block can get its own comment.
    marker = f"<!-- mahler:pin-blocked:{pin}:{since} -->"
    if not delivered.get("comment"):
        try:
            gh = ctx.gh(name)
            if not gh.find_comment(n, marker):
                gh.comment(n, "<!-- mahler:agent -->\n<!-- mahler:pin-blocked -->\n"
                           + marker + "\n" + message)
            delivered["comment"] = True
            led.set_kv(alert_key, json.dumps(delivered))
        except Exception as e:  # notification failure must not break scheduling
            ctx.say(f"{name}#{n}: pinned-platform comment failed — {e}")
    if not delivered.get("ping"):
        try:
            ctx.ping(f"Pinned platform blocked — {name} #{n}", message,
                     project=name, number=n, tags="warning")
            delivered["ping"] = True
            led.set_kv(alert_key, json.dumps(delivered))
        except Exception as e:
            ctx.say(f"{name}#{n}: pinned-platform ping failed — {e}")


def _background_yield(ctx, p, role, it, rule, **data):
    """Record a background project's capacity hold (#1955): telemetry only."""
    ctx.hold("background_yield", project=p["name"], number=it["number"], rule=rule, **data)
    _observe(ctx, p, role, it, "background_yield")


def _background_margin_ok(ctx, platform, st):
    """True unless a fresh percentage window is within the background margin of
    its soft line. Free-cost routes are exempt; a D23 burst uses its soft line
    as-is. Stale/unknown readings are left to the router's own gates."""
    pconf = ctx.cfg["platforms"][platform]
    if router.cost_class(pconf) == "free":
        return True
    led = ctx.led
    margin = ctx.cfg.get("scheduling", {}).get("background_quota_margin", 20)
    burst = router.platform_burst(platform, pconf, st["burst_lines"])
    usage = led.usage(platform)
    for w in router.target_windows(led, platform, pconf):
        u = usage.get(w)
        if not u or "used_pct" not in u:
            continue
        soft, _hard = router.effective_lines(led, platform, pconf, w, st["burst_lines"])
        if u["used_pct"] >= (soft if burst and w in burst else soft - margin):
            return False
    return True


def _ship_hold(ctx, p, role, it, rule, held, skipped):
    """Keep a sort or plan-check waiting for a reserved fix or review slot."""
    ctx.hold("ship_reserved", project=p["name"], number=it["number"], rule=rule,
             reserved=[f"{e['project']}#{e['number']}" for e in held])
    _observe(ctx, p, role, it, "ship_reserved")
    skipped.append((p, role, it))


def _route_beside_ship(ctx, p, role, it, st, held, cap, skipped):
    """_route, leaving `held` slots and their platform slots free for the fixes
    and reviews `ship` is about to start (DESIGN D63). Only sorts and
    plan-checks yield; a candidate kept waiting is added to `skipped`."""
    if not held or role not in ship_reserve.YIELDING_ROLES:
        return _route(ctx, p, role, it, st)
    rule = ship_reserve.blocked_by(ctx.cfg, st, held, p["name"], p["max_parallel"], cap)
    if rule:
        ctx.say(f"{p['name']}#{it['number']}: {role} waits — "
                "a fix or review has first claim on the slot")
        _ship_hold(ctx, p, role, it, rule, held, skipped)
        return None, False, None
    view = ship_reserve.with_held(ctx.cfg, st, held)
    platform, explore, effective_size = _route(ctx, p, role, it, view)
    if not platform and view["busy"] != st["busy"]:
        _ship_hold(ctx, p, role, it, "platform", held, skipped)
    return platform, explore, effective_size


def _schedule_background(ctx, background, st, cap, held, skipped, visit=None):
    """Try each background candidate once, after every foreground one (#1955)."""
    cfg = ctx.cfg
    reserve = cfg.get("scheduling", {}).get("background_reserve_slots", 2)
    for p, role, it in background:
        name, n = p["name"], it["number"]
        if st["total"] >= cap:
            return
        if visit:
            visit((p, role, it))
        if not launch_health.allowed(ctx, name, n):
            _observe(ctx, p, role, it, "launch_breaker")
            continue
        if st["total"] + 1 + reserve > cap:
            _background_yield(ctx, p, role, it, "slot_reserve", reserve=reserve)
            continue
        eligible, area, item_files = _check_eligible(ctx, p, role, it, st)
        if not eligible:
            continue
        platform, explore, effective_size = _route_beside_ship(
            ctx, p, role, it, st, held, cap, skipped)
        if not platform:
            continue
        group = cfg["platforms"][platform].get("quota_group", platform)
        if group in st["foreground_groups"]:
            _background_yield(ctx, p, role, it, "quota_group", group=group)
            continue
        if not _background_margin_ok(ctx, platform, st):
            _background_yield(ctx, p, role, it, "quota_margin", platform=platform)
            continue
        if ctx.dry_run:
            ctx.say(f"{name}#{n}: would {role} on {platform}")
        elif not start(ctx, name, it, role, platform, size=effective_size,
                       **_quota_resume_kwargs(ctx, name, it, role, platform),
                       **({"explore": True} if explore else {})):
            capacity.of(ctx).add_blocker(name, n, role, "start_failed",
                                         unknown_platform=platform)
            continue
        _account_start(cfg, platform, name, area, item_files, st, role=role)


def schedule(ctx, projects, *, visit=None, prepared=None, limit=None):
    """Hand out run slots across every project at once (mahler#9).

    Order: priority first; then ready builds before inbox sorts when the
    platform a sort would choose is the last one with headroom (sorts must
    not eat a scarce builder); then priority projects (mahler work prioritized
    over other projects, all else being equal); then oldest state_changed_at.
    The ordered list is then dealt round-robin by project — each pass starts
    at most one run per project — so no project waits more than one slot
    behind another. Per-project max_parallel, per-platform max_runs, leases,
    hot hold and the settle/dependency gates all still apply.

    Fixes and reviews that `ship` could start reserve their slots ahead of
    sorts and plan-checks (D63). `limit` is `ship_reserve.backfill`'s second
    call: at most that many starts, with nothing reserved.
    """
    cfg = ctx.cfg
    cap = host_pressure.effective_cap(cfg, ctx.led, ctx)
    from . import work_order
    if prepared is None:
        st = _init_schedule_state(ctx, projects)
        work = _candidates(ctx, projects)
        _order_candidates(ctx, work, st, projects)
    else:
        st, work = prepared
    for p, _role, it in work:
        _observe_pin_block(ctx, p, it, st)

    # Nothing competes for the reservation without a sort or plan-check waiting.
    held = []
    if limit is not None:
        cap = min(cap, st["total"] + limit)
    elif any(role in ship_reserve.YIELDING_ROLES for _p, role, _it in work):
        held = ship_reserve.reservations(ctx, projects, st)
    skipped = []             # sorts and plan-checks a reservation kept waiting
    st["said"] = set()       # projects already told they're at capacity
    st["foreground_groups"] = set()   # quota groups foreground routing selected
    candidates = list(work)
    # Background projects (#1955) only get what the finite foreground set leaves.
    background = [c for c in work if c[0].get("background")]
    work = [c for c in work if not c[0].get("background")]
    while work and st["total"] < cap:
        started = set()      # projects that took a slot this pass
        for cand in list(work):
            p, role, it = cand
            name, n = p["name"], it["number"]
            if not launch_health.allowed(ctx, name, n):
                if visit:
                    visit(cand)
                _observe(ctx, p, role, it, "launch_breaker")
                work.remove(cand)
                continue
            if work_order.defer(cand, started):
                continue                    # its next item waits for the next pass
            work.remove(cand)
            if st["total"] >= cap:
                work.clear()
                break
            if visit:
                visit(cand)
            eligible, area, item_files = _check_eligible(ctx, p, role, it, st)
            if not eligible:
                continue
            platform, explore, effective_size = _route_beside_ship(
                ctx, p, role, it, st, held, cap, skipped)
            if not platform:
                continue
            st["foreground_groups"].add(
                cfg["platforms"][platform].get("quota_group", platform))
            if ctx.dry_run:
                ctx.say(f"{name}#{n}: would {role} on {platform}")
            elif not start(ctx, name, it, role, platform, size=effective_size,
                           **_quota_resume_kwargs(ctx, name, it, role, platform),
                           **({"explore": True} if explore else {})):
                capacity.of(ctx).add_blocker(name, n, role, "start_failed",
                                             unknown_platform=platform)
                continue
            _account_start(cfg, platform, name, area, item_files, st, role=role)
            started.add(name)
    if background:
        _schedule_background(ctx, background, st, cap, held, skipped, visit=visit)
    if limit is not None:
        return               # the first pass already recorded who is waiting
    ctx.ship_reservation = (held, skipped, projects) if skipped else None
    if st["total"] >= cap:
        # The global ceiling stopped the loop: still record who was waiting on it.
        for p, role, it in candidates:
            name, n = p["name"], it["number"]
            if capacity.of(ctx).seen(name, n, role) or ctx.led.lease(name, n):
                continue
            if cap < cfg["concurrency"]["total"]:
                pressure = getattr(ctx, "_host_pressure", None) or host_pressure.state(ctx.led)
                ctx.hold("host_pressure", project=name, number=n, effective_cap=cap,
                         total_cap=cfg["concurrency"]["total"], **pressure.get("measured", {}))
                _observe(ctx, p, role, it, "host_pressure")
            else:
                _routing_role, _pin, required_tier, effective_size = _route_inputs(it, role)
                _observe(ctx, p, role, it, "global_slots", diag=_diagnose(ctx, p, role, it, st),
                         effective_size=effective_size, required_tier=required_tier)


LAUNCH_FAIL_LIMIT = 3


def _item_launch_backoff(ctx, project, n, item, error):
    """Back an item off after a launch failure; park it on the third identical one.

    Without this a broken remote retries every tick, then every canary, forever
    (mahler#1523)."""
    led = ctx.led
    key = f"launch_fails:{project}#{n}"
    sig = launch_health.signature(error)
    try:
        rec = json.loads(led.get_kv(key) or "null")
    except ValueError:
        rec = None
    count = rec["count"] + 1 if isinstance(rec, dict) and rec.get("sig") == sig else 1
    led.set_kv(key, json.dumps({"sig": sig, "count": count}))
    cur = led.item(project, n)
    if not cur or cur["state"] not in ("ready", "waiting", "verifying", "working", "plan-check"):
        return
    transient = launch_health.is_transient(error)
    if count >= LAUNCH_FAIL_LIMIT and not transient:
        waits.clear(led, project, n)
        reason = f"launch failed {count} times: {str(error)[:200]}"
        led.set_state(project, n, "parked", reason)
        led.event("launch_parked", project, n, reason)
        ctx.ping(f"Launch failed — {project} #{n}", reason, project=project, number=n,
                 tags="warning", card=True)
        return
    # PR-stage launches (verifying/working) wait too, and resume where they were.
    resume = ("plan-check" if cur["state"] == "plan-check" else
              "verifying" if cur["state"] == "verifying" or cur["state"] == "working" and cur["pr"] else "ready")
    waits.hold(led, project, n, "launch", f"launch failed ({count}/{LAUNCH_FAIL_LIMIT}): "
               f"{str(error)[:200]}", resume=resume)
    wait = waits.load(led, project, n)       # exponential: 15 min, then 30 min, ...
    wait["checks"] = count - 1
    if transient:
        wait["transient"] = True
        count = min(count, LAUNCH_FAIL_LIMIT - 1)
        wait["checks"] = count - 1
    wait["next_at"] = iso(led.now() + waits.backoff(count))
    led.set_kv(waits.key(project, n), json.dumps(wait))


def quota_resume_source(ctx, project, item, role, platform):
    """The quota-stopped run whose saved session `platform` may resume, as
    (source_run, cycle_key), or None to start fresh (mahler#2228).

    Called only after routing chose `platform`: it never makes the router wait
    for the old platform. One quota-resume per run chain; `start` reserves the
    cycle before launch and checks the branch head once the worktree exists."""
    led, n = ctx.led, item["number"]
    src = led.last_run(project, n, roles=("build", "fix"))
    if (not src or src["status"] != "ended" or src["stop_reason"] != "quota"
            or src["role"] != role or src["platform"] != platform
            or not (row_get(src, "session_id") or "").strip()
            or not led.get_kv(f"quota-head:{src['id']}")
            or not platforms.supports_resume(ctx.cfg["platforms"].get(platform, {}))):
        return None
    sort = led.last_run(project, n, roles=("sort",))
    if sort and sort["id"] > src["id"]:
        return None
    sorted_at, ended_at = row_get(item, "sorted_at"), row_get(src, "ended_at")
    if sorted_at and ended_at and parse(sorted_at) > parse(ended_at):
        return None
    cycle = f"quota-resume:{project}#{n}:{src['id']}"
    prior = json.loads(led.get_kv(f"resume-run:{src['id']}") or "{}")
    if led.get_kv(f"{cycle}:resume") or str(prior.get("cycle", "")).startswith("quota-resume:"):
        return None
    return src, cycle


def _quota_resume_kwargs(ctx, project, item, role, platform):
    found = quota_resume_source(ctx, project, item, role, platform) if role in ("build", "fix") else None
    return {"resume_from": found[0]["id"], "resume_cycle": found[1]} if found else {}


def start(ctx, project, item, role, platform, handoff_from=None, size=None, context=None,
          fix_reason="ci", explore=False, resume_from=None, resume_cycle=None):
    from .scheduler import PassBudgetExceeded   # BaseException — lazy import (scheduler imports tick)
    led, pol, n = ctx.led, ctx.policy(project), item["number"]
    if not launch_health.allowed(ctx, project, n):
        return False
    ests = led.estimates()
    est = led.run_estimate(ests, platform, role, size)
    pconf = ctx.cfg["platforms"][platform]
    platform_role = "sort" if role == "design" else role
    effort = platforms.effort_value(pconf, platform_role) or "default"
    routing_role = "plan" if role == "design" or role == "sort" and needs_plan(row_get(item, "labels")) else role
    model = (platforms.credit_model(pconf, routing_role) if pconf.get("api_credits")
             else pconf.get("sort_model" if platform_role == "sort" else "build_model") or pconf.get("model"))
    if cline_free.managed(pconf):
        model = cline_free.choose(ctx.cfg, led, platform_role, size or "s", name=platform,
                                  refresh_list=True, probe=platforms.probe_cline_model)
        if model is None:
            why = ("a broken Cline CLI install" if cline_free.broken_install(led)
                   else "no free model left")
            ctx.say(f"{project}#{n}: {platform} has {why} — not launching")
            return False
    configured_model = model or ""
    if pconf.get("kind") == "codex" and not model:
        model = platforms.codex_default_model(account=config.account_of(pconf), cfg=ctx.cfg)
    run_id = led.create_run(project=project, number=n, role=role, platform=platform,
                            size=size or "m", model=model, configured_model=configured_model, effort=effort,
                            explore=int(explore), routing_role=routing_role,
                            epoch=0, status="running", est_mins=round(est, 2))
    lease, info = led.claim(project, n, f"run:{run_id}", "auto", pol["auto_lease_minutes"],
                            platform=platform, run_id=run_id, capacity=role != "sort",
                            handoff_from=handoff_from)
    if lease is None:
        led.update_run(run_id, status="ended", outcome="not claimed", ended_at=iso(led.now()))
        if "unavailable" in info:
            ctx.say(f"{project}#{n}: canonical lease host unavailable — skipped")
        elif "at_capacity" in info:
            held = ", ".join(router.lease_label(led, row)
                             for row in info["at_capacity"])
            ctx.say(f"{project}#{n}: canonical project capacity held ({held}) — skipped")
            ctx.hold("capacity", project=project, max_parallel=pol["max_parallel"],
                     holders=[{"number": row["number"], "label": router.lease_label(led, row)}
                              for row in info["at_capacity"]])
        else:
            ctx.say(f"{project}#{n}: held by {info['held_by']['holder']} — skipped")
        return False
    if resume_from is not None and resume_cycle:
        record = json.dumps({"source": resume_from, "run": run_id, "cycle": resume_cycle})
        led.set_kv(f"{resume_cycle}:resume", record)
        led.set_kv(f"resume-run:{run_id}", record)
    launch_health.allowed(ctx, project, n, consume=True)
    prep = None
    try:
        prep = runner.prepare(ctx, project, item, role, platform, run_id,
                              epoch=lease["epoch"])
        quota_resume = False
        if resume_from is not None and str(resume_cycle).startswith("quota-resume:"):
            if prep.get("head_sha") and prep["head_sha"] == led.get_kv(f"quota-head:{resume_from}"):
                quota_resume = True
            else:
                # The branch moved (push, catch-up rebase or reset): start fresh.
                led.set_kv(f"{resume_cycle}:resume", None)
                led.set_kv(f"resume-run:{run_id}", None)
                resume_from = None
        if prep.get("head_sha"):
            led.set_kv(f"launch_head:{run_id}", prep["head_sha"])   # finalize: did the run add work?
        led.record_lesson_exposure(project, config.account_of(pconf), run_id,
                                   (prep.get("lessons") or {}).get("safe"))
        if role == "design":
            led.set_kv(prompt.design_input_key(project, n, row_get(item, "pr"), run_id),
                       json.dumps({"head": prep["head_sha"], "evidence": context}))
        text = prompt.build(ctx, project, item, role, platform, prep, context=context,
                            **({"quota_resume": item["branch"] or prep["branch"] or ""}
                               if quota_resume else {}))
        meta = runner.launch(ctx, project, item, role, platform, run_id, lease["epoch"],
                             text, prep, **({"resume_from": resume_from}
                                           if resume_from is not None else {}))
    except PassBudgetExceeded as e:          # BaseException: the pass timer fired
        operation = getattr(e, "operation", "") or "<unknown>"
        _end_launch_failure(ctx, project, n, item, run_id, lease, prep, pol,
                            f"launch failed: pass budget exhausted in {operation}",
                            f"pass budget exhausted in {operation}")
        raise                # keep unwinding so the pass really yields
    except Exception as e:                       # noqa: BLE001 — any launch failure
        runner.reap_run(run_id)
        runner.cleanup_cli_state(ctx, project, run_id)
        if prep is not None:
            branch = prep.get("branch")
            own_branch = (branch if branch and branch.endswith(f"-r{run_id}") else None)
            try:
                reaped = runner.remove_worktree(
                    pol["path"], prep.get("worktree"), own_branch,
                    runner.worktree_root(pol))
                runner.log_reaped_worktree_processes(
                    ctx, {"id": run_id, "project": project, "number": n}, reaped)
            except Exception as cleanup_error:    # noqa: BLE001 — preserve launch error
                ctx.say(f"{project}#{n}: launch cleanup failed — {cleanup_error}")
        conflict = isinstance(e, runner.WorktreeConflict)
        if conflict:
            led.release(project, n, holder=f"run:{run_id}")
            prior = led.item(project, n)["state"]
            if prior not in waits.RESUMES:
                prior = "verifying" if row_get(item, "pr") else "ready"
            other = led.lease(project, n)
            holder = (other["holder"] if other and other["holder"] != CONDUCTOR
                      and not other["holder"].endswith("/conductor") else None)
            waits.hold(led, project, n, "worktree_conflict", str(e), resume=prior,
                       wake={"branch": e.branch, "path": e.path, "holder": holder})
        elif handoff_from:
            restored, _ = led.claim(
                project, n, handoff_from[0], "auto", pol["auto_lease_minutes"],
                capacity=False, handoff_from=(f"run:{run_id}", lease["epoch"]))
            if restored is None:
                # Do not release a canonical slot we could not safely restore;
                # its short lease will expire and shipping will retry.
                ctx.say(f"{project}#{n}: couldn't restore the prior lease after launch failure")
        else:
            led.release(project, n, holder=f"run:{run_id}")
        is_host_problem = isinstance(e, runner._FsTimeout)
        led.update_run(run_id, status="ended", outcome=f"launch failed: {e}"[:300],
                       ended_at=iso(led.now()))
        led.event("launch_failed", project, n, str(e)[:500])
        ctx.say(f"{project}#{n}: launch failed — {e}")
        if conflict:
            pass                     # already waiting on worktree_conflict, no ping (D52)
        elif resume_from is not None and isinstance(e, runner.ResumeUnsupported):
            led.update_run(run_id, stop_reason="resume_rejected")
        elif is_host_problem:
            # Host problem (e.g. os.chmod stalled on an external volume):
            # do not hold the platform via launch_health. Track consecutive
            # stalls and ping once on the second.
            _report_host_problem(ctx, project, n, e.operation, e.path)
        else:
            if not launch_health.failed(ctx, project, n, run_id, e):
                _item_launch_backoff(ctx, project, n, item, e)
        return False
    led.update_run(run_id, epoch=lease["epoch"], **meta)
    led.event("run_start", project, n, {"run": run_id, "role": role, "platform": platform})
    launch_health.succeeded(ctx, project, run_id)
    _clear_host_problem(ctx)
    led.set_kv(f"launch_fails:{project}#{n}", "")
    capacity.of(ctx).launched(project, n, role, run_id, platform)
    ctx.say(f"{project}#{n}: started {role} on {platform} (run {run_id})")
    if role == "build":
        led.set_state(project, n, "working", f"{platform} run {run_id}")
        try:
            ctx.gh(project).comment(n, f"▶︎ **{platform}** started work (run {run_id}) on "
                                       f"branch `{meta['branch']}`.")
        except GHError:
            pass
    elif role == "fix":
        reason = "CI was red"
        state_reason = f"{reason} on PR #{item['pr']}"
        if fix_reason == "review":
            pr_url = f"https://github.com/{pol['repo']}/pull/{item['pr']}"
            reason = ("review found blocking issues "
                      f"(see the review comment on [PR #{item['pr']}]({pr_url}))")
            state_reason = reason
        led.set_state(project, n, "working",
                      f"{platform} fix run {run_id} — {state_reason}")
        try:
            ctx.gh(project).comment(n, f"🔁 **{platform}** started a fix run (run {run_id}) on "
                                       f"branch `{meta['branch']}` — {reason}.")
        except GHError:
            pass
    return True
