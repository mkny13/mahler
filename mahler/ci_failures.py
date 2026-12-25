"""Red CI and reruns (split out of ship.py, mahler#1924).

Handles a PR whose CI went red or was cancelled: reruns flaky or stale checks,
reruns CI after a PR-body-only failure, holds the repo when its base branch is
red, records CI failures and requeues items once the base is green again, and
starts fix runs. ship.py re-exports these names, so callers and tests keep
using ship.*.
"""

import hashlib
import json
import re
from datetime import timedelta, timezone

from . import ci_blockers, ci_infra, failures, host_pressure, redact, router, waits
from . import gh as gh_module
from .gh import GHError, checks_state, failing_checks
from .ledger import CONDUCTOR, iso, parse, row_get
from .tick import busy_platforms
from .ci_blocker_detect import detect_ci_blocker


def _quota_kwargs(*args):
    """tick's quota-resume lookup, imported at call time (no import cycle)."""
    from .tick import _quota_resume_kwargs
    return _quota_resume_kwargs(*args)


def _ship():
    """ship.py, looked up at call time: no import cycle, and patch.object(ship, ...)
    in tests still reaches the helpers this module borrows from it (start above all)."""
    from . import ship
    return ship


RERUN_ATTEMPT_GRACE_MINUTES = 5
# Conductor reruns of cancelled-only CI per PR head before it waits (mahler#1530).
# Each wake from that wait allows one more.
CANCELLED_RERUN_LIMIT = 2
_PERMANENT_RERUN_ERRORS = re.compile(r"\b(403|404|422)\b")
_TIME_DEPENDENT_CI = re.compile(r"audit|advisor|advisory|vulnerab|trivy|snyk", re.I)
_UNRELATED_CI = re.compile(r"unrelated|unchanged|not (?:caused|introduced|related)", re.I)


def unrelated_advisory_blocked(outcome):
    return bool(isinstance(outcome, str)
                and re.match(r"^BLOCKED\b", outcome, re.I)
                and (_TIME_DEPENDENT_CI.search(outcome)
                     or re.search(r"lockfile|lock file", outcome, re.I))
                and _UNRELATED_CI.search(outcome))


def _notify_rerun_403(ctx, project):
    key = f"ci-rerun-403:{project}"
    last = ctx.led.get_kv(key)
    if last:
        try:
            if ctx.led.now() - parse(last) < timedelta(days=1):
                return
        except Exception:
            pass
    ctx.led.set_kv(key, iso(ctx.led.now()))
    ctx.ping(
        f"GitHub Actions rerun refused — {project}",
        "GitHub returned HTTP 403: the conductor needs Actions: write permission "
        "to rerun failed workflows. Until it has that, a confirmed flake gets fresh CI "
        "from an empty commit or waits, and other red CI gets a fix run.",
        project=project, priority="high", tags="warning")


def _apply_run_pr_body(led, project, item, pr, gh, view):
    key = f"pr-body:{project}#{item['number']}"
    addition = led.get_kv(key) or ""
    manual = row_get(item, "manual_steps")
    if manual is not None:
        addition = gh_module.merge_pr_body(addition, "## Manual steps for the owner\n" + manual)
    addition = redact.redact(addition)
    if not addition:
        return view
    body = view.get("body") or ""
    updated = gh_module.merge_pr_body(body, addition)
    comment_key = f"pr-body-comment:{project}#{item['number']}:{pr}"
    if updated != body:
        try:
            gh.pr_edit_body(pr, updated)
        except GHError as exc:
            if not re.search(r"\b(?:HTTP\s*)?403\b", str(exc), re.IGNORECASE):
                raise
            digest = hashlib.sha256(addition.encode("utf-8")).hexdigest()
            if led.get_kv(comment_key) != digest:
                gh.comment(pr, addition)
                led.set_kv(comment_key, digest)
            led.set_kv(key, None)
            return view
    led.set_kv(comment_key, None)
    led.set_kv(key, None)
    return {**view, "body": updated}


def _pr_body_failure_runs(gh, view, required):
    """Actions runs only when every relevant failure asks for a missing body section."""
    failures = gh_module.failing_check_urls(
        view.get("statusCheckRollup"), required=required or None)
    if not failures or not hasattr(gh, "failed_job_logs"):
        return None
    runs = []
    for url in failures.values():
        match = gh_module._RUN_URL.search(url or "")
        if not match:
            return None
        run_id = int(match.group(1))
        try:
            logs = gh.failed_job_logs(run_id)
        except GHError as exc:
            # Actions logs may be inaccessible to this project's token (403)
            # or already expired (404).  That only prevents classifying the
            # failure as body-only; it must not suppress the ordinary red-CI
            # fix path.
            if re.search(r"\bHTTP\s+(?:403|404)\b", str(exc), re.IGNORECASE):
                return None
            raise
        section = gh_module.pr_body_missing_section(logs)
        if not section:
            return None
        if not any(row["id"] == run_id for row in runs):
            runs.append({"id": run_id, "section": section})
    return runs


def _refund_body_only_ci_attempt(led, project, n, pr, sha):
    key = f"red:{project}#{n}:{pr}:{sha or ''}"
    if not led.get_kv(f"{key}:charged"):
        return
    try:
        before = json.loads(led.get_kv(f"{key}:before") or "{}")
    except (TypeError, ValueError):
        return
    counters = ("attempts", "esc_tier", "esc_fails")
    if set(before) == set(counters):
        fix_run = led.last_run(project, n, roles=("fix",))
        if not fix_run:
            return
        try:
            attribution = json.loads(led.get_kv(f"ci-fix:{fix_run['id']}") or "{}")
        except (TypeError, ValueError):
            return
        current = led.item(project, n)
        if (attribution.get("cycle") != key
                or attribution.get("before") != before
                or attribution.get("after") != {name: current[name] for name in counters}):
            return
        led.upsert_item(project, n, **before)
        led.set_kv(f"{key}:charged", None)


def _body_rerun_key(project, n, pr):
    return f"pr-body-rerun:{project}#{n}:{pr}"


def _body_rerun_pending(ctx, project, item, pr, view, required):
    key = _ship()._body_rerun_key(project, item["number"], pr)
    raw = ctx.led.get_kv(key)
    if not raw:
        return False
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        ctx.led.set_kv(key, None)
        return False
    if not isinstance(record, dict) or not isinstance(record.get("runs"), list):
        ctx.led.set_kv(key, None)
        return False
    if "previous_sha" in record:
        sha = view.get("headRefOid")
        if sha not in (record["sha"], record["previous_sha"]):
            ctx.led.set_kv(key, None)
            return False
        if sha == record["sha"]:
            state = checks_state(view.get("statusCheckRollup"), required=required or None)
            old_runs = {row["id"] for row in record["runs"]}
            fresh_checks = {}
            for check in view.get("statusCheckRollup") or []:
                match = gh_module._RUN_URL.search(
                    check.get("detailsUrl") or check.get("targetUrl") or "")
                name = check.get("name") or check.get("context")
                if name and match and int(match.group(1)) not in old_runs:
                    fresh_checks[name] = int(match.group(1))
            expected = record.get("checks")
            # Records written by older conductors lack check names.
            appeared = (set(expected).issubset(fresh_checks) if expected
                        else len(set(fresh_checks.values())) >= len(old_runs))
            if appeared and state != "pending":
                ctx.led.set_kv(key, None)
                return False
        _ship()._ci_pending(ctx, project, item, pr, view,
                    reason="waiting for fresh CI after PR-body update")
        return True
    if record.get("sha") != view.get("headRefOid"):
        ctx.led.set_kv(key, None)
        return False
    try:
        expired = ctx.led.now() - parse(record["since"]) > timedelta(
            minutes=RERUN_ATTEMPT_GRACE_MINUTES)
    except (KeyError, TypeError, ValueError):
        ctx.led.set_kv(key, None)
        return False
    if checks_state(view.get("statusCheckRollup"), required=required or None) != "red":
        ctx.led.set_kv(key, None)
        return False
    gh = ctx.gh(project)
    try:
        runs = [gh.actions_run(row["id"]) for row in record["runs"]]
    except (GHError, ValueError, TypeError, KeyError) as exc:
        _ship()._ci_pending(ctx, project, item, pr, view, reason=f"PR-body CI rerun lookup failed: {exc}")
        return True
    if any(run.get("status") != "completed" for run in runs):
        _ship()._ci_pending(ctx, project, item, pr, view, reason="rerunning CI after PR-body update")
        return True
    same_attempt = any(int(run.get("run_attempt") or 0) <= row["attempt"]
                       for run, row in zip(runs, record["runs"]))
    if same_attempt:
        if expired:
            ctx.led.set_kv(key, None)
            return False
        _ship()._ci_pending(ctx, project, item, pr, view, reason="rerunning CI after PR-body update")
        return True
    if all(run.get("conclusion") in ("success", "neutral", "skipped") for run in runs):
        if expired:
            ctx.led.set_kv(key, None)
            return False
        _ship()._ci_pending(ctx, project, item, pr, view, reason="CI rerun passed; refreshing PR checks")
        return True
    ctx.led.set_kv(key, None)
    return False


