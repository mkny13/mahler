"""Conductor-side waits (DESIGN D52): wait with a cause and a wake check, never ping the owner.

``needs_you`` is for owner-only decisions (D13). When the conductor hits something outside
the item (repo-wide CI red, capacity, GitHub trouble), it holds the item in ``waiting``
with a machine-readable cause, re-checks with backoff and resumes on its own. Only a long
backstop (``wait_escalate_hours``) turns a wait into a ``needs_you`` question.
"""

import json
import re
from datetime import timedelta
from types import SimpleNamespace

from . import ci_blockers, host_pressure, issue_drafts, no_change
from .ledger import iso, parse

CAUSES = ("ci_repo_wide", "ci_stalled", "ci_missing", "ci_cancelled", "ci_rerun_refused",
          "ci_billing", "merge_queue", "capacity", "github", "setup",
          "worktree_conflict", "review_inconclusive", "review_nonconvergent", "launch",
          "dependency_vetting", "stated_time", "external_service", "conductor_gap", "conductor_check", "issue_drafts", "workflow_request", "other")
RESUMES = ("verifying", "ready", "inbox", "plan-check")
BACKOFF_MINUTES = (15, 30, 60, 120, 240, 360)   # capped at the last value
# A cause whose first retry must not come sooner than this (mahler#1261).
MIN_DELAY = {"review_inconclusive": timedelta(hours=6), "ci_billing": timedelta(hours=6)}
# Causes that never turn into an owner question per item. ci_billing can last a month,
# and its project-level ping already told the owner (mahler#2411).
NO_BACKSTOP = ("conductor_gap", "ci_billing", "workflow_request")
# Rerun requests per PR head and reason when GitHub's answer is lost (mahler#2411).
BILLING_RERUN_TRIES = 3
AGE_MARGIN = timedelta(minutes=10)
STATED_TIME_MAX_DAYS = 30
# Bump when the age-fixability logic changes: existing age waits are re-checked once.
FIXABLE_CHECK_VERSION = 2
# Bump after fixing a cause of discarded verdicts, so held heads get one fresh review.
REVIEW_RECOVERY_VERSION = "2"


def key(project, n):
    return f"wait:{project}#{n}"


def backoff(checks):
    """Delay before the next check, after ``checks`` checks have run (>= 1)."""
    return timedelta(minutes=BACKOFF_MINUTES[min(max(checks, 1), len(BACKOFF_MINUTES)) - 1])


def load(led, project, n):
    try:
        rec = json.loads(led.get_kv(key(project, n)) or "null")
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


def clear(led, project, n):
    led.set_kv(key(project, n), "")


def hold(led, project, n, cause, reason, *, resume, wake=None, since=None, checks=0,
         transient=False):
    """Put an item into ``waiting``. Never pings.

    ``since``/``checks`` carry an earlier wait on the same cause forward, so a
    wait that resumes and comes straight back keeps its backoff and still
    reaches the ``wait_escalate_hours`` backstop (mahler#1530)."""
    if cause not in CAUSES:
        raise ValueError(f"unknown wait cause: {cause}")
    if resume not in RESUMES:
        raise ValueError(f"invalid wait resume state: {resume}")
    led.set_state(project, n, "waiting", f"waiting ({cause}): {reason}",
                  question=None, options="[]")
    since = since or iso(led.now())
    next_at_dt = led.now() + max(backoff(checks + 1), MIN_DELAY.get(cause, timedelta(0)))
    if cause == "dependency_vetting" and isinstance(wake, dict) and wake.get("eligible_at"):
        eligible_dt = parse(wake["eligible_at"])
        if eligible_dt and led.now() < eligible_dt + AGE_MARGIN:
            next_at_dt = eligible_dt + AGE_MARGIN
    elif cause == "stated_time" and isinstance(wake, dict) and wake.get("until"):
        until = parse(wake["until"])
        if until and led.now() < until:
            next_at_dt = until
    elif cause == "external_service" and isinstance(wake, dict) and wake.get("retry_after") is not None:
        next_at_dt = led.now() + timedelta(seconds=wake["retry_after"])
    record = {
        "cause": cause, "reason": reason, "resume": resume, "since": since,
        "bound_at": led.item(project, n)["state_changed_at"], "wake": wake,
        "checks": checks,
        "next_at": iso(next_at_dt)}
    if transient:
        record["transient"] = True
    led.set_kv(key(project, n), json.dumps(record))
    led.event("wait", project, n, {"cause": cause, "reason": reason})


def _wake_ci_repo_wide(ctx, project, item, record):
    if ci_blockers.active(ctx.led, project) is None:
        return True, "repo-wide CI failure cleared"
    return False, "repo-wide CI failure still active"


def _wake_time(ctx, project, item, record):
    """Default: the backoff interval elapsed, so just retry."""
    return True, "retrying"


def _wake_stated_time(ctx, project, item, record):
    until = parse((record.get("wake") or {}).get("until"))
    return bool(until and ctx.led.now() >= until), "stated time reached"


def _wake_ci_stalled(ctx, project, item, record):
    """Retry after backoff with the CI/lookup timers cleared, so they restart."""
    if item["pr"]:
        for prefix in ("ci", "pr-lookup"):
            ctx.led.set_kv(f"{prefix}:{project}#{item['number']}:{item['pr']}", "")
    return True, "retrying with a fresh CI timer"


