"""Review gate and routing (split out of ship.py, mahler#1936).

Decides whether a PR needs the adversarial review and runs that gate: design
follow-ups for protected blockers, review routing and preference, starting
review runs, capacity waits, and stall pings for reviews and fixes that cannot
start. Findings, convergence checks, review exhaustion and review-triggered
fixes live in review_fix.py (mahler#1939). ship.py re-exports these names, so
callers and tests keep using ship.*.
"""

import hashlib
import json
import re
from datetime import timedelta

from . import capacity, host_pressure, issue_drafts, no_change, review, review_stall, router, waits
from .finalize import CAPACITY_STOPS
from .gh import checks_state
from .ledger import CONDUCTOR, iso, parse, row_get
from .tick import busy_platforms


def _ship():
    """ship.py, looked up at call time: no import cycle, and patch.object(ship, ...)
    in tests still reaches the helpers this module borrows from it (start above all)."""
    from . import ship
    return ship


def _review_required(item):
    """DESIGN D11 / BACKLOG's resolved trigger for the adversarial review:
    the default for size:m and size:l items, and anything the same risk
    keywords used for escalation (router.risk_min_tier) flag as touching
    data, migrations, or another high-risk surface — a chore-sized diff with
    none of those signals ships on CI green alone, same as today."""
    labels = json.loads(row_get(item, "labels", "[]"))
    size = next((l.split(":", 1)[1] for l in labels if l.startswith("size:")), None)
    if size in ("m", "l"):
        return True
    return router.risk_min_tier(row_get(item, "title", "")) > 0


def _format_design_plan(plan):
    """Format a finite design plan into actionable instructions for a fix run."""
    summary = (plan.get("summary") or "").strip()
    files = plan.get("files") or []
    steps = plan.get("steps") or []
    tests = (plan.get("tests") or "").strip()
    lines = []
    if summary:
        lines.append(f"Summary: {summary}\n")
    if files:
        lines.append("Affected files:")
        lines.extend(f"- {f}" for f in files)
        lines.append("")
    if steps:
        lines.append("Ordered implementation steps:")
        lines.extend(f"{i}. {s}" for i, s in enumerate(steps, 1))
        lines.append("")
    if tests:
        lines.append(f"Verification:\n{tests}")
    return "\n".join(lines).strip()


_PROTECTED_CATEGORIES = {"security", "done-when", "data-loss", "credential", "credentials", "secret"}
_PROTECTED_PROSE = re.compile(
    r"\[blocking\s*/\s*(security|data[\s_-]*loss|credentials?|secrets?)\s*\]"
    r"|\[blocking(?:\s*/[^\]]*)?\][\s:(]*done[\s-]*when", re.I)


def _is_protected_blocker(finding):
    """Return True if a finding is explicitly classified as a protected blocker.

    Protected blockers (security, unsatisfied Done-when, or data loss) cannot
    enter the design follow-up merge path (DESIGN D18, Rule 6).
    """
    if not isinstance(finding, dict):
        return False
    category = re.sub(r"[\s_]+", "-", str(finding.get("category") or "").strip().lower())
    if category in _PROTECTED_CATEGORIES:
        return True
    if (finding.get("done_when") and str(finding.get("done_when")).strip()) or (
            finding.get("done-when") and str(finding.get("done-when")).strip()):
        return True
    pb = finding.get("protected_blocker")
    if pb is True or (isinstance(pb, str) and re.sub(r"[\s_]+", "-", pb.strip().lower()) in {
            "true", "yes"} | _PROTECTED_CATEGORIES):
        return True
    severity = re.sub(r"[\s_]+", "-", str(finding.get("severity") or "").strip().lower())
    if severity in _PROTECTED_CATEGORIES:
        return True
    return False


def _handle_design_followups(ctx, project, item, pr, view, sha, design_record, info, required=None,
                             owner_approved=False):
    """Handle followups disposition from a completed design run (issue #715).

    Returns True if handled (either queued for merge or waiting on filing),
    False if rejected (protected blocker present, falling through to fix).
    """
    led, n = ctx.led, item["number"]
    findings = design_record.get("findings", [])
    justification = design_record.get("justification", "")

    # Rule 6: Never accept followups for security, unsatisfied Done-when, or data loss
    if not owner_approved and any(_is_protected_blocker(f) for f in findings if isinstance(f, dict)):
        ctx.say(f"{project}#{n}: PR #{pr} — design followups refused due to protected blocker "
                "(security, Done-when, or data loss); remaining on fix path")
        return False

    review_classified = info.get("classified") or []
    if isinstance(review_classified, list) and not owner_approved:
        if any(isinstance(rf, dict) and rf.get("severity") == "blocking" and _is_protected_blocker(rf)
               for rf in review_classified):
            ctx.say(f"{project}#{n}: PR #{pr} — design followups refused due to protected blocker "
                    "(security, Done-when, or data loss); remaining on fix path")
            return False
    if not owner_approved and not review_classified and _PROTECTED_PROSE.search(str(info.get("findings") or "")):
        ctx.say(f"{project}#{n}: PR #{pr} — design followups refused: review prose has a blocking "
                "protected tag; remaining on fix path")
        return False

    # Ingest findings into reviewresults for deduplicated follow-up filing
    key = f"reviewresults:{project}#{n}"
    records = _kv_json(led, key)
    rid = str(design_record.get("run_id") or f"design-{sha[:8]}")
    if rid not in records:
        rows = []
        for f in findings:
            if isinstance(f, dict):
                f_copy = dict(f)
                f_copy["severity"] = "follow-up"
                marker = hashlib.sha256(json.dumps([project, n, f_copy], sort_keys=True).encode()).hexdigest()
                f_copy["marker"] = f"<!-- mahler:review-follow-up:{marker} -->"
                rows.append(f_copy)
        reason = f"Classified as nonblocking follow-ups by design pass: {justification}"
        records[rid] = {
            "run_id": design_record.get("run_id"),
            "sha": sha,
            "pr": pr,
            "findings": rows,
            "text": justification,
            "reason": reason,
        }
        led.set_kv(key, json.dumps(records))

    # File deduplicated follow-ups
    if not review.file_followups(ctx, project, item):
        ctx.say(f"{project}#{n}: PR #{pr} — filing design follow-up issues pending")
        return True

    # Post classification reason as PR evidence if not already posted
    evidence_key = f"design-evidence:{project}#{n}:{pr}:{sha}"
    if not led.get_kv(evidence_key):
        try:
            ctx.gh(project).comment(
                pr,
                f"Design pass classified remaining review findings as follow-ups on head `{sha[:8]}`:\n\n"
                f"{justification}\n\n"
                "Follow-up issues have been filed. Proceeding to merge."
            )
            led.set_kv(evidence_key, "1")
        except Exception as e:
            ctx.say(f"{project}#{n}: posting design evidence comment skipped — {e}")

    # Merge once current-head review, green CI, and safety gates pass
    _ship()._merge_queued(ctx, project, item, pr, view, required)
    return True