def _push_empty_commit_for_rerun(gh, path, branch, head, *, authorize=None, before_push=None):
    if not branch or not head:
        raise GHError("PR branch and head are required to trigger fresh CI")
    gh._git(path, "fetch", "--quiet", "origin", f"refs/heads/{branch}")
    actual = gh._git(path, "rev-parse", "FETCH_HEAD")
    if actual != head:
        raise GHError("PR branch changed before triggering fresh CI")
    tree = gh._git(path, "rev-parse", f"{head}^{{tree}}")
    sha = gh._git(path, "commit-tree", tree, "-p", head, "-m", "chore: trigger CI")
    if before_push is not None:
        before_push(sha, True)
    if authorize is not None and not authorize():
        raise GHError("PR or lease changed before triggering fresh CI")
    return gh.push_branch(path, branch, sha, expected_head=head)


def _rerun_pr_body_failure(ctx, project, item, pr, view, required, *, failure=None):
    gh = ctx.gh(project)
    failure = failure or _ship()._pr_body_failure_runs(gh, view, required)
    if not failure or not hasattr(gh, "actions_run") or not hasattr(gh, "push_branch"):
        return False
    body = view.get("body") or ""
    if any(not re.search(
            rf"^#{{1,6}}\s+{re.escape(row['section'])}\s*#*\s*$",
            body, re.IGNORECASE | re.MULTILINE) for row in failure):
        return False
    run_ids = [row["id"] for row in failure]
    done_key = (f"pr-body-rerun-done:{project}#{item['number']}:{pr}:"
                f"{view.get('headRefOid') or ''}")
    if ctx.led.get_kv(done_key):
        return False
    runs = []
    for run_id in run_ids:
        current = gh.actions_run(run_id)
        if current.get("status") != "completed" or not current.get("run_attempt"):
            return False
        runs.append({"id": run_id, "attempt": int(current["run_attempt"])})
    key = _ship()._body_rerun_key(project, item["number"], pr)
    pol = ctx.policy(project)
    branch = view.get("headRefName") or ""
    old_sha = view.get("headRefOid")
    try:
        new_sha = _ship()._push_empty_commit_for_rerun(gh, pol["path"], branch, old_sha)
    except (GHError, ValueError):
        ctx.led.set_kv(key, None)
        raise
    _ship()._refund_body_only_ci_attempt(ctx.led, project, item["number"], pr, old_sha)
    checks = list(gh_module.failing_check_urls(
        view.get("statusCheckRollup"), required=required or None))
    record = {"sha": new_sha, "previous_sha": old_sha, "runs": runs, "checks": checks,
              "since": iso(ctx.led.now())}
    ctx.led.set_kv(key, json.dumps(record))
    ctx.led.set_kv(done_key, "1")
    ctx.led.set_kv(f"pr-body-rerun-done:{project}#{item['number']}:{pr}:{new_sha}", "1")
    _ship()._ci_pending(ctx, project, item, pr, {**view, "headRefOid": new_sha},
                reason="waiting for fresh CI after PR-body update")
    return True


def _stale_red_behind_base(ctx, project, item, pr, view, required):
    """A red PR against a green base may be stale even when GitHub reports
    BLOCKED or UNSTABLE instead of BEHIND; update its branch before handling red CI."""
    if (ctx.dry_run
            or view.get("mergeStateStatus") not in ("BEHIND", "BLOCKED", "UNSTABLE")
            or checks_state(view.get("statusCheckRollup"), required=required) != "red"):
        return False
    base = view.get("baseRefName") or ctx.policy(project).get("base", "main")
    try:
        gh = ctx.gh(project)
        rollup = gh.base_checks(base)
        if checks_state(rollup, required=required or None) != "green":
            return False
        if (view.get("mergeStateStatus") != "BEHIND"
                and gh.base_in_head(ctx.policy(project)["path"], base,
                                    view.get("headRefOid")) is not False):
            return False
    except (GHError, ValueError, TypeError, AttributeError):
        return False
    ctx.led.set_kv(f"reviewed-pr:{project}#{item['number']}", str(pr))
    return _ship()._update_reviewed_pr(ctx, project, item, pr, view)


def _rate_limited(exc):
    return (isinstance(exc, gh_module.GHRateLimit)
            or bool(re.search(r"\brate limit", str(exc), re.I)))


def _awaiting_pushed_ci(view, record):
    """True until every check that was red before the conductor's empty commit has
    reported on the new head. Without this, no checks yet (or the old head's results,
    which GitHub can still return briefly) would read as the new head's verdict."""
    fresh = set()
    awaited = record.get("awaiting") or {}
    for check in view.get("statusCheckRollup") or []:
        name = check.get("name") or check.get("context")
        url = check.get("detailsUrl") or check.get("targetUrl") or ""
        # Only an Actions URL names one execution; other providers may reuse theirs.
        if url != awaited.get(name) or not gh_module._RUN_URL.search(url):
            fresh.add(name)
    return not fresh.issuperset(awaited)


def _ci_rerun_refused(ctx, project, item, pr, view, required, key, record):
    """GitHub refused (403) the rerun that a confirmed CI-RETRY earned (mahler#2348).

    CI never ran again, so nothing is charged and no fix run starts. One empty commit
    per head starts fresh CI instead. Before the push, the new head gets a spent
    allowance, so red CI there is the real second failure and is charged as usual.
    When there is no push left to try, the item waits (D52, cause
    ``ci_rerun_refused``) and ``_ci_rerun`` repeats the request once per resume.
    Always handles the tick."""
    led, gh = ctx.led, ctx.gh(project)
    n, sha, branch = item["number"], view.get("headRefOid"), view.get("headRefName")

    def current():
        fresh = gh.pr_view(pr)
        return (fresh.get("state") == "OPEN"
                and all(fresh.get(k) == view.get(k) for k in
                        ("headRefOid", "headRefName", "baseRefName"))
                and _ship()._ship_lease(ctx, project, item))

    if not current():
        return True
    prefix = f"{project}#{n}:{pr}"
    marker = f"ci-rerun-push:{prefix}:{sha}"
    push = _ship()._kv_json(led, marker)
    if push.get("pushed") and led.now() - parse(push["since"]) < timedelta(
            minutes=RERUN_ATTEMPT_GRACE_MINUTES):
        _ship()._ci_pending(ctx, project, item, pr, {**view, "headRefOid": push["sha"]},
                            reason="waiting for GitHub to show the empty commit")
        return True
    if push:
        outcome = "an empty commit was already tried for this head"
    elif not branch:
        outcome = "the PR has no head branch to push an empty commit to"
    else:
        awaiting = gh_module.failing_check_urls(
            view.get("statusCheckRollup"), required=required or None)

        def before_push(candidate, unchanged):
            push.update(sha=candidate, since=iso(led.now()))
            with led._tx():
                led.set_kv(marker, json.dumps(push))
                led.set_kv(f"ci-rerun-push:{prefix}:{candidate}", json.dumps(push))
                led.set_kv(f"ci-rerun:{prefix}:{candidate}", json.dumps({
                    "done": True, "runs": [], "fix_run": record["fix_run"],
                    "since": push["since"], "awaiting": awaiting}))
        try:
            new_sha = _ship()._push_empty_commit_for_rerun(
                gh, ctx.policy(project)["path"], branch, sha,
                authorize=current, before_push=before_push)
        except (GHError, ValueError) as exc:
            if not current():       # the PR or lease moved, or the push landed after all
                return True
            outcome = f"pushing an empty commit to start fresh CI failed ({exc})"
        else:
            push.update(sha=new_sha, since=iso(led.now()), pushed=True)
            led.set_kv(marker, json.dumps(push))
            led.event("ci_rerun_pushed", project, n, {"pr": pr, "sha": sha, "new_sha": new_sha})
            _ship()._ci_pending(ctx, project, item, pr, {**view, "headRefOid": new_sha},
                                reason="GitHub refused the CI rerun; pushed an empty commit "
                                       "to start fresh CI (no attempt charged)")
            return True
    held = record.get("held") or {}
    record["held"] = {"since": held.get("since") or iso(led.now()),
                      "checks": int(held.get("checks") or 0) + (1 if held else 0)}
    record["waiting"] = True
    led.set_kv(key, json.dumps(record))
    led.set_kv(f"ci:{prefix}", "")      # time spent waiting is not time spent on CI
    waits.hold(led, project, n, "ci_rerun_refused",
               f"PR #{pr}: GitHub refused (HTTP 403) to rerun CI after a confirmed flake: "
               "the conductor needs the `Actions: write` permission on this repo. Fresh CI "
               f"could not be started another way: {outcome}. No attempt was charged. Grant "
               "the permission or rerun the failed jobs by hand",
               resume="verifying", wake={"pr": pr, "sha": sha},
               since=record["held"]["since"], checks=record["held"]["checks"])
    led.release(project, n, holder=CONDUCTOR)
    ctx.say(f"{project}#{n}: PR #{pr} — GitHub refused the CI rerun; waiting without "
            "charging an attempt")
    return True