def _wake_ci_missing(ctx, project, item, record):
    """Elapsed backoff is not progress; retain both age and recovery budget."""
    wake = record.get("wake") or {}
    view = ctx.gh(project).pr_view(item["pr"] or wake.get("pr"))
    if view.get("state") in ("CLOSED", "MERGED"):
        return True, "PR is no longer open"
    if view.get("state") != "OPEN" or not view.get("headRefOid"):
        return False, "PR lookup incomplete"
    if view.get("mergeable") == "CONFLICTING":
        return True, "PR conflicts with base"
    rollup = view.get("statusCheckRollup")
    if not isinstance(rollup, list):
        return False, "checks lookup incomplete"
    from .ship import _awaiting_ci, _required_checks
    base = view.get("baseRefName") or ctx.policy(project).get("base", "main")
    pr = item["pr"] or wake.get("pr")
    if not (_required_checks(ctx, project, base)
            or _awaiting_ci(ctx.led, project, item["number"], pr, view)):
        return True, "required CI policy no longer expects checks"
    if rollup or view["headRefOid"] not in (wake.get("sha"), wake.get("original")):
        return True, "PR head or checks changed"
    return False, "CI never started"


def _wake_ci_cancelled(ctx, project, item, record):
    """Retry after backoff with one more conductor rerun of the cancelled CI
    for the same head (mahler#1530). A new head starts its own budget anyway."""
    wake = record.get("wake") or {}
    if item["pr"] and wake.get("sha"):
        ckey = f"ci-cancel:{project}#{item['number']}:{item['pr']}:{wake['sha']}"
        try:
            rec = json.loads(ctx.led.get_kv(ckey) or "{}")
        except ValueError:
            rec = {}
        if isinstance(rec, dict) and rec:
            rec["limit"] = len(rec.get("reruns") or []) + 1
            ctx.led.set_kv(ckey, json.dumps(rec))
    return True, "retrying the cancelled CI once more"


def _wake_ci_billing(ctx, project, item, record):
    """Met once CI moved on by itself, or once the allowance should be back (a new UTC
    month, or a public repo). Then the refused CI is rerun, once per head and reason;
    only a request whose answer was lost is repeated, and never beyond
    ``BILLING_RERUN_TRIES`` (mahler#2411)."""
    from . import ship
    from .ci_failures import (_PERMANENT_RERUN_ERRORS, _month, _rate_limited,
                              billing_rerun_key, billing_stop)
    from .gh import GHError, checks_state

    led, gh, n = ctx.led, ctx.gh(project), item["number"]
    wake = record.get("wake") or {}
    pr = item["pr"] or wake.get("pr")

    def end_spell():
        # A newer spell belongs to PRs refused again since; leave it alone.
        key = f"ci-billing:{project}"
        if wake.get("spell") and ship._kv_json(led, key).get("since") == wake["spell"]:
            led.set_kv(key, None)

    view = gh.pr_view(pr)
    if view.get("state") in ("CLOSED", "MERGED"):
        return True, "PR is no longer open"
    sha, rollup = view.get("headRefOid"), view.get("statusCheckRollup")
    if view.get("state") != "OPEN" or not sha or not isinstance(rollup, list):
        return False, "PR lookup incomplete"
    if sha != wake.get("sha"):
        return True, "PR head changed"
    base = view.get("baseRefName") or ctx.policy(project).get("base", "main")
    required = ship._required_checks(ctx, project, base)
    state = checks_state(rollup, required=required)
    if state != "red":
        if state == "green":
            end_spell()
        return True, "CI is no longer red"
    stop = billing_stop(gh, rollup, required)
    if not stop:
        end_spell()
        return True, "CI ran and failed"
    month = _month(led.now())
    if month > (stop["month"] or wake.get("month") or month):
        reason = month
    elif gh.repo_is_private() is False:
        reason = "public"
    else:
        return False, "Actions allowance still used up"

    key = billing_rerun_key(project, n, pr, sha)
    rec = ship._kv_json(led, key)
    tried = rec.setdefault(reason, {"tries": 0, "runs": []})
    if tried.get("done") or tried["tries"] >= BILLING_RERUN_TRIES:
        return False, "CI was already rerun and billing refused it again"
    # Reserve before POST: a crash or lost response spends a try.
    tried["tries"] += 1
    rec["at"] = iso(led.now())
    led.set_kv(key, json.dumps(rec))
    try:
        for run_id in stop["runs"]:
            if run_id not in tried["runs"]:
                gh.rerun_run(run_id)
                tried["runs"].append(run_id)
    except GHError as exc:
        if _rate_limited(exc):      # certainly not accepted: this try was not spent
            tried["tries"] -= 1
            led.set_kv(key, json.dumps(rec))
            return False, f"CI rerun not requested yet: {exc}"
        led.set_kv(key, json.dumps(rec))
        if not _PERMANENT_RERUN_ERRORS.search(str(exc)):
            return False, f"CI rerun request uncertain: {exc}"
        # GitHub reruns a run only within 30 days of its first attempt.
        tried["done"] = True
        led.set_kv(key, json.dumps(rec))
        record["reason"] = (f"PR #{pr}: the Actions allowance should be back, but GitHub "
                            "refused to rerun CI. Re-run it on GitHub or push a commit")
        refused = f"ci-billing-refused:{project}"
        if led.get_kv(refused) != reason:
            led.set_kv(refused, reason)
            # The only ping for this, so it names the other held PRs too (mahler#2442).
            others = sorted({i["pr"] for i in led.items(project, ["waiting"])
                             if i["pr"] and i["pr"] != pr and
                             (load(led, project, i["number"]) or {}).get("cause") == "ci_billing"})
            also = (" Also held for billing: " + ", ".join(f"PR #{p}" for p in others)
                    + ". Any of these that does not restart by itself within a day needs "
                    "the same." if others else "")
            ctx.ping(f"CI rerun refused — {project}", record["reason"] + "." + also,
                     project=project, tags="warning", card=False)
        return False, f"GitHub refused the CI rerun: {exc}"
    tried["done"] = True
    led.set_kv(key, json.dumps(rec))
    led.event("ci_billing_rerun", project, n,
              {"pr": pr, "sha": sha, "runs": stop["runs"], "reason": reason})
    return True, "the Actions allowance should be back; CI rerun requested"