def _maybe_start_design(ctx, project, item, pr, view, sha, info):
    """Route non-converging blocking reviews through a single design pass (issue #715, #1179).

    Returns True if design routing handled the current gate pass (a run was started,
    capacity wait was recorded, or launch was attempted and will be retried),
    False if design routing was not applicable.
    """
    led = ctx.led
    n = item["number"]
    # Do not start design if a design run is already active
    if any(r["project"] == project and r["number"] == n and r["role"] == "design" for r in led.active_runs()):
        return True
    # Avoid duplicate design for the same PR/head
    design_kv_key = f"design:{project}#{n}:{pr}:{sha}"
    if led.get_kv(design_kv_key):
        return False
    if led.q("SELECT 1 FROM kv WHERE key LIKE ? LIMIT 1", (f"design:{project}#{n}:{pr}:%",)):
        return False
    if led.q("SELECT 1 FROM runs WHERE project=? AND number=? AND role='design' AND base_ref=? LIMIT 1",
              (project, n, sha)):
        return False

    # Require review failure round threshold and drift or attempt exhaustion evidence
    pol = ctx.policy(project)
    threshold = pol.get("review_green_rounds", 2)
    rounds = review.window(led, project, n, pr)
    round_num = review.round_number(rounds, sha)
    if round_num < threshold:
        return False

    has_drift = bool(led.get_kv(f"reviewdrift:{project}#{n}:{pr}"))
    explore_failure = _ship()._explored_head(led, project, n)
    fix_key = f"reviewfix:{project}#{n}:{pr}:{sha}"
    attempts = item["attempts"]
    if not led.get_kv(f"{fix_key}:charged"):
        attempts += (0 if explore_failure else 1)
    exhausted = not explore_failure and attempts >= pol["max_attempts"]

    if not (has_drift or exhausted):
        return False

    cfg = ctx.cfg
    active = led.active_runs()
    busy = busy_platforms(cfg, active)
    size = next((l.split(":", 1)[1] for l in json.loads(row_get(item, "labels", "[]"))
                 if l.startswith("size:")), None)
    wait_key = f"design-wait:{project}#{n}"
    capacity = router.capacity_recovery(
        cfg, led, pol, "design", pin=None, busy=busy, size=size,
        burst_lines=ctx.burst_lines, item=item)
    full = len(active) >= host_pressure.effective_cap(cfg, led, ctx)
    if full or not capacity[0] or capacity[2]:
        _capacity_wait(ctx, project, item, wait_key, sha,
                       "every run slot is busy" if full else "no eligible platform for design",
                       "design", (capacity[0], None, None) if full else capacity)
        return True

    # Pick a design platform via routing.plan
    platform, reasons = router.pick_for_project(
        cfg, led, pol, "design", pin=None, busy=busy,
        size=size, burst_lines=ctx.burst_lines, min_tier=0, exclude=(),
        scorecard_rows=getattr(ctx, "scorecard_rows", None), item=item
    )
    if not platform:
        detail = "; ".join(reasons) or "no eligible platform for design"
        ctx.say(f"{project}#{n}: no platform for design pass — {detail}")
        _capacity_wait(ctx, project, item, wait_key, sha, detail, "design", capacity)
        return True

    # Build context: classified findings, prior dispositions, diff/head, issue acceptance criteria, review_context
    review_ctx = review.start_context(ctx, project, item, pr, sha)
    try:
        issue_body = ctx.gh(project).issue_body(n)
    except Exception:
        issue_body = ""
    diff_head = f"PR #{pr} head {sha} — title: {view.get('title','')} — state: {view.get('state','')}"
    context = (
        "Design review routing for non-converging blocking review (issue #715).\n\n"
        f"{diff_head}\n\n"
        "Issue acceptance criteria:\n"
        f"{issue_body}\n\n"
        "Effective review_context (from #713):\n"
        f"{review_ctx}\n\n"
        "Prior review dispositions and classified findings are included above. "
        "Supply design input covering every classified finding in the current PR window, "
        "prior dispositions, current diff/head, and issue acceptance criteria."
    )
    conductor = led.lease(project, n)
    handoff_from = ((CONDUCTOR, conductor["epoch"])
                    if conductor and (conductor["holder"] == CONDUCTOR
                                      or conductor["holder"].endswith("/conductor")) else None)
    head = view.get("headRefName") or item.get("branch")
    ok = _ship().start(ctx, project, {**item, "branch": head, "pr": pr}, "design", platform,
               handoff_from=handoff_from, size=size, context=context)
    if ok:
        led.set_kv(wait_key, "")
        ctx.say(f"{project}#{n}: started design pass on {platform} for non-converging review")
    return True