def _ci_rerun(ctx, project, item, pr, view, required=None):
    """One durable allowance; uncertain POSTs are reconciled, never replayed.

    A refused POST (403) for a confirmed CI-RETRY (the record has ``fix_run``) sets
    ``refused``: until some run shows a new attempt, nothing ran, so the head never
    falls through to a charged fix run (``_ci_rerun_refused``). Without ``fix_run``
    a refusal still falls back to a normal fix run."""
    if ctx.dry_run:
        return False
    led, gh = ctx.led, ctx.gh(project)
    sha, n = view.get("headRefOid"), item["number"]
    key = f"ci-rerun:{project}#{n}:{pr}:{sha}"
    record = _ship()._kv_json(led, key)
    if record.get("done"):
        awaited = record.get("awaiting") or {}
        fresh_red = any(
            url != awaited.get(name)
            for name, url in gh_module.failing_check_urls(
                view.get("statusCheckRollup"), required=required or None
            ).items()
        )
        if not fresh_red and _awaiting_pushed_ci(view, record):
            _ship()._ci_pending(ctx, project, item, pr, view,
                                reason="waiting for fresh CI after the empty commit")
            return True
        return False
    try:
        if record.get("refused"):
            if checks_state(view.get("statusCheckRollup"), required=required) != "red":
                return False            # CI ran again without us: the normal path decides
            if record.get("waiting"):
                # The wait ended (backoff, or the owner said go): ask GitHub once more
                # for each run that still has no new attempt, while observing any
                # run the owner reran by hand.
                for run in record["runs"]:
                    run["requested"] = (
                        gh.actions_run(run["id"]).get("run_attempt", 0) > run["attempt"]
                    )
                del record["waiting"], record["refused"]
                led.set_kv(key, json.dumps(record))
        if not record:
            if checks_state(view.get("statusCheckRollup"), required=required) != "red":
                return False
            selected = gh.ci_retry_runs(sha, view.get("baseRefName"))
            if not selected:
                return False
            record = {"runs": selected, "since": iso(led.now())}
            led.set_kv(key, json.dumps(record))
            led.set_kv(f"ci:{project}#{n}:{pr}", json.dumps({"sha": sha, "since": record["since"]}))
        pending = never_ran = False
        conclusions = []
        for run in record["runs"]:
            if not run.get("requested"):
                if record.get("refused"):   # the permission is missing for every run
                    never_ran = True
                    continue
                fresh = gh.pr_view(pr)
                if (fresh.get("state") != "OPEN" or fresh.get("headRefOid") != sha
                        or fresh.get("baseRefName") != view.get("baseRefName")
                        or not _ship()._ship_lease(ctx, project, item)):
                    return True
                # Reserve before POST: a crash or lost response cannot duplicate it.
                run["requested"] = True
                run["requested_at"] = iso(led.now())
                led.set_kv(key, json.dumps(record))
                try:
                    gh.rerun_failed_jobs(run["id"])
                except GHError as exc:
                    if not record.get("fix_run"):
                        raise
                    if _rate_limited(exc):
                        run["requested"] = False    # certainly not accepted: ask again later
                        led.set_kv(key, json.dumps(record))
                        raise
                    if not re.search(r"\b403\b", str(exc)):
                        raise
                    record["refused"] = never_ran = True
                    led.set_kv(key, json.dumps(record))
                    _ship()._notify_rerun_403(ctx, project)
                    continue
                pending = True
                continue
            observed = gh.actions_run(run["id"])
            if observed.get("run_attempt", 0) <= run["attempt"]:
                if record.get("refused"):
                    never_ran = True
                    continue
                req_str = run.get("requested_at") or record.get("since") or iso(led.now())
                try:
                    elapsed = led.now() - parse(req_str)
                except Exception:
                    elapsed = timedelta(0)
                if elapsed >= timedelta(minutes=RERUN_ATTEMPT_GRACE_MINUTES):
                    record["done"] = True
                    record["unavailable"] = True
                    led.set_kv(key, json.dumps(record))
                    return False
                pending = True
            elif (observed.get("head_sha") != sha
                    or observed.get("status") != "completed"):
                pending = True
            conclusions.append(observed.get("conclusion"))
        if never_ran and not pending and all(c == "success" for c in conclusions):
            return _ci_rerun_refused(ctx, project, item, pr, view, required, key, record)
        rollup = checks_state(view.get("statusCheckRollup"), required=required)
        selected_ids = {str(run["id"]) for run in record["runs"]}
        unmatched_red = False
        for check in view.get("statusCheckRollup") or []:
            if required:
                name = check.get("name")
                context = check.get("context")
                if not ((name and name in required) or (context and context in required)):
                    continue
            if checks_state([check]) != "red":
                continue
            match = re.search(r"/actions/runs/(\d+)(?:/|$)", check.get("detailsUrl") or "")
            if not match or match[1] not in selected_ids:
                unmatched_red = True
        # Only red results belonging to the rerun workflows can be stale.
        # Other failures (including external checks) still need a normal fix.
        if not pending and (any(c not in {"success", "failure", "timed_out", "cancelled"}
                                    for c in conclusions)
                            or (all(c == "success" for c in conclusions)
                                and rollup == "red" and not unmatched_red)
                            or (any(c != "success" for c in conclusions) and rollup != "red")):
            pending = True
        if not pending:
            record["done"] = True
            record.pop("refused", None)
            led.set_kv(key, json.dumps(record))
            return False
    except (GHError, ValueError, TypeError) as exc:
        if (isinstance(exc, GHError) and _PERMANENT_RERUN_ERRORS.search(str(exc))
                and not record.get("refused")
                and not (record.get("fix_run") and _rate_limited(exc))):
            if re.search(r"\b403\b", str(exc)):
                _ship()._notify_rerun_403(ctx, project)
            if not record:
                record = {"runs": [], "since": iso(led.now())}
            record["done"] = True
            record["unavailable"] = True
            led.set_kv(key, json.dumps(record))
            _ship()._ci_pending(ctx, project, item, pr, view,
                        reason=f"CI rerun unavailable: {exc}")
            return True
        _ship()._ci_pending(ctx, project, item, pr, view, reason=f"CI rerun lookup/request uncertain: {exc}")
        return True
    _ship()._ci_pending(ctx, project, item, pr, view, reason="waiting for failed-job rerun attempt")
    return True


def _infra_red_run_ids(view, required):
    """Required red Actions run IDs plus whether any red check is unmapped."""
    run_ids, unmapped = set(), False
    for check in gh_module._effective_checks(view.get("statusCheckRollup")):
        if required and not (check.get("name") in required
                             or check.get("context") in required):
            continue
        if checks_state([check]) != "red":
            continue
        url = check.get("detailsUrl") or check.get("targetUrl") or ""
        match = re.search(r"/actions/runs/(\d+)(?:/|$)", url)
        if match:
            run_ids.add(match[1])
        else:
            unmapped = True
    return run_ids, unmapped


def _infra_pending(ctx, project, item, pr, view, reason):
    _ship()._ci_pending(ctx, project, item, pr, view, reason=reason)
    return True