def _wake_ci_rerun_refused(ctx, project, item, record):
    """Always resume: shipping re-reads the PR anyway. If it is still open and red on
    the same head, ``ci_failures._ci_rerun`` asks GitHub for the refused rerun once
    more, also when the owner ends the wait (mahler#2348)."""
    return True, "asking GitHub once more for the refused CI rerun"


def _wake_merge_queue(ctx, project, item, record):
    """Retry after backoff with the merge-queue timer restarted."""
    if item["pr"]:
        qkey = f"queue:{project}#{item['number']}:{item['pr']}"
        try:
            queued = json.loads(ctx.led.get_kv(qkey) or "{}")
        except ValueError:
            queued = {}
        if isinstance(queued, dict) and queued:
            queued["since"] = iso(ctx.led.now())
            ctx.led.set_kv(qkey, json.dumps(queued))
    return True, "retrying with a fresh merge-queue timer"


def _wake_capacity(ctx, project, item, record):
    """Met once normal routing finds a platform for the recorded role (#653/#654)."""
    from . import router
    from .ledger import CONDUCTOR
    from .ship import _review_preference, _review_route, busy_platforms

    led, cfg, n = ctx.led, ctx.cfg, item["number"]
    pol = ctx.policy(project)
    role = (record.get("wake") or {}).get("role") or "fix"
    active = led.active_runs()
    if (len(active) >= host_pressure.effective_cap(cfg, led, ctx)
            or any(r["project"] == project and r["number"] == n for r in active)):
        return False, "every run slot is busy"
    lease = led.lease(project, n)
    if lease and not (lease["holder"] == CONDUCTOR or lease["holder"].endswith("/conductor")):
        return False, f"held by {lease['holder']}"
    busy = busy_platforms(cfg, active)
    size = next((l.split(":", 1)[1] for l in json.loads(item["labels"] or "[]")
                 if l.startswith("size:")), None)
    if role == "review":
        if not item["pr"]:
            claim = no_change.read(led, project, n)
            if not claim or not claim.get("base_sha"):
                return False, "no review target available"
            sha = claim["base_sha"]
            pin, size, exclude = _review_route(ctx, project, item, sha)
            tier = 2 if led.get_kv(f"reviewescalate:{project}#{n}:{sha}") else 0
            route = dict(pin=pin, size=size, exclude=exclude, min_tier=tier)
        else:
            view = ctx.gh(project).pr_view(item["pr"])
            route, _, waiting, _ = _review_preference(
                ctx, project, item, view.get("headRefOid") or "", busy)
            if waiting and route["pin"] and not router.preferred_for_project(
                    cfg, led, pol, "review", route["pin"], busy=busy,
                    size=route["size"], exclude=route["exclude"],
                    burst_lines=ctx.burst_lines, item=item):
                return False, "preferred reviewer still unavailable"
    elif role == "design":
        route = dict(size=size)
    else:
        tier = max(router.cap_escalation(cfg, pol, item["esc_tier"], size, pin=item["pin"]),
                   router.risk_min_tier(item["title"]))
        if size == "l" or (tier >= 2 and size == "s"):
            size = "m"
        route = dict(pin=item["pin"], size=size, min_tier=tier)
    platform, _ = router.pick_for_project(
        cfg, led, pol, role, busy=busy, burst_lines=ctx.burst_lines,
        scorecard_rows=getattr(ctx, "scorecard_rows", None), item=item, **route)
    if not platform:
        return False, f"no platform for {role} yet"
    status_key = f"{'review-wait' if role == 'review' else 'reviewfix-status'}:{project}#{n}"
    if role in ("fix", "review"):
        try:
            status = json.loads(led.get_kv(status_key) or "{}")
        except ValueError:
            status = {}
        if (status.get("role") != role
                or status.get("state") not in ("capacity_wait", "capacity_wait_expired")
                or not parse(status.get("at"))):
            status.update(state="capacity_wait", role=role, at=record.get("since"),
                          sha=(status.get("sha") or (record.get("wake") or {}).get("sha")))
            led.set_kv(status_key, json.dumps(status))
    for prefix in ("review-wait", "review-pinged", "reviewfix-status", "design-wait"):
        prefix_key = f"{prefix}:{project}#{n}"
        status = None
        if prefix in ("review-wait", "reviewfix-status"):
            try:
                status = json.loads(led.get_kv(prefix_key) or "{}")
            except ValueError:
                status = {}
        if (status is None or role not in ("fix", "review") or prefix_key != status_key
                or status.get("role") != role
                or status.get("state") not in ("capacity_wait", "capacity_wait_expired")
                or status.get("busy_only") is False):
            led.set_kv(prefix_key, "")
    if item["pr"]:
        for prefix in ("ci", "mergeability"):
            led.set_kv(f"{prefix}:{project}#{n}:{item['pr']}", "")
        _wake_merge_queue(ctx, project, item, record)
    return True, f"{role} capacity returned"


def _wake_worktree_conflict(ctx, project, item, record):
    """Met once the branch is no longer checked out elsewhere, or the conflicting
    session's lease is gone (#799)."""
    from . import runner

    wake = record.get("wake") or {}
    holder = wake.get("holder")
    if holder:
        lease = ctx.led.lease(project, item["number"])
        if not lease or lease["holder"] != holder:
            return True, "the conflicting lease is gone"
    branch = wake.get("branch") or item["branch"]
    try:
        found = runner.find_worktree_for_branch(ctx.policy(project)["path"], branch)
    except Exception as exc:  # noqa: BLE001 — an unreadable listing is not a release
        return False, f"worktree listing failed: {exc}"
    if found is None:
        return True, f"branch {branch} is free"
    return False, f"branch {branch} still checked out at {found}"