def reset_review_cycle(led, project, number):
    """Invalidate pre-retry evidence, including late completion of an old run."""
    latest = led.q1("SELECT max(id) AS id FROM runs WHERE project=? AND number=?",
                     (project, number))
    led.set_kv(f"review-cycle:{project}#{number}", str(latest["id"] or 0))
    led.set_kv(f"review:{project}#{number}", None)
    prefix = f"reviewfix:{project}#{number}:"
    for saved in led.q("SELECT key FROM kv WHERE substr(key, 1, ?)=?", (len(prefix), prefix)):
        led.set_kv(saved["key"], None)


def _review_in_cycle(led, project, number, info, *, completed=False):
    boundary = led.get_kv(f"review-cycle:{project}#{number}")
    if boundary is None:
        return True  # Legacy evidence remains usable until an explicit retry.
    run = led.run(info["run_id"]) if info.get("run_id") else None
    return bool(run and run["id"] > int(boundary)
                and run["project"] == project and run["number"] == number
                and run["role"] == "review"
                and (not completed or (run["status"] == "ended"
                     and run["outcome"] in ("REVIEW-PASS", "REVIEW-FAIL"))))


def _review_gate(ctx, project, item, pr, view, required=None):
    """Between CI-green and merge, DESIGN D11's independent review: CI-green
    proves the tests that exist pass, not that the diff is sound, so a
    review run on a platform other than the builder's gates the merge
    alongside it. Low-risk items (`_review_required` false) skip straight to
    `_merge_queued`, same as before this existed."""
    led, n = ctx.led, item["number"]
    if (not _review_required(item)
            and led.get_kv(f"reviewed-pr:{project}#{n}") != str(pr)):
        _ship()._merge_queued(ctx, project, item, pr, view, required)
        return
    if not _ship()._vet_pr_dependencies(ctx, project, item, pr, ctx.gh(project), view):
        return
    sha = view.get("headRefOid") or ""
    key = f"review:{project}#{n}"
    seen = led.get_kv(key)
    info = json.loads(seen) if seen else {}
    if not _review_in_cycle(led, project, n, info,
                            completed=info.get("verdict") in ("pass", "fail")):
        led.set_kv(key, None)
        info = {}
    if checks_state(view.get("statusCheckRollup"), required=required) not in {"green", "none"}:
        return
    status = review.effective_for_item(led, project, n, pr=pr, sha=sha)
    if status in {"pass", "fail"}:
        review.record_green(ctx, project, item, pr, info)
        info = review.apply_dispositions(ctx, project, item, info)
        status = info["verdict"]
        _ship()._review_not_converging(ctx, project, item, pr, view)
    if status == "pass":
        if not review.file_followups(ctx, project, item):
            return
        _ship()._merge_queued(ctx, project, item, pr, view, required)
        return
    if status == "fail":
        if any(r["project"] == project and r["number"] == n and r["role"] == "design"
               for r in led.active_runs()):
            ctx.say(f"{project}#{n}: PR #{pr} — design pass in progress")
            return

        if led.get_kv(f"owner-followups:{project}#{n}") == str(pr):
            history = [r for r in _kv_json_list(led, f"reviewfindings:{project}#{n}")
                       if r.get("pr", pr) == pr]
            classified = next((r["classified"] for r in reversed(history)
                               if isinstance(r.get("classified"), list)), [])
            record = {"disposition": "followups", "run_id": f"owner-{sha[:8]}",
                      "findings": [f for f in classified if isinstance(f, dict)
                                   and f.get("severity") == "blocking"],
                      "justification": "The owner chose to merge with these findings tracked "
                                       "as follow-ups."}
            if record["findings"] and _handle_design_followups(
                    ctx, project, item, pr, view, sha, record, info, required, owner_approved=True):
                return

        pending = issue_drafts.unfiled(led, project, n)
        if pending:
            # Decision 2350: a fix cannot supply links that do not exist yet.
            reason = (f"PR #{pr}: review failed while the conductor still has issue drafts "
                      f"to file ({', '.join(pending)})")
            waits.hold(led, project, n, "issue_drafts", reason, resume="verifying",
                       wake={"pr": pr, "review": sha})
            led.release(project, n, holder=CONDUCTOR)
            return

        design_key = f"design:{project}#{n}:{pr}:{sha}"
        design_record = _kv_json(led, design_key)
        if design_record:
            disposition = design_record.get("disposition")
            if disposition == "followups":
                if _handle_design_followups(ctx, project, item, pr, view, sha, design_record, info, required):
                    return
            elif disposition == "fix":
                consumed = (design_record.get("consumed")
                            or bool(led.get_kv(f"design-consumed:{project}#{n}:{pr}:{sha}")))
                if not consumed:
                    plan = design_record.get("plan")
                    if plan:
                        _ship()._review_triggered_fix(ctx, project, item, pr, view, info.get("findings", ""),
                                              design_plan=plan)
                        return

        if _ship()._maybe_start_design(ctx, project, item, pr, view, sha, info):
            return
        if not _ship()._unchanged_done_review(ctx, project, item, pr, sha, info):
            _ship()._review_triggered_fix(ctx, project, item, pr, view, info.get("findings", ""))
            return
    if any(r["project"] == project and r["number"] == n and r["role"] == "review"
           for r in led.active_runs()):
        ctx.say(f"{project}#{n}: PR #{pr} — independent review in progress")
        return
    _ship()._start_review_run(ctx, project, item, pr, view, sha)