def _ci_infra_rerun(ctx, project, item, pr, view, required=None):
    """Free, bounded rerun of dependency-registry failures (mahler#2108).

    A durable per-run request marker is written before every POST.  Recorded
    requests are reconciled before inspecting the current rollup or applying
    the cap, because GitHub can leave the old red rollup visible while the new
    attempt is queued, running, or even recently completed.
    """
    if ctx.dry_run:
        return False
    led, gh = ctx.led, ctx.gh(project)
    sha, n = view.get("headRefOid"), item["number"]
    key = f"ci-infra:{project}#{n}:{pr}:{sha}"
    record = _ship()._kv_json(led, key)
    if record.get("unavailable"):
        return False
    now = led.now()
    runs = record.get("retry_runs") or None
    pattern = record.get("pending_pattern")

    # Records written by the first implementation did reserve a whole round
    # before POSTing, but retained no attempt baseline or per-run marker.  Do
    # not replay those uncertain requests.  We can still recognize an active
    # or successful attempt and otherwise fall through after the grace period.
    legacy_ids = record.get("pending_run_ids") or []
    if legacy_ids and not record.get("pending_runs"):
        try:
            requested_at = iso(parse(record["next_at"])
                               - timedelta(minutes=ci_infra.INFRA_BACKOFF_MINUTES))
        except (KeyError, TypeError, ValueError):
            requested_at = iso(now)
        record["pending_runs"] = [
            {"id": run_id, "requested": True, "requested_at": requested_at,
             "legacy": True}
            for run_id in legacy_ids
        ]
        led.set_kv(key, json.dumps(record))

    pending_runs = record.get("pending_runs") or []
    if pending_runs:
        observed_runs = []
        waiting = False
        try:
            for run in pending_runs:
                if not run.get("requested"):
                    continue
                observed = gh.actions_run(run["id"])
                observed_runs.append((run, observed))
                if run.get("legacy"):
                    if observed.get("status") != "completed":
                        waiting = True
                    continue
                attempt = int(observed.get("run_attempt") or 0)
                baseline = int(run.get("attempt") or 0)
                if attempt <= baseline:
                    try:
                        elapsed = now - parse(run["requested_at"])
                    except (KeyError, TypeError, ValueError):
                        elapsed = timedelta(0)
                    if elapsed < timedelta(minutes=RERUN_ATTEMPT_GRACE_MINUTES):
                        waiting = True
                        continue
                    # The POST was reserved and may have reached GitHub, so it
                    # must never be replayed as another free round.
                    record["pending_runs"] = []
                    record["pending_run_ids"] = []
                    record["unavailable"] = True
                    led.set_kv(key, json.dumps(record))
                    return False
                if (observed.get("head_sha") != sha
                        or observed.get("status") != "completed"):
                    waiting = True

            # A partial multi-run submission resumes only markers that were
            # never requested.  Recheck the PR/head/base/lease before each POST.
            for run in pending_runs:
                if run.get("requested"):
                    continue
                fresh = gh.pr_view(pr)
                if (fresh.get("state") != "OPEN" or fresh.get("headRefOid") != sha
                        or fresh.get("baseRefName") != view.get("baseRefName")
                        or not _ship()._ship_lease(ctx, project, item)):
                    return True
                run["requested"] = True
                run["requested_at"] = iso(now)
                led.set_kv(key, json.dumps(record))
                try:
                    gh.rerun_failed_jobs(run["id"])
                except (GHError, ValueError, TypeError) as exc:
                    return _infra_pending(ctx, project, item, pr, view,
                                          f"infra rerun uncertain: {exc}")
                waiting = True

            if waiting or len(observed_runs) < len(pending_runs):
                return _infra_pending(ctx, project, item, pr, view,
                                      "waiting for dependency-infra rerun attempt")

            selected_ids = {str(run["id"]) for run in pending_runs}
            red_ids, unmapped_red = _infra_red_run_ids(view, required)
            conclusions = [observed.get("conclusion") for _, observed in observed_runs]
            if unmapped_red or red_ids - selected_ids:
                record["pending_runs"] = []
                record["pending_run_ids"] = []
                led.set_kv(key, json.dumps(record))
                return False
            if all(conclusion == "success" for conclusion in conclusions):
                if red_ids:
                    return _infra_pending(ctx, project, item, pr, view,
                                          "waiting for successful infra rerun rollup")
                record["pending_runs"] = []
                record["pending_run_ids"] = []
                led.set_kv(key, json.dumps(record))
                return False
            if checks_state(view.get("statusCheckRollup"), required=required) != "red":
                return _infra_pending(ctx, project, item, pr, view,
                                      "waiting for terminal infra rerun rollup")
            if any(run.get("legacy") for run in pending_runs):
                record["pending_runs"] = []
                record["pending_run_ids"] = []
                record["unavailable"] = True
                led.set_kv(key, json.dumps(record))
                return False
            failed = [(run, observed) for run, observed in observed_runs
                      if observed.get("conclusion") != "success"]
            patterns = []
            for run, observed in failed:
                name = ci_infra.classify(gh.failed_job_logs(run["id"]))
                if not name:
                    record["pending_runs"] = []
                    record["pending_run_ids"] = []
                    led.set_kv(key, json.dumps(record))
                    return False
                patterns.append(name)
            # The new attempt finished with the same transient class.  It is
            # now safe to clear the pending round and consider another one.
            runs = [{"id": run["id"], "attempt": int(observed["run_attempt"])}
                    for run, observed in failed]
            pattern = patterns[0]
            record["pending_runs"] = []
            record["pending_run_ids"] = []
            record["retry_runs"] = runs
            record["pending_pattern"] = pattern
            led.set_kv(key, json.dumps(record))
        except (GHError, ValueError, TypeError, KeyError) as exc:
            return _infra_pending(ctx, project, item, pr, view,
                                  f"infra rerun lookup uncertain: {exc}")

    # The cap applies only after the last reserved round has reached a terminal
    # result.  A queued/running third round therefore remains free and pending.
    if int(record.get("count", 0)) >= ci_infra.INFRA_MAX_RERUNS:
        return False
    if checks_state(view.get("statusCheckRollup"), required=required) != "red":
        return False
    if runs is not None:
        red_ids, unmapped_red = _infra_red_run_ids(view, required)
        selected_ids = {str(run["id"]) for run in runs}
        if unmapped_red or red_ids - selected_ids:
            record["retry_runs"] = []
            led.set_kv(key, json.dumps(record))
            return False
    try:
        if runs is None:
            runs = gh.ci_retry_runs(sha, view.get("baseRefName"))
            if not runs:
                return False
            if required:
                required_run_ids, unmapped = _infra_red_run_ids(view, required)
                if (unmapped or not required_run_ids
                        or not required_run_ids.issubset(
                            {str(run["id"]) for run in runs})):
                    return False
                runs = [run for run in runs if str(run["id"]) in required_run_ids]
            patterns = []
            for run in runs:
                name = ci_infra.classify(gh.failed_job_logs(run["id"]))
                if not name:
                    return False
                patterns.append(name)
            pattern = patterns[0]
    except (GHError, ValueError, TypeError, KeyError):
        return False

    if not record.get("next_at"):
        # Persist the classified selection so backoff ticks never re-derive it
        # (a GitHub error or emptied run list must not fall to the charged path).
        record = {"count": int(record.get("count", 0)), "pending_run_ids": [],
                  "retry_runs": [{"id": run["id"],
                                  "attempt": int(run.get("attempt") or 0)}
                                 for run in runs],
                  "pending_pattern": pattern,
                  "next_at": iso(now + timedelta(minutes=ci_infra.INFRA_BACKOFF_MINUTES))}
        led.set_kv(key, json.dumps(record))
    if now < parse(record["next_at"]):
        return _infra_pending(ctx, project, item, pr, view,
                              f"waiting for infra backoff ({pattern})")

    try:
        fresh = gh.pr_view(pr)
        if (fresh.get("state") != "OPEN" or fresh.get("headRefOid") != sha
                or fresh.get("baseRefName") != view.get("baseRefName")
                or not _ship()._ship_lease(ctx, project, item)):
            return True
        count = int(record.get("count", 0)) + 1
        pending_runs = [
            {"id": run["id"], "attempt": int(run.get("attempt") or 0),
             "requested": False}
            for run in runs
        ]
        record.update(
            count=count,
            next_at=iso(now + timedelta(minutes=ci_infra.INFRA_BACKOFF_MINUTES)),
            pending_run_ids=[run["id"] for run in pending_runs],
            pending_runs=pending_runs,
            pending_pattern=pattern,
            retry_runs=[],
        )
        led.set_kv(key, json.dumps(record))
        led.event("ci_infra_rerun", project, n,
                  {"pr": pr, "sha": sha, "pattern": pattern, "count": count,
                   "max": ci_infra.INFRA_MAX_RERUNS})
        for run in pending_runs:
            fresh = gh.pr_view(pr)
            if (fresh.get("state") != "OPEN" or fresh.get("headRefOid") != sha
                    or fresh.get("baseRefName") != view.get("baseRefName")
                    or not _ship()._ship_lease(ctx, project, item)):
                return True
            run["requested"] = True
            run["requested_at"] = iso(now)
            led.set_kv(key, json.dumps(record))  # durable before this POST
            try:
                gh.rerun_failed_jobs(run["id"])
            except (GHError, ValueError, TypeError) as exc:
                return _infra_pending(ctx, project, item, pr, view,
                                      f"infra rerun uncertain: {exc}")
    except (GHError, ValueError, TypeError, KeyError) as exc:
        return _infra_pending(ctx, project, item, pr, view,
                              f"infra rerun lookup/request uncertain: {exc}")
    return _infra_pending(ctx, project, item, pr, view,
                          f"infra rerun {count}/{ci_infra.INFRA_MAX_RERUNS}")


_BILLING_NOTE = re.compile(
    r"job was not started because\b.*(?:payments have failed|spending limit)", re.I | re.S)


def is_billing_stop(gh, url):
    """True when the Actions job behind a failed check never started because the
    repo's allowance or spending limit is used up (mahler#2411).

    GitHub reports that as an ordinary ``failure``, but with no runner, no steps,
    no log, and an annotation saying so. All of these must hold. A lookup GitHub
    refuses for good is not proof; a transient one raises GHError."""
    match = gh_module._JOB_URL.search(url or "")
    if not match or not hasattr(gh, "actions_job"):
        return False
    try:
        job = gh.actions_job(match[1])
        if job.get("conclusion") != "failure" or job.get("runner_id") or job.get("steps"):
            return False
        return any(_BILLING_NOTE.search(note.get("message") or "")
                   for note in gh.check_run_annotations(match[1]))
    except GHError as exc:
        if _PERMANENT_RERUN_ERRORS.search(str(exc)) and not _rate_limited(exc):
            return False
        raise


def _month(when):
    """The UTC month an Actions allowance belongs to, e.g. "2026-12"."""
    return when.astimezone(timezone.utc).strftime("%Y-%m")


def billing_stop(gh, rollup, required=None, *, include_mixed=False):
    """``{"runs", "month"}`` when CI is red only because of billing stops, else None.

    ``month`` is when GitHub last refused, not when Mahler noticed. A job that was
    cancelled alongside (matrix fail-fast) has no code cause either, so it does not
    make this a real failure; any other bad check does. With ``include_mixed``,
    return billing evidence with ``mixed`` set when a real failure is also present."""
    runs, times, refused, mixed = set(), [], False, False
    for check in gh_module._effective_checks(rollup):
        if required and not (check.get("name") in required
                             or check.get("context") in required):
            continue
        if checks_state([check]) != "red":
            continue
        url = check.get("detailsUrl") or check.get("targetUrl") or ""
        if (check.get("conclusion") or check.get("state") or "").upper() != "CANCELLED":
            if not is_billing_stop(gh, url):
                if not include_mixed:
                    return None
                mixed = True
            else:
                refused = True
                times.append(_check_time(check))
        run = gh_module._RUN_URL.search(url)
        if run:
            runs.add(int(run[1]))
    if not refused:
        return None
    times = [t for t in times if t]
    result = {"runs": sorted(runs), "month": _month(max(times)) if times else None}
    if mixed:
        result["mixed"] = True
    return result