def _wake_review_inconclusive(ctx, project, item, record):
    """Retry the review with a fresh inconclusive count. The platforms that came back
    without a verdict move to an "avoid" list, so the next reviewer prefers others."""
    from . import no_change

    led, n = ctx.led, item["number"]
    sha = (record.get("wake") or {}).get("sha")
    claim = no_change.read(led, project, n)
    if not sha and claim:
        sha = claim.get("base_sha")
    if sha:
        seen_key = f"reviewinconclusive:{project}#{n}:{sha}"
        avoid_key = f"reviewinconclusive-avoid:{project}#{n}:{sha}"
        try:
            seen = json.loads(led.get_kv(seen_key) or "[]")
            avoid = json.loads(led.get_kv(avoid_key) or "[]")
        except ValueError:
            seen, avoid = [], []
        led.set_kv(avoid_key, json.dumps([*avoid, *seen]))
        led.set_kv(seen_key, "")
    led.set_kv(f"reviewinconclusive_capped:{project}#{n}", "")
    if claim and claim.get("phase") == "exhausted":
        claim.update(phase="waiting", inconclusive=0, run_id=None, epoch=None)
        no_change.save(led, project, n, claim)
    return True, "retrying review with a fresh inconclusive count"


def _recover_review_inconclusive(ctx, project, item, record):
    """Lift a hold caused by discarded verdicts (#2327). A stored REVIEW-FAIL that now
    parses becomes the head's verdict; holds with no stored payloads get one fresh
    review. True when the hold was lifted."""
    from . import finalize, review, review_gate

    led, n = ctx.led, item["number"]
    sha = (record.get("wake") or {}).get("sha")
    if not sha or not item["pr"] or no_change.read(led, project, n):
        return False
    keys = [f"reviewinconclusive:{project}#{n}:{sha}",
            f"reviewinconclusive-avoid:{project}#{n}:{sha}"]
    entries = [r for k in keys for r in review_gate._kv_json_list(led, k)]
    stored = [r for r in entries if "text" in r]

    def lift(detail):
        led.set_state(project, n, record["resume"], f"wait over (review_inconclusive): {detail}")
        clear(led, project, n)
        ctx.say(f"{project}#{n}: wait over (review_inconclusive) — {detail}")

    if not stored:
        once = f"reviewrecovery:{project}#{n}:{sha}"
        if led.get_kv(once) == REVIEW_RECOVERY_VERSION:
            return False
        with led._tx():
            led.set_kv(once, REVIEW_RECOVERY_VERSION)
            # Clears the hard exclusion; earlier platforms stay a soft preference.
            _wake_review_inconclusive(ctx, project, item, record)
            lift("no stored review payloads; running a fresh review")
        return True

    body = item["issue_body"]
    for entry in reversed(stored):
        run = led.run(entry.get("run_id"))
        if (entry.get("verb") != "REVIEW-FAIL" or not run
                or not review_gate._review_in_cycle(led, project, n, {"run_id": run["id"]},
                                                    completed=True)):
            continue
        if body is None:
            body = ctx.gh(project).issue_body(n)
        try:
            findings = review.parse("fail", entry["text"], body)
        except ValueError:
            continue
        if not findings:
            continue
        view = ctx.gh(project).pr_view(item["pr"])
        if view.get("state") != "OPEN" or view.get("headRefOid") != sha:
            return False
        deferred = []
        ending = SimpleNamespace(
            ctx=ctx, led=led, project=project, number=n, item=item, run=dict(run),
            rest=entry["text"],
            set_state=lambda state, why, **cols: led.set_state(project, n, state, why, **cols))
        with led._tx():
            led.set_kv(finalize._review_kv_key(project, n),
                       json.dumps({"run_id": run["id"], "pr": item["pr"], "sha": sha}))
            finalize._review_failed(
                ending, (True, findings),
                lambda call, *args, **kwargs: deferred.append((call, args, kwargs)))
            for k in (*keys, f"reviewinconclusive_capped:{project}#{n}"):
                led.set_kv(k, "")
            lift("a stored review verdict now parses")
        for call, args, kwargs in deferred:
            call(*args, **kwargs)
        return True
    return False


def vetting_carry_key(project, n, pr, kind):
    return f"dep-vet-carry:{project}#{n}:{pr}:{kind}"


def vetting_carry(led, project, n, pr, kind):
    """(since, checks) of a vetting wait on this PR, retained through manual retries."""
    try:
        rec = json.loads(led.get_kv(vetting_carry_key(project, n, pr, kind)) or "null")
    except ValueError:
        rec = None
    if isinstance(rec, dict) and parse(rec.get("since")):
        return rec["since"], int(rec.get("checks") or 0)
    return iso(led.now()), 0


def save_vetting_carry(led, project, n, pr, kind, since, checks):
    led.set_kv(vetting_carry_key(project, n, pr, kind), json.dumps(
        {"since": since, "checks": checks, "last": iso(led.now())}))


def vetting_evidence(led, project, n, pr, sha):
    """Compare structured evidence, independent of JSON formatting."""
    try:
        return json.loads(led.get_kv(
            f"dependency-vetting-evidence:{project}#{n}:{pr}:{sha}") or "null")
    except ValueError:
        return None