def _kv_json(led, key):
    try:
        value = json.loads(led.get_kv(key) or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _unchanged_done_review(ctx, project, item, pr, sha, info):
    """Consume one durable same-head allowance, before reopening fix accounting.

    Record the exact launched fix and failed verdict, not merely a historical
    DONE. Writing the allowance before invalidation makes interrupted ticks
    replayable; a new verdict can never reuse that allowance.
    """
    led, n = ctx.led, item["number"]
    key = f"reviewfix:{project}#{n}:{pr}:{sha}"
    allowance = f"reviewdone:{project}#{n}:{pr}:{sha}"
    used = _kv_json(led, allowance)
    if used:
        if used.get("verdict") != info:
            return False
    else:
        launched = _kv_json(led, f"{key}:run")
        if not led.get_kv(key) or launched.get("verdict") != info:
            return False
        run = led.last_run(project, n, roles=("build", "fix"))
        if (not run or run["id"] != launched.get("run_id")
                or run["role"] != "fix" or run["status"] != "ended"
                or run["outcome"] != "DONE" or run["stop_reason"]):
            return False
        previous = led.last_run(project, n, roles=("review",))
        led.set_kv(allowance, json.dumps({
            "fix_run": run["id"], "verdict": info,
            "reviewer": previous["platform"] if previous else None}))
    led.set_kv(f"review:{project}#{n}", None)
    ctx.say(f"{project}#{n}: PR #{pr} — fix DONE without a new head; re-reviewing once")
    return True


def _clear_charged_if_fix_completed(led, project, number, key):
    """Reopen a failure cycle after a genuine fix run completed.

    The cycle key and its ``:charged`` marker keep capacity-interrupted fixes
    from spending the attempt budget again. An ended fix that actually ran
    and was not a capacity interruption means the unchanged failing head is
    a new failure cycle and must count normally.
    """
    cycle_ts = led.get_kv(key)
    if not cycle_ts:
        return
    launched = _kv_json(led, f"{key}:run")
    run_id = launched.get("run_id")
    accounted = led.get_kv(f"{key}:accounted")
    if run_id and accounted == str(run_id):
        return
    run = led.q1(
        "SELECT id FROM runs WHERE project=? AND number=? AND role='fix' "
        "AND status='ended' AND ((? IS NOT NULL AND id=?) OR (? IS NULL AND started_at > ?)) "
        "AND outcome IS NOT NULL AND outcome != 'not claimed' "
        "AND outcome NOT LIKE 'launch failed:%' "
        f"AND coalesce(stop_reason, '') NOT IN ({', '.join('?' * len(CAPACITY_STOPS))}, "
        "'resume_rejected') LIMIT 1",
        (project, number, run_id, run_id, run_id, cycle_ts, *CAPACITY_STOPS))
    if run:
        led.set_kv(f"{key}:accounted", str(run["id"]))
        led.set_kv(key, None)
        led.set_kv(f"{key}:charged", None)
        led.set_kv(f"{key}:resume", None)


def _mark_capacity_wait(led, project, item, role):
    # Tie the marker to this particular pause, so a later owner decision cannot
    # inherit it. Question wording is deliberately not part of recovery.
    led.set_kv(f"capacity-stranded:{project}#{item['number']}", json.dumps({
        "role": role, "pr": item["pr"], "at": item["state_changed_at"],
    }))


def migrate_capacity_waits(ctx, project):
    """Recognize the old conductor messages once per project, never heuristically."""
    led = ctx.led
    key = f"capacity-stranded-migrated:{project}"
    if ctx.dry_run or led.get_kv(key):
        return
    for item in led.items(project, ["needs_you"]):
        if not item["pr"]:
            continue
        marker = f"capacity-stranded:{project}#{item['number']}"
        if led.get_kv(marker):
            continue
        pr = item["pr"]
        question = item["question"] or ""
        role = None
        if re.fullmatch(rf"No fix run could start for PR #{pr} after \d+ minutes: .+",
                        question):
            role = "fix"
        elif re.fullmatch(rf"(?:Review waiting[ —:]+)?PR #{pr} is CI-green but no review "
                          rf"could start for over \d+ minutes: .+", question):
            role = "review"
        # #654 already persisted structured escalations before this migration.
        for candidate, prefix in (("fix", "reviewfix-status"), ("review", "review-wait"),
                                  ("design", "design-wait")):
            status = _kv_json(led, f"{prefix}:{project}#{item['number']}")
            if status.get("state") in ("missing_tier", "capacity_wait_expired"):
                # These records predate an explicit pause marker: only adopt
                # the exact question the conductor generated for that role.
                if (question.startswith(f"No configured eligible platform for {candidate} ")
                        or question.startswith(f"{candidate.capitalize()} capacity wait exceeded ")):
                    role = candidate
        if role:
            _mark_capacity_wait(led, project, item, role)
    led.set_kv(key, "1")


def recover_capacity_waits(ctx, project):
    """Drain legacy ``capacity-stranded:`` markers into ``capacity`` waits (D52);
    the route-availability check itself lives in ``waits.WAKES["capacity"]``."""
    if ctx.dry_run:
        return
    led = ctx.led
    for item in led.items(project, ["needs_you"]):
        n = item["number"]
        key = f"capacity-stranded:{project}#{n}"
        marker = _kv_json(led, key)
        if not marker:
            continue
        if (marker.get("role") not in ("fix", "review", "design")
                or marker.get("at") != item["state_changed_at"] or marker.get("pr") != item["pr"]):
            led.set_kv(key, "")
            continue
        try:
            waits.hold(led, project, n, "capacity", item["question"] or f"{marker['role']} capacity",
                       resume="verifying", wake={"role": marker["role"]})
            led.set_kv(key, "")
            ctx.say(f"{project}#{n}: legacy {marker['role']} capacity pause — now waiting")
        except Exception as exc:  # one bad record must not stop other items
            ctx.say(f"{project}#{n}: capacity migration skipped — {exc}")


def _pr_authors(led, project, number):
    """Original builder and every subsequent PR author, newest first."""
    opened = led.q1("SELECT at FROM events WHERE project=? AND number=? AND kind='pr_opened' "
                    "ORDER BY id DESC LIMIT 1", (project, number))
    runs = led.q("SELECT * FROM runs WHERE project=? AND number=? AND role IN ('build','fix') "
                 "AND coalesce(outcome, '') NOT LIKE 'launch failed:%' "
                 "AND coalesce(outcome, '') != 'not claimed' "
                 "AND coalesce(stop_reason, '') != 'resume_rejected' ORDER BY id DESC",
                 (project, number))
    authors = set()
    for run in runs:
        authors.add(run["platform"])
        if opened:
            if (run["started_at"] or "") < opened["at"]:
                break  # include the author of the head that opened the PR
        elif run["role"] == "build":
            break
    return authors - {None}


def _kv_json_list(led, key):
    try:
        v = json.loads(led.get_kv(key) or "[]")
    except ValueError:
        return []
    return [r for r in v if isinstance(r, dict)] if isinstance(v, list) else []


def _review_route(ctx, project, item, sha):
    """Share reviewer independence and risk routing with capacity recovery."""
    led, cfg, n = ctx.led, ctx.cfg, item["number"]
    # A failed/inconclusive review remains the latest run, but it did not
    # produce the PR head. Always fence against the latest builder/fixer so a
    # retry can never let the builder grade its own work (DESIGN D11).
    last = _ship()._code_source(led, project, n, item["branch"])
    if last is None:
        last = led.q1("SELECT * FROM runs WHERE project=? AND number=? "
                      "AND role IN ('build','fix') AND coalesce(stop_reason, '') != 'resume_rejected' "
                      "AND coalesce(outcome, '') NOT LIKE 'launch failed:%' "
                      "AND coalesce(outcome, '') != 'not claimed' ORDER BY id DESC LIMIT 1",
                      (project, n))
    builder_platform = last["platform"] if last else None
    size = next((l.split(":", 1)[1] for l in json.loads(row_get(item, "labels", "[]"))
                 if l.startswith("size:")), None)
    # Risk-based preferences are selected later through ordinary routing gates.
    exclude = {builder_platform} if builder_platform else set()
    dup = _kv_json(led, f"reviewdup:{project}#{n}")
    if (dup.get("sha") == sha and dup.get("reviewer")
            and not led.get_kv(f"reviewdone:{project}#{n}:{item['pr']}:{sha}")):
        exclude.add(dup["reviewer"])     # a repeat finding needs a different reviewer
    exclude |= {r.get("platform") for r in _kv_json_list(led, f"reviewinconclusive:{project}#{n}:{sha}")
                if r.get("platform")}
    # Platforms whose reviews came back without a verdict before a review_inconclusive
    # wait are a soft preference only: avoided when others can review (mahler#1261).
    avoid = {r.get("platform") for r in
             _kv_json_list(led, f"reviewinconclusive-avoid:{project}#{n}:{sha}")} - {None}
    authors = _ship()._pr_authors(led, project, n) | exclude | avoid
    # Prefer independence from every author. If the configured route cannot
    # supply that, the latest author and any mandatory second opinion stay fenced.
    if router.capacity_recovery(cfg, led, ctx.policy(project), "review",
                                size=size, exclude=authors, item=item)[0]:
        exclude = authors
    return None, size, exclude


REVIEW_PIN_WAIT = timedelta(hours=6)
REVIEW_STALL_PING = timedelta(minutes=30)


def _review_preference(ctx, project, item, sha, busy=(), *, persist=False):
    """Resolve the automatic risk preference; diagnostics only read its clock."""
    led, cfg = ctx.led, ctx.cfg
    pin, size, exclude = _ship()._review_route(ctx, project, item, sha)
    route = dict(pin=pin, size=size, exclude=exclude, min_tier=0)
    if led.get_kv(f"reviewescalate:{project}#{item['number']}:{sha}"):
        route["min_tier"] = 2     # repeated inconclusive reviews: ask a stronger reviewer
    key = f"review-pin:{project}#{item['number']}:{item['pr']}:{sha}"
    if (not router.risk_min_tier(row_get(item, "title", ""))
            or router.platform_slot(cfg, "claude") in
            {router.platform_slot(cfg, name) for name in exclude}):
        return route, key, {}, False
    if router.github_read_blocked(cfg["platforms"].get("claude", {}), item):
        # Claude can never serve this item, so waiting for it is pointless: ask
        # now for the strength an expired wait would have required.
        route["min_tier"] = max(route["min_tier"], 2)
        return route, key, {}, False
    # Do not turn a preference into approval, or bypass account/route gates.
    preferred = router.preferred_for_project(
        cfg, led, ctx.policy(project), "review", "claude", busy=busy,
        size=size, burst_lines=ctx.burst_lines, exclude=exclude, item=item)
    if preferred:
        route["pin"] = preferred
        return route, key, _kv_json(led, key), False
    wait = _kv_json(led, key)
    if not wait:
        diag = router.diagnose(cfg, led, ctx.policy(project), "review",
                               busy=busy, size=size, exclude=exclude,
                               burst_lines=ctx.burst_lines)
        wait = {"at": iso(led.now()), "reason": ", ".join(diag.get("claude", ["missing"]))}
        if persist and not ctx.dry_run:
            led.set_kv(key, json.dumps(wait))
    expired = led.now() - parse(wait["at"]) >= REVIEW_PIN_WAIT
    route.update(pin=None if expired else "claude", min_tier=2 if expired else 0)
    return route, key, wait, expired


def launchable(ctx, project, items):
    """(item, route) for each of `items` waiting for a review run that could be
    started (DESIGN D63): a PR head with green CI and no verdict, or a no-change
    claim. `route(busy)` gives the routing arguments, since a reviewer preference
    depends on what is busy. Read-only: ledger evidence, no GitHub calls."""
    from .finalize import REVIEW_INCONCLUSIVE_CAP

    led, out = ctx.led, []
    for item in items:
        n, pr = item["number"], item["pr"]
        if not pr:
            claim = no_change.read(led, project, n)
            sha = claim.get("base_sha")
            if (claim.get("phase") != "waiting" or not sha
                    or claim.get("inconclusive", 0) > REVIEW_INCONCLUSIVE_CAP):
                continue
        else:
            if (row_get(item, "branch") or "").startswith("mahler/snapshot/"):
                continue
            if not _review_required(item) and led.get_kv(f"reviewed-pr:{project}#{n}") != str(pr):
                continue
            ci = _kv_json(led, f"ci:{project}#{n}:{pr}")
            sha = ci.get("sha")
            if ci.get("state") not in ("green", "none") or not sha:
                continue
            info = _kv_json(led, f"review:{project}#{n}")
            status = review.effective_for_item(led, project, n, pr=pr, sha=sha)
            if status == "pending" or (status in ("pass", "fail") and _review_in_cycle(
                    led, project, n, info, completed=True)):
                continue

        def route(busy, item=item, sha=sha):
            if item["pr"]:
                return _review_preference(ctx, project, item, sha, busy)[0]
            pin, size, exclude = _review_route(ctx, project, item, sha)
            tier = 2 if led.get_kv(f"reviewescalate:{project}#{item['number']}:{sha}") else 0
            return {"pin": pin, "size": size, "exclude": exclude, "min_tier": tier}

        out.append((item, route))
    return out


def _start_review_run(ctx, project, item, pr, view, sha):
    """Start DESIGN D11's review run: a different platform from whichever
    one produced this PR's last build/fix run, so the review is a genuine
    second opinion rather than the builder grading its own work."""
    led, cfg, n = ctx.led, ctx.cfg, item["number"]
    pol = ctx.policy(project)
    head = view.get("headRefName") or item["branch"]
    active = led.active_runs()
    busy = busy_platforms(cfg, active)
    if ctx.dry_run or any(r["project"] == project and r["number"] == n for r in active):
        return
    route, pin_key, pin_wait, fallback = _review_preference(
        ctx, project, item, sha, busy, persist=True)
    pin, size, exclude = route["pin"], route["size"], route["exclude"]
    tier = route["min_tier"]
    wait_key, ping_key = f"review-wait:{project}#{n}", f"review-pinged:{project}#{n}"
    capacity = router.capacity_recovery(
        cfg, led, pol, "review", pin, busy, size=size, min_tier=tier,
        burst_lines=ctx.burst_lines, exclude=exclude, item=item)
    full = len(active) >= host_pressure.effective_cap(cfg, led, ctx)
    previous = _kv_json(led, f"reviewdone:{project}#{n}:{pr}:{sha}").get("reviewer")
    platform, reasons, stall_escalation = None, [], None
    due = _stall_due(ctx, project, item, "review")
    if due and not full:
        platform, reasons = router.pick_for_project(
            cfg, led, pol, "review", pin, busy, size=size, min_tier=tier,
            scorecard_rows=getattr(ctx, "scorecard_rows", None), burst_lines=ctx.burst_lines,
            exclude=exclude | ({previous} if previous else set()), item=item)
        if not platform and previous:
            platform, reasons = router.pick_for_project(
                cfg, led, pol, "review", pin, busy, size=size, min_tier=tier,
                scorecard_rows=getattr(ctx, "scorecard_rows", None),
                burst_lines=ctx.burst_lines, exclude=exclude, item=item)
        if not platform:
            platform, reasons, stall_escalation = _stall_soft_candidate(
                ctx, project, item, "review", pin, busy, size, tier,
                exclude | ({previous} if previous else set()))
            if not platform and previous:
                platform, reasons, stall_escalation = _stall_soft_candidate(
                    ctx, project, item, "review", pin, busy, size, tier, exclude)
    if pin_wait and pin and not router.preferred_for_project(
            cfg, led, pol, "review", "claude", busy=busy, size=size,
            burst_lines=ctx.burst_lines, exclude=exclude, item=item):
        if platform:
            pass
        else:
            deadline = parse(pin_wait["at"]) + REVIEW_PIN_WAIT
            recovery = min(capacity[1], deadline) if capacity[1] else deadline
            retry = min(capacity[2], deadline) if capacity[2] else None
            _capacity_wait(ctx, project, item, wait_key, sha, pin_wait["reason"],
                           "review", (["claude"], recovery, retry))
            _stall_ping(ctx, project, item, "review", reasons)
            return
    if not platform and (full or not capacity[0] or capacity[2]):
        _capacity_wait(ctx, project, item, wait_key, sha,
                       "every run slot is busy" if full else "no eligible platform for review",
                       "review", (capacity[0], None, None) if full else capacity, tier)
        if not full:
            _review_wait_followup(ctx, project, item, wait_key, ping_key, pol, pin, busy,
                                  size, tier, exclude, sha, pr)
        _stall_ping(ctx, project, item, "review", reasons)
        return
    # Prefer another reviewer for a metadata-only fix, but never turn that
    # preference into a capacity wait or weaken builder/slot independence.
    if not platform:
        platform, reasons = router.pick_for_project(
            cfg, led, pol, "review", pin, busy, size=size, min_tier=tier,
            scorecard_rows=getattr(ctx, "scorecard_rows", None), burst_lines=ctx.burst_lines,
            exclude=exclude | ({previous} if previous else set()), item=item)
        if not platform and previous:
            platform, reasons = router.pick_for_project(
                cfg, led, pol, "review", pin, busy, size=size, min_tier=tier,
                scorecard_rows=getattr(ctx, "scorecard_rows", None),
                burst_lines=ctx.burst_lines, exclude=exclude, item=item)
    if not platform:
        detail = "; ".join(reasons) or "no eligible platform for review"
        _capacity_wait(ctx, project, item, wait_key, sha, detail, "review", capacity, tier)
        _review_wait_followup(ctx, project, item, wait_key, ping_key, pol, pin, busy,
                              size, tier, exclude, sha, pr, reasons)
        _stall_ping(ctx, project, item, "review", reasons)
        return
    conductor = led.lease(project, n)
    handoff_from = ((CONDUCTOR, conductor["epoch"])
                    if conductor and (conductor["holder"] == CONDUCTOR
                                      or conductor["holder"].endswith("/conductor")) else None)
    if _ship().start(ctx, project, {**item, "branch": head}, "review", platform,
             handoff_from=handoff_from, size=size,
             context=review.start_context(ctx, project, item, pr, sha)):
        led.set_kv(f"review:{project}#{n}", json.dumps({"sha": sha, "pr": pr,
            "run_id": row_get(led.last_run(project, n, roles=("review",)) or {}, "id")}))
        if fallback:
            evidence_key = pin_key + ":launched"
            if not led.get_kv(evidence_key):
                led.event("review_pin_fallback", project, n, json.dumps({
                    "pr": pr, "sha": sha, "pin": "claude", "reason": pin_wait["reason"],
                    "wait_seconds": (led.now() - parse(pin_wait["at"])).total_seconds(),
                    "reviewer": platform,
                }))
                led.set_kv(evidence_key, "1")
        if stall_escalation:
            _stall_escalation_event(ctx, project, item, "review", platform,
                                    *stall_escalation)
        led.set_kv(pin_key, "")
        led.set_kv(wait_key, "")
        led.set_kv(ping_key, "")
    else:
        _stall_ping(ctx, project, item, "review", reasons)


def _review_wait_followup(ctx, project, item, wait_key, ping_key, pol, pin, busy,
                          size, tier, exclude, sha, pr, reasons=None):
    """After a review wait is recorded: note which non-excluded candidates are
    stale so `refresh_usage` re-probes exactly those next tick, and ping the
    owner once when the wait passes REVIEW_STALL_PING. Never widens the
    candidate set (D11 exclusion and free-first routing are untouched)."""
    led, cfg, n = ctx.led, ctx.cfg, item["number"]
    wait = _kv_json(led, wait_key)
    if wait.get("state") not in ("capacity_wait", None) or not wait:
        return
    try:
        stale = router.stale_candidates(cfg, led, pol, "review", pin, busy, size=size,
                                        min_tier=tier, exclude=exclude,
                                        burst_lines=ctx.burst_lines, item=item)
    except Exception as e:                      # noqa: BLE001 — never break the pass
        ctx.say(f"{project}#{n}: stale-candidate lookup failed — {e}")
        stale = []
    if wait.get("stale") != stale:
        led.set_kv(wait_key, json.dumps({**wait, "stale": stale}))
    if review_stall.current(ctx, project):
        return
    if (led.get_kv(ping_key)
            or led.now() - parse(wait["at"]) < REVIEW_STALL_PING):
        return
    if reasons is None:
        try:
            _, reasons = router.pick_for_project(
                cfg, led, pol, "review", pin, busy, size=size, min_tier=tier,
                burst_lines=ctx.burst_lines, exclude=exclude, item=item)
        except Exception:                       # noqa: BLE001
            reasons = []
    groups = "; ".join(f"{kind}: {', '.join(names)}"
                       for kind, names in router.reason_groups(reasons or []).items())
    minutes = int((led.now() - parse(wait["at"])).total_seconds() // 60)
    led.set_kv(ping_key, iso(led.now()))
    target = f"PR #{pr}" if pr else "no-change claim"
    ctx.ping(f"Review waiting {minutes} min — {project} #{n}",
             f"No eligible reviewer for {target} after {minutes} minutes."
             + (f" Blockers — {groups}." if groups else ""),
             project, n, tags="warning,hourglass")


def _capacity_wait(ctx, project, item, status_key, cycle, reason, role,
                   capacity, required_tier=None):
    """Persist a retryable wait; only configuration or unknown backstop escalates."""
    led, n = ctx.led, item["number"]
    if role == "fix":
        led.release(project, n, holder=CONDUCTOR)
    previous = _kv_json(led, status_key)
    at = (previous.get("at") if previous.get("sha") == cycle
          and previous.get("role") in (None, role) else None)
    at = at if router._ts(at) else iso(led.now())
    eligible, recovery, retry = capacity
    state = "capacity_wait" if eligible else "missing_tier"
    hours = ctx.policy(project).get("capacity_wait_max_hours", 24)
    busy = busy_platforms(ctx.cfg, led.active_runs())
    route = {}
    if role == "fix":
        from .ci_failures import fix_route
        route = fix_route(ctx, project, item)
    elif role == "review":
        route, _, _, _ = _review_preference(ctx, project, item, cycle, busy)
    busy_only = bool(eligible and role in ("fix", "review")
                     and router.busy_only_candidate(
                         ctx.cfg, led, ctx.policy(project), role, busy=busy,
                         burst_lines=ctx.burst_lines, item=item, **route))
    pr = row_get(item, "pr")
    target = f"PR #{pr}" if pr else "no-change claim"
    ci = _kv_json(led, f"ci:{project}#{n}:{pr}") if pr else {}
    if eligible and (
            (recovery is None and led.now() - parse(at) >= timedelta(hours=hours))
            or (recovery is not None and recovery - led.now() > timedelta(hours=hours))
    ) and not busy_only:
        state = "capacity_wait_expired"
    led.set_kv(status_key, json.dumps({
        "state": state, "sha": cycle, "at": at, "reason": reason,
        "role": role, "pr": pr, "head": ci.get("sha"),
        "tier": required_tier, "retry_at": iso(retry) if retry else None,
        "recovery_at": iso(recovery) if recovery else None, "busy_only": busy_only,
    }))
    _ship()._observe_wait(ctx, project, item, role, required_tier)
    ctx.say(f"{project}#{n}: {target} — {role} waiting: {reason}")
    if state == "capacity_wait":
        return
    why = (f"No configured eligible platform for {role}"
           f" at required tier {required_tier or 0} on {target}: {reason}"
           if state == "missing_tier" else
           f"{role.capitalize()} capacity recovery ({iso(recovery)}) exceeds {hours} hours "
           f"for {target}: {reason}" if recovery is not None else
           f"{role.capitalize()} capacity wait exceeded {hours} hours with no known recovery "
           f"for {target}: {reason}")
    waits.hold(led, project, n, "capacity", why, resume="verifying",
               wake={"role": role}, since=at)


def _stall_due(ctx, project, item, role):
    evidence = review_stall.current(ctx, project)
    saved = review_stall.episode(ctx, project)
    if (not evidence or not saved or evidence["number"] != item["number"]
            or evidence["role"] != role):
        return None
    try:
        elapsed = ctx.led.now() - parse(saved["since"])
    except (TypeError, ValueError):
        return None
    if elapsed < timedelta(hours=ctx.policy(project).get("review_stall_hours", 2)):
        return None
    return evidence, saved, elapsed


def _stall_soft_candidate(ctx, project, item, role, pin, busy, size, min_tier,
                          exclude=()):
    due = _stall_due(ctx, project, item, role)
    if not due or ctx.dry_run:
        return None, [], None
    evidence, saved, elapsed = due
    platform, reasons = router.pick_for_project(
        ctx.cfg, ctx.led, ctx.policy(project), role, pin, busy, size=size,
        min_tier=min_tier, exclude=exclude, burst_lines=ctx.burst_lines,
        scorecard_rows=getattr(ctx, "scorecard_rows", None), item=item,
        allow_soft_quota=True)
    return ((platform, reasons, (evidence, saved, elapsed)) if platform
            else (None, reasons, None))


def _stall_escalation_event(ctx, project, item, role, platform, evidence, saved, elapsed):
    ctx.led.event("review_stall_escalation", project, item["number"], json.dumps({
        "role": role, "pr": evidence["pr"], "head": evidence["head"],
        "platform": platform,
        "episode_since": saved["since"],
        "reason": "project review/fix stall exceeded "
        f"{ctx.policy(project).get('review_stall_hours', 2)} hours",
        "elapsed_seconds": int(elapsed.total_seconds()),
        "blocked_build_numbers": evidence["build_numbers"],
    }))


def _stall_unblock(reasons, recovery_at, now):
    for reason in reasons:
        match = re.search(r"login expired: run `([^`]+)`", reason)
        if match:
            return f"run `{match.group(1)}` to restore that supported login"
    recovery = router._ts(recovery_at)
    if recovery and recovery > now:
        return ("wait for the earliest known capacity recovery around "
                f"{recovery.astimezone():%b %d %H:%M %Z}")
    return "no known recovery or supported no-cost login action"


def _stall_ping(ctx, project, item, role, reasons=None):
    due = _stall_due(ctx, project, item, role)
    if not due or ctx.dry_run:
        return
    evidence, saved, elapsed = due
    if saved.get("pinged"):
        return
    if reasons is None:
        try:
            _, reasons = router.pick_for_project(
                ctx.cfg, ctx.led, ctx.policy(project), role, busy=busy_platforms(
                    ctx.cfg, ctx.led.active_runs()), burst_lines=ctx.burst_lines,
                item=item)
        except Exception as exc:                  # noqa: BLE001 — diagnostics are advisory
            ctx.say(f"{project}#{item['number']}: stall diagnostics failed — {exc}")
            reasons = []
    blockers = "; ".join(reasons) or evidence.get("reason") or "no eligible route"
    queue = ", ".join(f"#{number}" for number in evidence["build_numbers"])
    unblock = _stall_unblock(reasons, evidence.get("recovery_at"), ctx.led.now())
    message = (f"{project} #{item['number']} is waiting for {role} on PR "
               f"#{evidence['pr']} ({evidence['head'][:8]}). Build items blocked by "
               f"the in-flight gate: {queue}. Platform blockers: {blockers}. "
               f"Cheapest actionable unblock: {unblock}.")
    if evidence.get("recovery_at"):
        message += f" Capacity recovery estimate: {evidence['recovery_at']}."
    else:
        message += " No capacity recovery estimate is known."
    minutes = int(elapsed.total_seconds() // 60)
    try:
        sent = ctx.ping(f"Project stalled — {project} #{item['number']}",
                        f"No build slot has opened for {minutes} minutes. {message}",
                        project, item["number"], tags="warning,hourglass")
    except Exception as exc:                    # noqa: BLE001 — other projects still proceed
        ctx.say(f"{project}#{item['number']}: project-stall notification failed — {exc}")
        return
    if not sent:
        ctx.say(f"{project}#{item['number']}: project-stall notification failed — "
                "delivery unavailable")
        return
    saved["pinged"] = True
    ctx.led.set_kv(review_stall.EPISODE_KEY + project, json.dumps(saved))


def _observe_wait(ctx, project, item, role, required_tier):
    """Record a persisted fix/review wait for the capacity history (mahler#734):
    read-only, never forces a retry and never blocks the wait itself."""
    try:
        cfg, led = ctx.cfg, ctx.led
        pol = ctx.policy(project)
        busy = busy_platforms(cfg, led.active_runs())
        size = next((l.split(":", 1)[1] for l in json.loads(row_get(item, "labels", "[]"))
                     if l.startswith("size:")), None)
        effective_size = size
        pin, exclude, tier = item["pin"], (), required_tier or 0
        if role == "review":
            wait = _kv_json(led, f"review-wait:{project}#{item['number']}")
            route, _, _, _ = _review_preference(
                ctx, project, item, wait.get("sha", ""), busy)
            pin, effective_size, exclude, tier = (route[k] for k in
                                                 ("pin", "size", "exclude", "min_tier"))
        elif role == "design":
            pin, tier = None, 0
        elif size == "l" or (tier >= 2 and size == "s"):
            effective_size = "m"
        diag = router.diagnose(cfg, led, pol, role, pin, busy, size=effective_size,
                               burst_lines=ctx.burst_lines, min_tier=tier, exclude=exclude)
        capacity.of(ctx).observe(project, item["number"], role, blockers=["shipping_wait"],
                                 diag=diag, routing_role=router.route_role(role), size=size,
                                 effective_size=effective_size, required_tier=tier)
    except Exception as e:                      # noqa: BLE001 — telemetry only
        ctx.say(f"{project}#{item['number']}: capacity diagnosis failed — {e}")


def _fix_wait(ctx, project, item, key, reason, *, required_tier=None, capacity=None):
    if capacity is None:
        capacity = (["busy"], None, None)
    _capacity_wait(ctx, project, item, f"reviewfix-status:{project}#{item['number']}",
                   key, reason, "fix", capacity, required_tier)