def billing_stop_run(gh, run):
    """True when a finished Actions run failed only because of billing stops
    (mahler#2442). Lookup errors are treated as in `is_billing_stop`."""
    if run.get("conclusion") != "failure":
        return False
    try:
        jobs = gh.actions_run_jobs(run["id"], run.get("run_attempt") or 1)
    except GHError as exc:
        if _PERMANENT_RERUN_ERRORS.search(str(exc)) and not _rate_limited(exc):
            return False
        raise
    return bool(billing_stop(gh, [
        {"name": job.get("name"), "conclusion": job.get("conclusion"),
         "detailsUrl": f"/actions/runs/{run['id']}/job/{job['id']}"} for job in jobs]))


def end_billing_spell(led, project, view):
    """Forget the project's blocked spell once an Actions job that started after it
    began has passed, so a later refusal is a new spell with its own ping (mahler#2442).

    A job that was already running when the allowance ran out proves nothing, and
    neither does a skipped job or another CI provider."""
    key = f"ci-billing:{project}"
    since = _ship()._kv_json(led, key).get("since")
    if not since:
        return
    for check in gh_module._effective_checks(view.get("statusCheckRollup")):
        if (check.get("conclusion") != "SUCCESS"
                or not gh_module._RUN_URL.search(check.get("detailsUrl") or "")):
            continue
        started = _check_time({"startedAt": check.get("startedAt") or check.get("completedAt")})
        if started and started > parse(since):
            led.set_kv(key, None)
            return


def billing_rerun_key(project, n, pr, sha):
    return f"ci-billing-rerun:{project}#{n}:{pr}:{sha}"


def _ci_billing(ctx, project, item, pr, view, required=None):
    """Red CI that GitHub refused to start for billing reasons (mahler#2411).

    No code change can fix it, so it charges no attempt, starts no fix run and is not
    rerun here: the item waits (D52, cause ``ci_billing``) and `waits._wake_ci_billing`
    reruns it once the allowance is back. The project keeps one record per blocked
    spell, so the owner hears about it once, not once per PR. Returns "mixed" when
    a real failure also needs handling, True when held, and False otherwise."""
    if ctx.dry_run or checks_state(view.get("statusCheckRollup"), required=required) != "red":
        return False
    led, n, sha = ctx.led, item["number"], view.get("headRefOid") or ""
    try:
        stop = billing_stop(ctx.gh(project), view.get("statusCheckRollup"), required,
                            include_mixed=True)
    except (GHError, ValueError, TypeError) as exc:
        _ship()._ci_pending(ctx, project, item, pr, view,
                            reason=f"Actions billing lookup uncertain: {exc}")
        return True
    if not stop:
        return False
    if stop.get("mixed"):
        return "mixed"
    now = led.now()
    requested = _ship()._kv_json(led, billing_rerun_key(project, n, pr, sha)).get("at")
    if requested and now - parse(requested) < timedelta(minutes=RERUN_ATTEMPT_GRACE_MINUTES):
        _ship()._ci_pending(ctx, project, item, pr, view,
                            reason="waiting for the rerun of CI that billing had blocked")
        return True
    if not _ship()._ship_lease(ctx, project, item):
        return True
    month = stop["month"] or _month(now)
    wake = {"pr": pr, "sha": sha, "run_ids": stop["runs"], "month": month}
    ping = False
    # A refusal from before the latest reset is already due a rerun: nothing to tell.
    if month >= _month(now):
        key = f"ci-billing:{project}"
        spell = _ship()._kv_json(led, key)
        if not spell or month > spell["month"]:
            spell = {"since": iso(now), "month": month, "pinged": False}
        ping, spell["pinged"] = not spell["pinged"], True
        led.set_kv(key, json.dumps(spell))
        wake["spell"] = spell["since"]
    reason = (f"PR #{pr}: GitHub did not start CI because the repo's Actions allowance or "
              "spending limit is used up. This is not a code failure. Mahler reruns it after "
              "the monthly reset (the 1st, UTC) or once the repo is public")
    led.set_kv(f"ci:{project}#{n}:{pr}", "")    # time spent waiting is not time spent on CI
    waits.hold(led, project, n, "ci_billing", reason, resume="verifying", wake=wake)
    led.release(project, n, holder=CONDUCTOR)
    ctx.say(f"{project}#{n}: PR #{pr} — Actions billing blocked CI; waiting without "
            "charging an attempt")
    if ping:
        ctx.ping(f"Actions allowance used up — {project}",
                 "GitHub is not starting this repo's CI: its Actions allowance or spending "
                 "limit is used up. Mahler holds the affected PRs and retries after the "
                 "monthly reset (the 1st, UTC) or once the repo is public. To go sooner, "
                 "raise the limit and re-run the failed checks on GitHub.",
                 project=project, priority="high", tags="warning", card=False)
    return True


def _ci_cancelled(ctx, project, item, pr, view, required=None):
    """Red CI whose only bad checks were cancelled (mahler#1530).

    A cancelled check (a runner that never came, a concurrency cancel, an
    Actions outage or billing stop) has no code cause, so a fix run cannot help
    and must not spend an attempt. The conductor reruns the cancelled workflow
    runs itself, ``CANCELLED_RERUN_LIMIT`` times per head, reserving each
    request durably before the POST like ``_ci_rerun``. When the budget is
    spent it waits (D52, cause ``ci_cancelled``) with no charge; each wake
    allows one more rerun, and the usual backstop asks the owner after
    ``wait_escalate_hours``. True when this tick is handled."""
    if ctx.dry_run:
        return False
    rollup = view.get("statusCheckRollup")
    if not gh_module.cancelled_only(rollup, required):
        return False
    led, n, sha = ctx.led, item["number"], view.get("headRefOid") or ""
    key = f"ci-cancel:{project}#{n}:{pr}:{sha}"
    rec = _ship()._kv_json(led, key)
    if not rec:
        rec = {"reruns": [], "since": iso(led.now())}
    reruns = rec.setdefault("reruns", [])
    gh = ctx.gh(project)
    try:
        last = reruns[-1] if reruns else None
        if last and not last.get("settled"):
            waiting = False
            for run in last["runs"]:
                observed = gh.actions_run(run["id"])
                if (observed.get("run_attempt", 0) <= run["attempt"]
                        or observed.get("status") != "completed"):
                    waiting = True
            try:
                elapsed = led.now() - parse(last["requested_at"])
            except Exception:
                elapsed = timedelta(0)
            if waiting and elapsed < timedelta(minutes=RERUN_ATTEMPT_GRACE_MINUTES):
                _ship()._ci_pending(ctx, project, item, pr, view,
                            reason="waiting for the rerun of cancelled CI")
                return True
            last["settled"] = True
            led.set_kv(key, json.dumps(rec))
        run_ids = gh_module.cancelled_run_ids(rollup, required)
        limit = rec.get("limit", CANCELLED_RERUN_LIMIT)
        if run_ids and len(reruns) < limit:
            fresh = gh.pr_view(pr)
            if (fresh.get("state") != "OPEN" or fresh.get("headRefOid") != sha
                    or fresh.get("baseRefName") != view.get("baseRefName")
                    or not _ship()._ship_lease(ctx, project, item)):
                return True
            runs = []
            for run_id in run_ids:
                observed = gh.actions_run(run_id)
                if observed.get("head_sha") != sha:
                    runs = []
                    break
                runs.append({"id": run_id, "attempt": observed.get("run_attempt", 0)})
            if runs:
                # Reserve before POST: a crash or lost response cannot repeat it.
                reruns.append({"runs": runs, "requested_at": iso(led.now())})
                led.set_kv(key, json.dumps(rec))
                for run in runs:
                    gh.rerun_run(run["id"])
                led.event("ci_cancelled_rerun", project, n,
                          {"pr": pr, "sha": sha, "runs": [r["id"] for r in runs],
                           "rerun": len(reruns)})
                _ship()._ci_pending(ctx, project, item, pr, view,
                            reason=f"CI was cancelled; conductor rerun {len(reruns)} "
                                   f"of {limit} (no attempt charged)")
                return True
    except (GHError, ValueError, TypeError, KeyError) as exc:
        if isinstance(exc, GHError) and _PERMANENT_RERUN_ERRORS.search(str(exc)):
            if re.search(r"\b403\b", str(exc)):
                _ship()._notify_rerun_403(ctx, project)
            rec["limit"] = len(reruns)        # no more POSTs for this head until a wake
            led.set_kv(key, json.dumps(rec))
        else:
            _ship()._ci_pending(ctx, project, item, pr, view,
                        reason=f"cancelled-CI rerun lookup/request uncertain: {exc}")
            return True
    # Nothing left to try for this head: wait without charging an attempt.
    held = rec.get("held") or {}
    reason = (f"PR #{pr}: CI was cancelled before it could report, and "
              f"{len(reruns)} conductor rerun(s) did not help. This is not a code "
              "failure: check that the workflow's runs-on label is still a supported image "
              "(GitHub retires old macOS/Ubuntu labels), runner availability, or Actions billing")
    rec["held"] = {"since": held.get("since") or iso(led.now()),
                   "checks": int(held.get("checks") or 0) + (1 if held else 0)}
    led.set_kv(key, json.dumps(rec))
    waits.hold(led, project, n, "ci_cancelled", reason, resume="verifying",
               wake={"pr": pr, "sha": sha}, since=rec["held"]["since"],
               checks=rec["held"]["checks"])
    led.release(project, n, holder=CONDUCTOR)
    ctx.say(f"{project}#{n}: PR #{pr} — CI keeps getting cancelled; waiting without "
            "charging an attempt")
    return True