def _hold_conductor_gap(ctx, project, item, pr, sha, kind):
    n = item["number"]
    repo = ctx.policy(project)["repo"]
    marker = f"<!-- mahler:conductor-gap:{project}#{n}:{kind} -->"
    gh = ctx.gh("mahler")
    url = gh.issue_by_marker(marker)
    if not url:
        body = (
            f"{marker}\n\n"
            f"## Problem\n"
            f"Review of {repo}#{n}, PR {repo}#{pr}, blocked on missing or disputed "
            f"dependency-vetting evidence. The gate passed but produced identical evidence "
            f"on unchanged head `{sha}` after a recheck.\n\n"
            f"## Done when\n"
            f"- Identify and fix the disagreement between the dependency-vetting gate and review.\n"
            f"- Add a regression test for the discovered gap.\n\n"
            f"## Context\n"
            f"- Item: https://github.com/{repo}/issues/{n}\n"
            f"- PR: https://github.com/{repo}/pull/{pr}\n"
            f"- Head: `{sha}`\n"
        )
        url = gh.create_issue(f"Conductor gap: {project}#{n} dependency-vetting evidence", body)
    match = re.fullmatch(r"https://github\.com/mkny13/mahler/issues/([1-9]\d*)/?", url)
    if not match:
        raise ValueError(f"invalid Mahler issue URL: {url}")
    issue = int(match.group(1))
    hold(ctx.led, project, n, "conductor_gap", f"waiting for {url}", resume="verifying",
         wake={"issue": issue, "pr": pr})
    ctx.say(f"{project}#{n}: waiting on conductor gap {url}")


def _wake_conductor_gap(ctx, project, item, record):
    from . import dependency_vetting, ship

    wake = record["wake"]
    issue = wake["issue"]
    if ctx.gh("mahler").issue_state(issue) != "CLOSED":
        return False, f"mahler#{issue} is still open"
    pr = item["pr"] or wake.get("pr")
    if not pr:
        return True, "conductor gap closed; no PR to vet"
    gh = ctx.gh(project)
    view = gh.pr_view(pr)
    if view.get("state") not in (None, "OPEN"):
        return True, "conductor gap closed; PR is no longer open"
    if not view.get("headRefOid"):
        return False, "PR head lookup incomplete"
    try:
        result = ship._vet_gate(ctx, project, item, pr, gh, view)
    except dependency_vetting.VettingError as exc:
        return False, f"gate recheck failed: {exc}"
    detail, _ = ship._unpack_vet_gate(result)
    if detail is not None:
        return False, f"gate still failing: {detail}"
    ctx.led.set_kv(f"review:{project}#{item['number']}", None)
    return True, "conductor gap closed; gate rechecked on current head"


def _wake_conductor_check(ctx, project, item, record):
    """A manual/conductor-owned check (e.g. `mahler console-walkthrough`) was not
    run. Nothing here can run it, so stay waiting; `_backstop` escalates."""
    return False, "waiting for conductor-owned check"


def _wake_issue_drafts(ctx, project, item, record):
    """The filing pass has filed every draft (Decision 2350)."""
    n = item["number"]
    pending = issue_drafts.unfiled(ctx.led, project, n)
    if pending:
        return False, f"issue drafts not filed yet: {', '.join(pending)}"
    if (record.get("wake") or {}).get("review"):
        # That verdict was reached without the links. The same head gets a fresh
        # review that sees them before any fix run is charged.
        ctx.led.set_kv(f"review:{project}#{n}", None)
    return True, "issue drafts filed"


def _wake_dependency_vetting(ctx, project, item, record):
    """Re-run the gate against the PR's current head (fetching it again). Missing
    conductor evidence never launches a build or fix: a passing gate resumes
    shipping, and an evidence-only review failure is dropped so a fresh review runs."""
    from . import dependency_vetting, ship

    led, n = ctx.led, item["number"]
    wake = record.get("wake") or {}
    pr = item["pr"] or wake.get("pr")
    kind = wake.get("kind") or "gate"
    if not pr:
        return True, "no PR to vet"
    gh = ctx.gh(project)
    try:
        view = gh.pr_view(pr)
    except Exception as exc:  # noqa: BLE001 — a lookup failure is not a pass
        record["transient"] = True
        return False, f"PR lookup failed: {exc}"
    if view.get("state") not in (None, "OPEN"):
        return True, "PR is no longer open"
    sha = view.get("headRefOid") or ""
    previous = wake.get("evidence", vetting_evidence(led, project, n, pr, sha))
    if view.get("mergeable") == "CONFLICTING":
        # Only a rebase clears a conflicted head; shipping updates or rebuilds it.
        return True, "PR conflicts with base"
    try:
        res = ship._vet_gate(ctx, project, item, pr, gh, view)
    except dependency_vetting.VettingError as exc:
        res = (dependency_vetting.VettingDetail(
            str(exc), transient=dependency_vetting.is_transient_error(exc)), None)
    detail, eligible_at = ship._unpack_vet_gate(res)
    if detail is not None and ship.is_fixable_block(detail, eligible_at):
        return True, f"dependency needs a fix run: {detail}"
    if detail is not None:
        transient = dependency_vetting.is_transient_error(detail)
        if transient:
            # Transient error: keep existing age marker (if any) and since clock untouched
            record["transient"] = True
            return False, f"transient lookup failure: {detail}"

        record["gate_blocked"] = True
        was_transient = record.pop("transient", None)
        if eligible_at:
            wake["eligible_at"] = eligible_at
            wake["sha"] = sha
            wake["fixable_checked_sha"] = sha
            wake["fixable_check_version"] = FIXABLE_CHECK_VERSION
            record["wake"] = wake
        else:
            had_age_marker = "eligible_at" in wake
            if had_age_marker:
                wake.pop("eligible_at", None)
                record["wake"] = wake
            if had_age_marker or was_transient:
                record["since"] = iso(led.now())

        reason = ship.vetting_reason(pr, detail, kind)
        if reason != record.get("reason"):
            led.set_state(project, n, "waiting", f"waiting (dependency_vetting): {reason}",
                          question=None, options="[]")
            record["reason"] = reason
            record["bound_at"] = led.item(project, n)["state_changed_at"]
        if detail:
            key = f"dependency-vetting-cause:{project}#{n}:{pr}:{view.get('headRefOid') or ''}"
            # The initial hold uses the legacy per-head marker. Treat that
            # successful delivery as satisfying this wake's deduplication too;
            # otherwise the first recheck would duplicate the hold comment.
            initial_key = f"dependency-vetting:{project}#{n}:{pr}:{view.get('headRefOid') or ''}"
            if not led.get_kv(key) and not led.get_kv(initial_key):
                try:
                    gh.comment(pr, "<!-- mahler:agent -->\n" + reason)
                except Exception:  # noqa: BLE001 — the wait record is what matters
                    pass
                else:
                    led.set_kv(key, "commented")
        return False, f"gate still failing: {detail}"
    record.pop("gate_blocked", None)
    if kind == "evidence":
        current = vetting_evidence(led, project, n, pr, sha)
        if sha and sha == wake.get("sha") and current == previous:
            reason = (f"PR #{pr}: review blocked on missing or disputed gate evidence on "
                      f"head {sha}, but gate recheck produced identical evidence.")
            if int(record.get("checks") or 0) >= 1:
                _hold_conductor_gap(ctx, project, item, pr, sha, kind)
            else:
                record["wake"] = {**wake, "evidence": current}
            return False, reason
        led.set_kv(f"review:{project}#{n}", None)
    save_vetting_carry(led, project, n, pr, kind, record["since"],
                       int(record.get("checks") or 0) + 1)
    return True, "gate evidence regenerated for the current head"


WAKES = {cause: _wake_time for cause in CAUSES}
WAKES["ci_repo_wide"] = _wake_ci_repo_wide
WAKES["ci_stalled"] = _wake_ci_stalled
WAKES["ci_missing"] = _wake_ci_missing
WAKES["ci_cancelled"] = _wake_ci_cancelled
WAKES["ci_billing"] = _wake_ci_billing
WAKES["ci_rerun_refused"] = _wake_ci_rerun_refused
WAKES["merge_queue"] = _wake_merge_queue
WAKES["capacity"] = _wake_capacity
WAKES["worktree_conflict"] = _wake_worktree_conflict
WAKES["review_inconclusive"] = _wake_review_inconclusive
WAKES["dependency_vetting"] = _wake_dependency_vetting
WAKES["stated_time"] = _wake_stated_time
WAKES["conductor_gap"] = _wake_conductor_gap
WAKES["conductor_check"] = _wake_conductor_check
WAKES["issue_drafts"] = _wake_issue_drafts


def _wake_workflow_request(ctx, project, item, record):
    from . import workflow_requests
    met, reason = workflow_requests.process(ctx, project, item["number"])
    if not met and reason != record.get("reason"):
        ctx.led.set_state(project, item["number"], "waiting",
                          f"waiting (workflow_request): {reason}",
                          question=None, options="[]")
        record["reason"] = reason
        record["bound_at"] = ctx.led.item(project, item["number"])["state_changed_at"]
    return met, reason


WAKES["workflow_request"] = _wake_workflow_request


def _fresh_record(led, item):
    return {"cause": "other", "reason": "wait record missing or stale", "resume": "ready",
            "since": item["state_changed_at"], "bound_at": item["state_changed_at"],
            "wake": None, "checks": 0, "next_at": iso(led.now() + backoff(1))}


def _backstop(ctx, project, item, record, hours):
    led, n = ctx.led, item["number"]
    question = (f"Waiting on {record['cause']} for {hours}h: {record['reason']}. "
                f"Retry now or park? [OPTIONS: retry now | park]")
    led.set_state(project, n, "needs_you", f"wait backstop ({record['cause']})",
                  question=question, options=json.dumps(["retry now", "park"]))
    clear(led, project, n)
    ctx.ping(f"{project}#{n} waited too long", question, project=project, number=n, card=True)
    ctx.say(f"{project}#{n}: waited {hours}h on {record['cause']} — asking")


def capacity_wait_due(ctx, project, item):
    """Whether a review/fix capacity wait merits a local check this tick."""
    record = load(ctx.led, project, item["number"])
    if (not record or record.get("cause") != "capacity"
            or record.get("resume") != "verifying"
            or record.get("bound_at") != item["state_changed_at"]):
        return False
    role = (record.get("wake") or {}).get("role") or "fix"
    if role not in ("fix", "review"):
        return False
    from .ship_reserve import capacity_wait_state
    if capacity_wait_state(ctx, project, item, role) != "blocked":
        return True
    next_at = parse(record.get("next_at"))
    return not next_at or ctx.led.now() >= next_at