def _check_time(check):
    for field in ("completedAt", "startedAt"):
        value = check.get(field)
        if isinstance(value, str) and value:
            try:
                return parse(value)
            except ValueError:
                continue
    return None


def _base_recheck(ctx, project, item, pr, view):
    """Reconcile a reserved base rerun before spending a red-CI attempt."""
    if ctx.dry_run or checks_state(view.get("statusCheckRollup")) != "red":
        return False
    led, gh = ctx.led, ctx.gh(project)
    if not hasattr(gh, "base_checks"):
        return False
    base = view.get("baseRefName") or ctx.policy(project).get("base", "main")
    sha = view.get("headRefOid") or ""
    pointer = f"base-recheck-pr:{project}#{item['number']}:{pr}:{sha}"
    run_id = led.get_kv(pointer)
    record = {}
    try:
        if not run_id:
            if _ship().repo_wide_red(ctx, project, view):
                return False
            required = _ship()._required_checks(ctx, project, base)
            if not required:
                return False
            last = led.last_run(project, item["number"], roles=("build", "fix"))
            outcome = (row_get(last, "outcome", "") or "") if last else ""
            blocked = bool(last and last["role"] == "fix"
                           and unrelated_advisory_blocked(outcome))
            base_rollup = gh_module._effective_checks(gh.base_checks(base))
            for check in gh_module._effective_checks(view.get("statusCheckRollup")):
                name = check.get("name") or check.get("context")
                if name not in required or checks_state([check]) != "red":
                    continue
                url = check.get("detailsUrl") or check.get("targetUrl") or ""
                step = _ship()._failed_step(gh, url)
                if not blocked and not (step and _TIME_DEPENDENT_CI.search(step)):
                    continue
                for other in base_rollup:
                    if (other.get("name") != name
                            or checks_state([other]) != "green"):
                        continue
                    base_time = _check_time(other)
                    match = gh_module._RUN_URL.search(other.get("detailsUrl") or "")
                    if not base_time or not match:
                        continue
                    pr_time = _check_time(check)
                    if not pr_time:
                        pr_match = gh_module._RUN_URL.search(url)
                        if pr_match:
                            pr_run = gh.actions_run(int(pr_match[1]))
                            for field in ("updated_at", "run_started_at", "created_at"):
                                pr_time = _check_time({"startedAt": pr_run.get(field)})
                                if pr_time:
                                    break
                    if pr_time and base_time < pr_time:
                        run_id = match[1]
                        break
                if run_id:
                    break
            if not run_id:
                return False
        key = f"base-recheck:{project}:{base}:{run_id}:{sha}"
        record = _ship()._kv_json(led, key)
        if record.get("done") or record.get("unavailable"):
            return False
        if not record:
            observed = gh.actions_run(int(run_id))
            attempt = observed.get("run_attempt")
            if (type(attempt) is not int or attempt < 1
                    or observed.get("head_sha") != gh.branch_sha(base)):
                return False
            fresh = gh.pr_view(pr)
            if (fresh.get("state") != "OPEN" or fresh.get("headRefOid") != sha
                    or fresh.get("baseRefName") != view.get("baseRefName")
                    or not _ship()._ship_lease(ctx, project, item)):
                return True
            record = {"attempt": attempt, "since": iso(led.now())}
            with led._tx():
                led.set_kv(key, json.dumps(record))
                led.set_kv(pointer, run_id)
            gh.rerun_run(int(run_id))
            _ship()._ci_pending(ctx, project, item, pr, view,
                                reason="waiting for stale base CI recheck")
            return True
        led.set_kv(pointer, run_id)
        observed = gh.actions_run(int(run_id))
        elapsed = led.now() - parse(record["since"])
        if observed.get("status") != "completed":
            _ship()._ci_pending(ctx, project, item, pr, view,
                                reason="waiting for stale base CI recheck")
            return True
        if observed.get("run_attempt", 0) <= record["attempt"]:
            if elapsed < timedelta(minutes=RERUN_ATTEMPT_GRACE_MINUTES):
                _ship()._ci_pending(ctx, project, item, pr, view,
                                    reason="waiting for stale base CI recheck")
                return True
            record["unavailable"] = True
        elif observed.get("conclusion") not in ("success", "neutral", "skipped"):
            rollup = gh.base_checks(base)
            if (checks_state(rollup, required=_ship()._required_checks(ctx, project, base))
                    != "red" and not _ship().repo_wide_red(ctx, project, view)):
                _ship()._ci_pending(ctx, project, item, pr, view,
                                    reason="waiting for refreshed base CI results")
                return True
        record["done"] = True
        led.set_kv(key, json.dumps(record))
        return False
    except (GHError, ValueError, TypeError, KeyError, AttributeError) as exc:
        if isinstance(exc, GHError) and _PERMANENT_RERUN_ERRORS.search(str(exc)):
            if run_id:
                record.update(done=True, unavailable=True)
                led.set_kv(f"base-recheck:{project}:{base}:{run_id}:{sha}", json.dumps(record))
            if re.search(r"\b403\b", str(exc)):
                _ship()._notify_rerun_403(ctx, project)
            ctx.say(f"{project}: base CI recheck unavailable — {exc}")
            return False
        _ship()._ci_pending(ctx, project, item, pr, view,
                            reason=f"base CI recheck lookup/request uncertain: {exc}")
        return True


def fix_route(ctx, project, item):
    """What routing a fix run on `item` asks for: the shape `_red_ci` and the
    review-triggered fix route with. Read-only."""
    size = next((l.split(":", 1)[1] for l in json.loads(row_get(item, "labels", "[]"))
                 if l.startswith("size:")), None)
    tier = max(router.cap_escalation(ctx.cfg, ctx.policy(project), row_get(item, "esc_tier", 0),
                                     size, pin=item["pin"]),
               router.risk_min_tier(row_get(item, "title", "")))
    if size == "l" or (tier >= 2 and size == "s"):
        size = "m"
    return {"pin": item["pin"], "size": size, "min_tier": tier}


def fix_exhausted(ctx, project, item, cycle_key):
    """True when this is an uncounted failure cycle that would spend the last
    attempt, so no fix run follows it. Read-only."""
    if ctx.led.get_kv(cycle_key):
        return False
    attempts = item["attempts"] + (
        0 if _ship()._explored_head(ctx.led, project, item["number"]) else 1)
    return attempts >= ctx.policy(project)["max_attempts"]


def launchable(ctx, project, items):
    """(item, route) for each of `items` whose red CI a fix run could pick up
    (DESIGN D63). Read-only: the last ship pass's ledger evidence, no GitHub calls."""
    led, out = ctx.led, []
    blocker = ci_blockers.active(led, project, clear=False)
    for item in items:
        n, pr = item["number"], item["pr"]
        if not pr or ci_blockers.holds(blocker, n):
            continue
        ci = _ship()._kv_json(led, f"ci:{project}#{n}:{pr}")
        if ci.get("state") != "red":
            continue
        key = f"red:{project}#{n}:{pr}:{ci.get('sha') or ''}"
        if fix_exhausted(ctx, project, item, key):
            continue
        out.append((item, {**fix_route(ctx, project, item), "resume_key": key}))
    return out