def _recheck_item(ctx, project, item):
    led, n = ctx.led, item["number"]
    now = led.now()
    record = load(led, project, n)
    if not record or record.get("bound_at") != item["state_changed_at"]:
        record = _fresh_record(led, item)
        led.set_kv(key(project, n), json.dumps(record))
    cause = record["cause"]
    if cause == "review_inconclusive":
        try:
            if _recover_review_inconclusive(ctx, project, item, record):
                return
        except Exception as exc:  # noqa: BLE001 — the normal wake still applies
            ctx.say(f"{project}#{n}: review recovery skipped — {exc}")
    since = parse(record["since"])
    limit = ctx.policy(project)["wait_escalate_hours"]
    wake = record.get("wake") or {}
    eligible_str = (wake.get("eligible_at" if cause == "dependency_vetting" else "until")
                    if cause in ("dependency_vetting", "stated_time") and isinstance(wake, dict) else None)
    eligible_dt = parse(eligible_str) if eligible_str else None
    transient = cause == "dependency_vetting" and bool(record.get("transient"))
    capacity_state = None
    if cause == "capacity" and record.get("resume") == "verifying":
        role = (wake.get("role") or "fix") if isinstance(wake, dict) else "fix"
        if role in ("fix", "review"):
            try:
                from .ship_reserve import capacity_wait_state
                capacity_state = capacity_wait_state(ctx, project, item, role)
            except Exception as exc:  # noqa: BLE001 — keep ordinary wait handling available
                ctx.say(f"{project}#{n}: capacity check skipped — {exc}")
    capacity_retry = capacity_state in ("ready", "occupied")

    evidence_wait = cause == "dependency_vetting" and wake.get("kind") == "evidence"
    # A ledger-only check that already passes: neither the backoff nor the backstop applies.
    drafts_filed = cause == "issue_drafts" and not issue_drafts.unfiled(led, project, n)
    if drafts_filed:
        pass
    elif cause != "conductor_gap" and not evidence_wait and eligible_dt:
        if (not transient and now >= eligible_dt
                and now - eligible_dt >= timedelta(hours=limit)):
            _backstop(ctx, project, item, record, int((now - eligible_dt).total_seconds() // 3600))
            return
    elif (cause not in NO_BACKSTOP and not evidence_wait and not transient
          and not capacity_retry):
        if since and now - since >= timedelta(hours=limit):
            _backstop(ctx, project, item, record, int((now - since).total_seconds() // 3600))
            return
    next_at = parse(record["next_at"])
    overdue_evidence = (evidence_wait and not transient and (eligible_dt or since) and
                        now - (eligible_dt or since) >= timedelta(hours=limit))
    unchecked_age = (cause == "dependency_vetting" and eligible_dt and not transient
                     and not evidence_wait and ("fixable_checked_sha" not in wake
                                                or wake.get("fixable_checked_sha") != wake.get("sha")
                                                or wake.get("fixable_check_version")
                                                != FIXABLE_CHECK_VERSION))
    if (capacity_state == "occupied"):
        return
    if (capacity_state != "ready" and next_at and now < next_at and not overdue_evidence
            and not unchecked_age and not drafts_filed):
        return
    met, detail = WAKES.get(cause, _wake_time)(ctx, project, item, record)
    if led.item(project, n)["state"] != "waiting":
        return
    if (load(led, project, n) or {}).get("cause") != cause:
        return
    if evidence_wait and record.get("gate_blocked") and not record.get("transient"):
        wake = record.get("wake") or {}
        since = parse(wake.get("eligible_at")) or parse(record["since"])
        if since and now - since >= timedelta(hours=limit):
            _backstop(ctx, project, item, record, int((now - since).total_seconds() // 3600))
            return
    if met:
        led.set_state(project, n, record["resume"], f"wait over ({cause}): {detail}")
        clear(led, project, n)
        ctx.say(f"{project}#{n}: wait over ({cause}) — {record['resume']}")
        return
    record["checks"] = int(record.get("checks") or 0) + 1
    next_delay = max(backoff(record["checks"] + 1), MIN_DELAY.get(cause, timedelta(0)))
    wake = record.get("wake") or {}
    eligible_str = wake.get("eligible_at") if (cause == "dependency_vetting" and isinstance(wake, dict)) else None
    eligible_dt = parse(eligible_str) if eligible_str else None
    if cause == "stated_time" and isinstance(wake, dict) and wake.get("until"):
        until = parse(wake["until"])
        record["next_at"] = iso(until if until and now < until else now + next_delay)
    elif eligible_dt and now < eligible_dt + AGE_MARGIN:
        if record.get("transient"):
            record["next_at"] = iso(min(now + next_delay, eligible_dt + AGE_MARGIN))
        else:
            record["next_at"] = iso(eligible_dt + AGE_MARGIN)
    elif cause == "dependency_vetting" and record.get("transient"):
        record["next_at"] = iso(now + next_delay)
    else:
        record.pop("transient", None)
        record["next_at"] = iso(now + next_delay)
    if cause == "dependency_vetting":
        pr = item["pr"] or wake.get("pr")
        if pr:
            save_vetting_carry(led, project, n, pr, wake.get("kind") or "gate",
                               record["since"], record["checks"])
    led.set_kv(key(project, n), json.dumps(record))


def recheck(ctx, project):
    """Re-check every waiting item of a project; each item is exception-safe."""
    if ctx.dry_run:
        return
    for item in ctx.led.items(project, ["waiting"]):
        try:
            _recheck_item(ctx, project, item)
        except Exception as exc:  # noqa: BLE001 — one bad record must not break the tick
            ctx.say(f"{project}#{item['number']}: wait recheck skipped — {exc}")


# ---------- one-time migration of items stranded before D52 (mahler#1261) ----------

_STATE_DETAIL = re.compile(r"\S+ -> \S+ \((.*)\)", re.DOTALL)
# Exact conductor-generated escalation texts, most specific first. Owner questions
# never have these shapes.
LEGACY_PATTERNS = (
    (re.compile(r"No fix run could start for PR #\d+ after \d+ minutes: .*", re.DOTALL), "capacity"),
    (re.compile(r"setup failed \d+ times in a row.*", re.DOTALL), "setup"),
    (re.compile(r"PR #\d+ passed checks but hasn't merged in \d+ min.*", re.DOTALL), "merge_queue"),
    (re.compile(r".*Independent no-change reviews exhausted inconclusive attempts.*", re.DOTALL),
     "review_inconclusive"),
    (re.compile(r"\d+ reviews of this PR head ended without a verdict.*", re.DOTALL),
     "review_inconclusive"),
    (re.compile(r"CI still red on PR #\d+ after \d+ attempts"), "ci_repo_wide"),
    (re.compile(r"PR #\d+: .* after \d+ min", re.DOTALL), "ci_stalled"),
)


def legacy_cause(text):
    """The wait cause for an exact conductor-generated escalation text, else None."""
    for pattern, cause in LEGACY_PATTERNS:
        if pattern.fullmatch(text or ""):
            return cause
    return None


def _last_state_reason(led, project, n):
    row = led.q1("SELECT detail FROM events WHERE project=? AND number=? AND kind='state' "
                 "ORDER BY id DESC LIMIT 1", (project, n))
    m = _STATE_DETAIL.fullmatch((row["detail"] if row else "") or "")
    return m.group(1) if m else None


def _inconclusive_sha(ctx, project, item):
    """The PR head whose reviews ended without a verdict: the capped marker's sha, else
    the PR's current head, so the wake can reset the counter and set the avoid list."""
    n = item["number"]
    try:
        capped = json.loads(ctx.led.get_kv(f"reviewinconclusive_capped:{project}#{n}") or "{}")
    except ValueError:
        capped = {}
    if isinstance(capped, dict) and capped.get("sha"):
        return capped["sha"]
    if item["pr"]:
        try:
            return ctx.gh(project).pr_view(item["pr"]).get("headRefOid") or None
        except Exception:  # noqa: BLE001 — the wake then just retries
            return None
    return None


def migrate_legacy(ctx, project):
    """Once per project: move items stranded in needs_you/failed by a conductor-side
    escalation into ``waiting``. Owner questions never match and stay put."""
    led = ctx.led
    gate = f"waits-migrated:{project}"
    if ctx.dry_run or led.get_kv(gate):
        return 0
    moved = 0
    skipped = False
    for item in led.items(project, ["needs_you", "failed"]):
        n = item["number"]
        try:
            texts = [t for t in (item["question"], _last_state_reason(led, project, n)) if t]
            cause = next((c for c in map(legacy_cause, texts) if c), None)
            if not cause:
                continue
            text = next(t for t in texts if legacy_cause(t) == cause)
            if cause == "ci_repo_wide":
                from .ship import hold_repo_wide, repo_wide_red
                if not item["pr"]:
                    continue
                view = ctx.gh(project).pr_view(item["pr"])
                if not repo_wide_red(ctx, project, view):
                    continue
                key = f"red:{project}#{n}:{item['pr']}:{view.get('headRefOid') or ''}"
                hold_repo_wide(ctx, project, n, item["pr"], key, f"migrated: {text}")
                moved += 1
                ctx.say(f"{project}#{n}: stranded {item['state']} → waiting ({cause})")
                continue
            resume = ("verifying" if item["pr"] else "ready" if item["sorted_at"] else "inbox")
            if cause == "setup":
                resume = "ready" if item["sorted_at"] else "inbox"
            wake = None
            if cause == "capacity":
                wake = {"role": "fix"}
            elif cause == "review_inconclusive":
                claim = no_change.read(led, project, n)
                if claim:               # a no-change item resumes its review workflow
                    resume = "verifying"
                    wake = {"sha": claim.get("base_sha")}
                else:
                    sha = _inconclusive_sha(ctx, project, item)
                    if sha is None:
                        # Do not strand the item in a wait whose wake cannot reset
                        # the old review state; retry migration on the next tick.
                        skipped = True
                        continue
                    wake = {"sha": sha}
            hold(led, project, n, cause, f"migrated: {text}", resume=resume, wake=wake)
            moved += 1
            ctx.say(f"{project}#{n}: stranded {item['state']} → waiting ({cause})")
        except Exception as exc:  # noqa: BLE001 — one item must not stop the migration
            ctx.say(f"{project}#{n}: wait migration skipped — {exc}")
    if not skipped:
        led.set_kv(gate, "1")
    return moved


# ---------- recover vetting parks made before they became waits (mahler#1561) ----------

VETTING_MIGRATION_VERSION = 1
_VETTING_PARKS = (
    (re.compile(r"PR #(\d+) dependency vetting blocked: (.*)\. Provide resolvable exact "
                r"dependency pins and publication/advisory evidence, or replace the blocked "
                r"dependency, then resume shipping\.", re.DOTALL), "gate"),
    (re.compile(r"PR #(\d+): review blocked because conductor dependency-vetting gate evidence "
                r"was missing or disputed\. Check gate evidence for this head, then resume "
                r"shipping\."), "evidence"),
)


def migrate_vetting_parks(ctx, project):
    """Move conductor-made vetting parks into ``waiting``. Its own versioned marker, so
    the D52 migration's marker does not suppress it. Owner parks, other reasons, closed
    PRs, active runs and human leases are left alone; lookup failures retry next tick."""
    from .ledger import CONDUCTOR
    from .ship import vetting_reason

    led = ctx.led
    gate = f"waits-vetting-migrated:v{VETTING_MIGRATION_VERSION}:{project}"
    if ctx.dry_run or led.get_kv(gate):
        return 0
    moved, skipped = 0, False
    active = led.active_runs()
    for item in led.items(project, ["parked"]):
        n = item["number"]
        try:
            reason = _last_state_reason(led, project, n)
            match = kind = None
            for pattern, k in _VETTING_PARKS:
                match = pattern.fullmatch(reason or "")
                if match:
                    kind = k
                    break
            if not match or not item["pr"] or int(match.group(1)) != item["pr"]:
                continue
            if any(r["project"] == project and r["number"] == n for r in active):
                continue
            lease = led.lease(project, n)
            if lease and not (lease["holder"] == CONDUCTOR or lease["holder"].endswith("/conductor")):
                continue
            view = ctx.gh(project).pr_view(item["pr"])
            if view.get("state") not in (None, "OPEN"):
                continue
            detail = match.group(2) if kind == "gate" else ""
            hold(led, project, n, "dependency_vetting", vetting_reason(item["pr"], detail, kind),
                 resume="verifying",
                 wake={"pr": item["pr"], "kind": kind, "sha": view.get("headRefOid") or ""})
            led.release(project, n, holder=CONDUCTOR)
            moved += 1
            ctx.say(f"{project}#{n}: vetting park → waiting (dependency_vetting)")
        except Exception as exc:  # noqa: BLE001 — retry this item on a later tick
            skipped = True
            ctx.say(f"{project}#{n}: vetting-park migration skipped — {exc}")
    if not skipped:
        led.set_kv(gate, "1")
    return moved