def _red_ci(ctx, project, item, pr, view, *, allow_exhausted=False):
    """Red CI on a verifying item: a fix run (D18's second run role) starts on
    the PR's head branch, its prompt carrying the failing-log tail (runner
    fetches it). Routing is the build routing (D8), and `max_attempts` caps
    build and fix runs together — each red cycle counts as an attempt — then
    escalation as today (retry_or_fail's stuck branch). A body-only failure
    gets one provisional fix past that ceiling so the run can supply the
    required section; the conductor refunds it when rerunning that check.

    This runs every tick while the PR stays red, so the counting above must
    fire once per CI cycle, not once per tick (mahler#232): the same head sha
    is re-observed on every tick that a fix run couldn't start (no free slot,
    no platform), and previously re-incremented esc_fails/esc_tier and
    re-evaluated the max_attempts cutoff each time. It's now gated behind the
    same per-sha key already used to dedupe the ping. Ticks after the first
    still retry starting a fix run — a platform may free up — without
    counting a cycle already counted.
    """
    led, cfg, n = ctx.led, ctx.cfg, item["number"]
    if _base_recheck(ctx, project, item, pr, view):
        return
    pol = ctx.policy(project)
    head = view.get("headRefName") or item["branch"]
    last = led.last_run(project, n, roles=("build", "fix"))
    explore_failure = _ship()._explored_head(led, project, n)
    attempts = item["attempts"] + (0 if explore_failure else 1)
    size = next((l.split(":", 1)[1] for l in json.loads(row_get(item, "labels", "[]"))
                 if l.startswith("size:")), None)
    cur_tier = router.cap_escalation(cfg, pol, row_get(item, "esc_tier", 0),
                                     size, pin=item["pin"])
    if cur_tier != row_get(item, "esc_tier", 0):
        led.upsert_item(project, n, esc_tier=cur_tier)
    key = f"red:{project}#{n}:{pr}:{view.get('headRefOid') or ''}"
    _ship()._clear_charged_if_fix_completed(led, project, n, key)
    if led.get_kv(f"{key}:charged"):
        attempts = item["attempts"]
    if not led.get_kv(key):
        led.set_kv(f"{key}:before", json.dumps({k: item[k] for k in ("attempts", "esc_tier", "esc_fails")}))
        led.set_kv(key, iso(led.now()))

        # Red on the same job and step as the base branch is not this PR's
        # failure: hold on any attempt, before charging or escalating (mahler#1593).
        if not explore_failure and _ship().repo_wide_red(ctx, project, view):
            _ship().hold_repo_wide(ctx, project, n, pr, key,
                           f"CI red on PR #{pr}, but the same check fails on the base "
                           "branch: the failure is repo-wide")
            if not ci_blockers.active(led, project):
                try:
                    detect_ci_blocker(ctx, project)
                except Exception as e:          # noqa: BLE001 — the hold already stands
                    ctx.say(f"{project}: CI blocker detection failed — {e}")
            return

        cur_fails = row_get(item, "esc_fails", 0)
        new_fails = cur_fails + (0 if explore_failure else 1)
        new_tier = cur_tier
        last_platform = last["platform"] if last else None
        run_tier = router.tier_of(cfg.get("platforms", {}).get(last_platform, {})) if last_platform else 1
        if not explore_failure and new_fails >= 2:
            # Reaching the highest eligible tier does not end retries; the
            # normal max_attempts guard below remains the stopping condition.
            new_tier = router.cap_escalation(cfg, pol, max(cur_tier, run_tier) + 1,
                                              size, pin=item["pin"])
            new_fails = 0
            ctx.say(f"{project}#{n}: escalated to tier {new_tier} after red CI on tier <= {max(cur_tier, run_tier)}")
            led.event("escalated", project, n, {"tier_from": cur_tier, "tier_to": new_tier,
                      "platform": last_platform, "reason": "red CI"})

        if not explore_failure and attempts >= pol["max_attempts"] and not allow_exhausted:
            led.set_state(project, n, "failed",
                          f"CI still red on PR #{pr} after {attempts} attempts",
                          attempts=attempts, esc_tier=new_tier, esc_fails=new_fails)
            _ship()._record_ci_failed(ctx, project, n, pr, view)
            failures.report(ctx, project, n, "ci_failed", run=last, branch=head)
            ctx.ping(f"Stuck — {project} #{n}",
                     f"CI stayed red ({attempts} attempts). Comment `/mahler go` to retry.",
                     project, n, priority="high", tags="warning", card=True)
            led.release(project, n, holder=CONDUCTOR)
            return

        led.upsert_item(project, n, esc_tier=new_tier, esc_fails=new_fails)
        cur_tier = new_tier
        ctx.ping(f"CI red — {project} #{n}",
                 f"PR #{pr} failed CI; the conductor starts a fix run on it",
                 project, n, priority="high", tags="warning", card=True)

    active = led.active_runs()
    effective_min_tier = max(cur_tier, router.risk_min_tier(row_get(item, "title", "")))
    busy = busy_platforms(cfg, active)
    real_size = size
    if size == "l":
        size = "m"
    if effective_min_tier >= 2 and size == "s":
        size = "m"
    if len(active) >= host_pressure.effective_cap(cfg, led, ctx):
        ctx.say(f"{project}#{n}: PR #{pr} — CI red, but every run slot is busy; "
                "the fix waits for the next tick")
        reasons = []
        if _ship()._stall_due(ctx, project, item, "fix"):
            _, reasons = router.pick_for_project(
                cfg, led, pol, "fix", item["pin"], busy, size=size,
                min_tier=effective_min_tier, burst_lines=ctx.burst_lines, item=item)
            _, soft_reasons, _ = _ship()._stall_soft_candidate(
                ctx, project, item, "fix", item["pin"], busy, size,
                effective_min_tier)
            reasons = soft_reasons or reasons
        _ship()._fix_wait(ctx, project, item, key, "every run slot is busy",
                  required_tier=effective_min_tier)
        _ship()._stall_ping(ctx, project, item, "fix", reasons)
        return
    # For fix runs, treat size:l as size:m so a CI fix never needs Opus by size alone (DESIGN D21)
    # D26: route within the project's declared accounts: fallback order,
    # equal round-robin, or an explicit cross-account priority.
    capacity = router.capacity_recovery(
        cfg, led, pol, "fix", item["pin"], busy, size=size,
        min_tier=effective_min_tier, burst_lines=ctx.burst_lines, item=item)
    source = _ship()._resume_source(ctx, project, item, head, key, busy, size, effective_min_tier)
    stall_escalation = None
    platform = source["platform"] if source else router.explore_for_project(
        cfg, led, pol, item, "fix", busy, size=real_size,
        scorecard_rows=getattr(ctx, "scorecard_rows", None), burst_lines=ctx.burst_lines, min_tier=effective_min_tier)
    explore = source is None and platform is not None
    reasons = []
    if explore:
        size = real_size
        ctx.say(f"{project}#{n}: trying {platform} (fix exploration)")
    elif source is None:
        if not capacity[0] or capacity[2]:
            if not _ship()._stall_due(ctx, project, item, "fix"):
                _ship()._fix_wait(ctx, project, item, key, "no eligible route with capacity",
                          required_tier=effective_min_tier, capacity=capacity)
                return
        platform, reasons = router.pick_for_project(
            cfg, led, pol, "fix", item["pin"], busy, size=size,
            scorecard_rows=getattr(ctx, "scorecard_rows", None), burst_lines=ctx.burst_lines, min_tier=effective_min_tier,
            item=item)
        if not platform and _ship()._stall_due(ctx, project, item, "fix"):
            platform, reasons, stall_escalation = _ship()._stall_soft_candidate(
                ctx, project, item, "fix", item["pin"], busy, size, effective_min_tier)
    if not platform:
        ctx.say(f"{project}#{n}: PR #{pr} — CI red, no platform for a fix run — "
                f"{'; '.join(reasons)}")
        _ship()._fix_wait(ctx, project, item, key, "; ".join(reasons) or "no eligible route",
                  required_tier=effective_min_tier, capacity=capacity)
        _ship()._stall_ping(ctx, project, item, "fix", reasons)
        return
    resume_kw = ({"resume_from": source["id"], "resume_cycle": key} if source
                 else _quota_kwargs(
                     ctx, project, {**item, "branch": head}, "fix", platform))
    led.upsert_item(project, n, branch=head)
    conductor = led.lease(project, n)
    handoff_from = ((CONDUCTOR, conductor["epoch"])
                    if conductor and (conductor["holder"] == CONDUCTOR
                                      or conductor["holder"].endswith("/conductor")) else None)
    if _ship().start(ctx, project, {**item, "branch": head}, "fix", platform,
             handoff_from=handoff_from, size=size, fix_reason="ci",
             **({"explore": True} if explore else {}),
             **resume_kw):
        led.set_kv(f"reviewfix-status:{project}#{n}", None)
        led.upsert_item(project, n, attempts=attempts)
        led.set_kv(f"{key}:charged", "1")
        if allow_exhausted:
            # One PR-body-only fix may cross the ordinary attempt ceiling so
            # it can supply the section. A successful body update refunds its
            # provisional charge before the conductor reruns CI.
            led.set_kv(f"{key}:body-fix", "1")
        launched = led.last_run(project, n, roles=("fix",))
        if launched:
            failing = failing_checks(view.get("statusCheckRollup"))
            trigger = ", ".join(failing) if failing else "failing checks"
            led.set_kv(f"fix-trigger:{launched['id']}", trigger)
            led.set_kv(f"ci-fix:{launched['id']}", json.dumps({
                "cycle": key, "pr": pr, "sha": view.get("headRefOid"),
                "before": _ship()._kv_json(led, f"{key}:before"),
                "after": {k: led.item(project, n)[k] for k in ("attempts", "esc_tier", "esc_fails")}}))
        _ship()._record_fix_charge(led, project, n, key, _ship()._kv_json(led, f"{key}:before"))
        if stall_escalation:
            _ship()._stall_escalation_event(ctx, project, item, "fix", platform,
                                    *stall_escalation)
    else:
        _ship()._stall_ping(ctx, project, item, "fix", reasons)


def repo_wide_red(ctx, project, view):
    """True when a red PR's failure is not its own (mahler#1261): a project CI hold is
    active, or a check failing on the PR also fails on the base branch's latest run,
    in the same failing step when both steps are known (mahler#1593)."""
    led = ctx.led
    if ci_blockers.active(led, project):
        return True
    base = view.get("baseRefName") or ctx.policy(project).get("base", "main")
    try:
        gh = ctx.gh(project)
        if not hasattr(gh, "base_checks"):
            return False
        required = _ship()._required_checks(ctx, project, base)
        base_rollup = gh.base_checks(base)
        base_urls = gh_module.failing_check_urls(base_rollup, required)
        shared = _ship().shared_failures(gh, view.get("statusCheckRollup"), base_rollup, required)
        # A base job that billing never started, or one cancelled alongside it, says
        # nothing about this PR's failure.
        return (any(not is_billing_stop(gh, base_urls.get(name)) for name in shared)
                and not billing_stop(gh, base_rollup, required))
    except (GHError, ValueError, TypeError, AttributeError) as exc:
        ctx.say(f"{project}: repo-wide CI check failed — {exc}")
        return False


def _failed_step(gh, url):
    """The failing step behind a check's detailsUrl; None when unknown."""
    if not url or not hasattr(gh, "failed_step"):
        return None
    try:
        step = gh.failed_step(url)
    except (GHError, ValueError, TypeError, KeyError):
        return None
    return step if isinstance(step, str) and step else None


def shared_failures(gh, rollup, other, required=None):
    """Checks failing in both rollups on the same job and step (mahler#1593).

    Steps are compared only when both are known (Actions jobs); a check whose
    step can't be read on either side matches by job name, as before."""
    mine = gh_module.failing_check_urls(rollup, required)
    theirs = gh_module.failing_check_urls(other, required)
    shared = []
    for name in mine:
        if name not in theirs:
            continue
        a, b = _ship()._failed_step(gh, mine[name]), _ship()._failed_step(gh, theirs[name])
        if a is None or b is None or a.casefold() == b.casefold():
            shared.append(name)
    return shared


def _record_ci_failed(ctx, project, n, pr, view):
    """Remember what a `ci_failed` park saw, so the item can be re-queued once
    if its failing check later passes on a newer base commit (mahler#1593)."""
    led = ctx.led
    base = view.get("baseRefName") or ctx.policy(project).get("base", "main")
    base_sha = None
    try:
        gh = ctx.gh(project)
        required = _ship()._required_checks(ctx, project, base)
        if hasattr(gh, "branch_sha"):
            base_sha = gh.branch_sha(base)
    except (GHError, ValueError, TypeError, AttributeError, KeyError):
        required = set()
    checks = gh_module.failing_checks(view.get("statusCheckRollup"), required or None)
    led.set_kv(f"ci_failed:{project}#{n}", json.dumps({
        "pr": pr, "sha": view.get("headRefOid") or "", "base": base,
        "base_sha": base_sha if isinstance(base_sha, str) else None, "checks": checks,
        "changed_at": led.item(project, n)["state_changed_at"]}))


_PASSING = {"SUCCESS", "NEUTRAL", "SKIPPED"}


def requeue_ci_failed(ctx, project):
    """Re-queue an item parked with `ci_failed` once its failing checks pass on a
    newer base commit: the red was likely repo-wide (a dependency advisory, a
    broken base), and its dependents otherwise wait forever (mahler#1593).
    Fires at most once per failed PR head."""
    led = ctx.led
    if getattr(ctx, "dry_run", False):
        return 0
    seen, changed = {}, 0
    for item in led.items(project, ["failed"]):
        n = item["number"]
        try:
            rec = json.loads(led.get_kv(f"ci_failed:{project}#{n}") or "null")
        except ValueError:
            rec = None
        if not isinstance(rec, dict) or rec.get("changed_at") != item["state_changed_at"]:
            continue                        # failed for another reason since
        marker = f"ci_failed_auto_retried:{project}#{n}:{rec.get('sha') or ''}"
        if led.get_kv(marker):
            continue
        base = rec.get("base") or ctx.policy(project).get("base", "main")
        try:
            if base not in seen:
                gh = ctx.gh(project)
                seen[base] = (gh.branch_sha(base), gh.base_checks(base),
                              _ship()._required_checks(ctx, project, base))
            base_sha, rollup, required = seen[base]
        except (GHError, ValueError, TypeError, AttributeError, KeyError) as exc:
            ctx.say(f"{project}#{n}: base check lookup for ci_failed re-queue failed — {exc}")
            return changed
        if not isinstance(base_sha, str) or not base_sha or base_sha == rec.get("base_sha"):
            continue                        # no newer base evidence yet
        checks = rec.get("checks") or []
        if checks:
            states = {}
            for c in rollup or []:
                name = c.get("name") or c.get("context")
                states.setdefault(name, []).append(
                    (c.get("conclusion") or c.get("state") or c.get("status") or "").upper())
            green = all(states.get(name) and all(s in _PASSING for s in states[name])
                        for name in checks)
        else:
            green = checks_state(rollup, required=required or None) == "green"
        if not green:
            continue
        with led._tx():
            from .sync import resume_item       # sync imports ship
            led.set_kv(marker, iso(led.now()))
            led.set_kv(f"ci_failed:{project}#{n}", None)
            red = f"red:{project}#{n}:{rec.get('pr')}:{rec.get('sha') or ''}"
            for suffix in ("", ":before", ":charged"):   # count the head's next red afresh
                led.set_kv(f"{red}{suffix}", None)
            resume_item(led, project, n, why="CI check passed on base branch")
            led.event("ci_failed_requeued", project, n,
                      {"pr": rec.get("pr"), "sha": rec.get("sha"), "base_sha": base_sha})
        ctx.say(f"{project}#{n}: failing CI check now passes on {base} — re-queued once")
        changed += 1
    return changed


def hold_repo_wide(ctx, project, n, pr, key, reason):
    """Wait out repo-wide red CI with no charge: restore the item's attempt and
    escalation counters from the cycle's ``:before`` snapshot, and forget the cycle
    so it is re-evaluated (and charged only if still red) once the hold clears."""
    led = ctx.led
    before = _ship()._kv_json(led, f"{key}:before")
    if before:
        led.upsert_item(project, n, **{k: before[k] for k in ("attempts", "esc_tier", "esc_fails")
                                       if k in before})
    for suffix in ("", ":before", ":charged"):
        led.set_kv(f"{key}{suffix}", None)
    waits.hold(led, project, n, "ci_repo_wide", reason, resume="verifying", wake={"pr": pr})
    led.release(project, n, holder=CONDUCTOR)
    ctx.say(f"{project}#{n}: PR #{pr} — repo-wide red CI; waiting without charging an attempt")


def _record_fix_charge(led, project, n, cycle, before):
    """What launching this fix run charged, so a run that never got to work
    (a closed desktop gate, mahler#1172) can be refunded by finalize."""
    launched = led.last_run(project, n, roles=("fix",))
    if launched and before:
        led.set_kv(f"fix-charge:{launched['id']}", json.dumps({
            "cycle": cycle, "before": before,
            "after": {k: led.item(project, n)[k] for k in ("attempts", "esc_tier", "esc_fails")}}))


def _post_fix_push_comment(ctx, project, n, pr, repo_path, gh, run, old_head, new_head):
    """Post an explanation on the PR after pushing fix commits (DESIGN D18)."""
    led = ctx.led
    dedupe_key = f"fix-comment:{project}#{pr}:{old_head}:{new_head}"
    if led.get_kv(dedupe_key):
        return
    try:
        platform = row_get(run, "platform", "agent")
        run_id = row_get(run, "id")
        trigger = led.get_kv(f"fix-trigger:{run_id}")
        if not trigger:
            if led.get_kv(f"ci-fix:{run_id}"):
                trigger = "CI failure"
            elif led.get_kv(f"review:{project}#{n}"):
                trigger = "review findings"
            else:
                trigger = "CI or review failure"
        outcome = row_get(run, "outcome", "")
        if outcome.startswith("DONE "):
            summary = outcome[5:].strip()
        elif outcome == "DONE":
            summary = "completed fix"
        else:
            summary = outcome or "completed fix"

        files = []
        if hasattr(gh, "diff_files"):
            files = gh.diff_files(repo_path, old_head, new_head)
        if files:
            if len(files) <= 5:
                files_desc = ", ".join(f"`{f}`" for f in files)
            else:
                files_desc = f"{len(files)} files: {', '.join(f'`{f}`' for f in files[:5])}, ..."
        else:
            files_desc = "none"

        revert_cmd = f"git revert --no-edit {old_head}..{new_head}"
        body = (
            f"**Fix run** by **{platform}** (triggered by {trigger}):\n"
            f"- **Summary:** {summary}\n"
            f"- **Pushed commits:** `{old_head}..{new_head}` ({files_desc})\n"
            f"- **To undo:** `{revert_cmd}`\n"
            "- To stop further runs: comment `/mahler park` or `/mahler stop` on this PR."
        )
        body = redact.redact(body)
        gh.comment(pr, body)
        led.set_kv(dedupe_key, "1")
    except Exception as e:
        ctx.say(f"{project}#{n}: couldn't post fix-push comment on PR #{pr} — {e}")
