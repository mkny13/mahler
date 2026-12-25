"""CI-blocker detection (split out of ship.py, mahler#1905).

Spots a check that fails the same way on several PRs or on the base branch,
records it as a repo-wide blocker, and clears legacy rerun waits (unstick).
ship.py re-exports these names, so callers and tests keep using ship.*.
"""

import json
import re
from datetime import timedelta

from . import ci_blockers
from . import gh as gh_module
from .gh import GHError, checks_state
from .ledger import iso, parse


def _ship():
    """ship.py, looked up at call time: no import cycle, and patch.object(ship, ...)
    in tests still reaches the helpers this module borrows from it."""
    from . import ship
    return ship


_LEGACY_RERUN_WAIT = re.compile(
    r"^PR #\d+: waiting for failed-job rerun attempt after \d+ min$")


def unstick(ctx, project):
    """Re-evaluate recognized conductor waits, never arbitrary owner questions."""
    if ctx.dry_run:
        return 0
    led, changed = ctx.led, 0
    with led._tx():
        blocker = ci_blockers.active(led, project)
        for item in led.items(project, ["needs_you", "parked"]):
            n = item["number"]
            legacy = bool(item["pr"] and _LEGACY_RERUN_WAIT.fullmatch(item["question"] or ""))
            dependency = ci_blockers.recorded(led, project, n)
            if not legacy and not (dependency and item["state"] == "parked"
                    and not ci_blockers.pending(led, project, n)
                    and (not blocker or blocker.get("number") == n)):
                continue
            if legacy:
                prefix = f"ci-rerun:{project}#{n}:{item['pr']}:"
                for row in led.q("SELECT key, value FROM kv WHERE substr(key, 1, ?)=?",
                                 (len(prefix), prefix)):
                    record = json.loads(row["value"] or "{}")
                    record.update(done=True, unavailable=True)
                    led.set_kv(row["key"], json.dumps(record))
                led.set_kv(f"ci:{project}#{n}:{item['pr']}", None)
            led.set_state(project, n, "verifying" if item["pr"] else "ready",
                          "re-evaluating conductor wait", question=None, options="[]")
            changed += 1
    return changed


def _pr_fails_check(gh, pr, check, required=None):
    """True if PR `pr` is not open or its CI check rollup fails `check`."""
    if not pr:
        return False
    try:
        view = gh.pr_view(pr)
        if view.get("state") != "OPEN":
            return True
        return check in gh_module.failing_checks(view.get("statusCheckRollup"), required)
    except (GHError, ValueError):
        return True


def _bot_pr_relevant(check, pr, view):
    if not check:
        return False
    c = check.casefold()
    title = (pr.get("title") or "") or (view.get("title") or "")
    branch = (pr.get("headRefName") or "") or (view.get("headRefName") or "")
    body = view.get("body") or ""
    words = set(re.findall(r"[a-z0-9]+", f"{title} {branch} {body}".casefold()))
    return c in words


def _bot_pr(gh, led, project, check):
    """A relevant, open, untracked bot PR whose own CI doesn't fail `check`."""
    tracked = {i["pr"] for i in led.items(project) if i["pr"]}
    candidates = []
    for pr in sorted(gh.open_prs(), key=lambda p: p["number"]):
        login = ((pr.get("author") or {}).get("login") or "").lower()
        if pr["number"] in tracked or pr.get("isDraft") or not (
                "dependabot" in login or "renovate" in login):
            continue
        try:
            view = gh.pr_view(pr["number"])
        except (GHError, ValueError):
            continue
        if view.get("state") not in (None, "OPEN"):
            continue
        if check not in gh_module.failing_checks(view.get("statusCheckRollup")):
            candidates.append((pr, view))
    if not candidates:
        return None
    relevant = [pr for pr, view in candidates if _bot_pr_relevant(check, pr, view)]
    if relevant:
        return relevant[0]["number"]
    return None


def refresh_ci_blocker(ctx, project):
    """Clear a fact-based hold once its bot PR is gone or the base is green again."""
    led = ctx.led
    blocker = ci_blockers.active(led, project)
    if not blocker:
        return blocker
    gh = ctx.gh(project)
    try:
        if blocker.get("bot_pr") and gh.pr_view(blocker["bot_pr"])["state"] == "MERGED":
            ci_blockers.clear_hold(led, project, blocker)
            return None
        base = blocker.get("base") or ctx.policy(project).get("base", "main")
        rollup = gh.base_checks(base)
        required = _ship()._required_checks(ctx, project, base)
        if checks_state(rollup, required=required or None) in ("green", "none"):
            ci_blockers.clear_hold(led, project, blocker)
            return None
        if blocker.get("parked_number"):
            # Agent reports may have no structured check name. A path-named review
            # follow-up can identify the repair even when the blocker reason is generic.
            terms = set(gh_module.failing_checks(rollup, required))
            if blocker.get("check"):
                terms.add(blocker["check"])
            terms.update(re.findall(r"[\w.-]+(?:/[\w.-]+)+\.[\w]+", blocker.get("reason", "")))
            for item in led.items(project, ["ready"]):
                title = item["title"] or ""
                text = f"{title} {item['issue_body'] or ''}".casefold()
                matches_failure = any(
                    re.search(r"(?<!\w)" + re.escape(term.casefold()) + r"(?!\w)", text)
                    for term in terms)
                path_named_follow_up = (
                    re.search(r"\breview follow[- ]up\b", title, re.IGNORECASE)
                    and re.search(r"[\w.-]+(?:/[\w.-]+)+\.[\w]+", title))
                if ((matches_failure or path_named_follow_up)
                        and not any(_pr_fails_check(gh, item['pr'], check, required)
                                    for check in terms)):
                    blocker['number'] = item['number']
                    blocker.pop('parked_number', None)
                    led.set_kv(f"ci_blocker:{project}", json.dumps(blocker))
                    break
    except (GHError, ValueError, TypeError, AttributeError) as exc:
        ctx.say(f"{project}: CI blocker refresh failed — {exc}")
    return blocker


def _same_step_on_prs(gh, check, red_by_pr, rollups, required):
    """>=2 PRs fail `check` in the same step, or with a step that can't be read
    (mahler#1593): two PRs failing different steps of one job are their own failures."""
    steps = []
    for pr, names in red_by_pr.items():
        if check in names:
            url = gh_module.failing_check_urls(rollups.get(pr), required).get(check)
            steps.append(_ship()._failed_step(gh, url))
    if any(s is None for s in steps):
        return len(steps) >= 2
    counts = {}
    for s in steps:
        counts[s.casefold()] = counts.get(s.casefold(), 0) + 1
    return any(c >= 2 for c in counts.values())


def _base_step_shared(gh, check, base_url, red_by_pr, rollups, required):
    """A base-red `check` is a repo-wide blocker unless an open PR red on it fails
    a different, known step (mahler#1593): that PR's failure is its own, and a
    blocker would hold it instead of letting it enter the normal fix flow."""
    base_step = _ship()._failed_step(gh, base_url)
    if base_step is None:
        return True
    for pr, names in red_by_pr.items():
        if check in names:
            url = gh_module.failing_check_urls(rollups.get(pr), required).get(check)
            step = _ship()._failed_step(gh, url)
            if step is not None and step.casefold() != base_step.casefold():
                return False
    return True


def _drop_billing_stops(gh, red_by_pr, base_red, rollups, base_rollup, required):
    """Forget candidate reds GitHub never started for billing reasons: nothing in
    the repo can fix those, so they are not a repo-wide failure (mahler#2411).

    A PR or base that is red only because of billing goes as a whole. That takes jobs
    cancelled alongside the refused one with it, as `billing_stop` does when the PR
    is held (mahler#2442)."""
    candidates = set(ci_blockers.repo_wide_checks(red_by_pr, base_red))
    for pr, names in red_by_pr.items():
        if candidates & set(names) and _ship().billing_stop(gh, rollups.get(pr), required):
            names.clear()
    if base_red and _ship().billing_stop(gh, base_rollup, required):
        base_red.clear()
    base_urls = gh_module.failing_check_urls(base_rollup, required)
    for check in ci_blockers.repo_wide_checks(red_by_pr, base_red):
        for pr, names in red_by_pr.items():
            url = gh_module.failing_check_urls(rollups.get(pr), required).get(check)
            if check in names and _ship().is_billing_stop(gh, url):
                names.remove(check)
        if check in base_red and _ship().is_billing_stop(gh, base_urls.get(check)):
            base_red.remove(check)


# A green (or check-less) base commit, once it has had time to register its
# checks, is re-read at most this often: a rerun or scheduled check can still turn it red.
BASE_SETTLE = timedelta(minutes=10)
BASE_RECHECK = timedelta(minutes=30)


def _base_checks_if_due(ctx, project, gh, base, verifying):
    """gh.base_checks(base), or None when the base is unchanged and known green."""
    led = ctx.led
    sha = gh.branch_sha(base) if hasattr(gh, "branch_sha") else None
    if not isinstance(sha, str):
        return gh.base_checks(base)
    key = f"base_checks:{project}"
    rec = json.loads(led.get_kv(key) or "{}")
    if rec.get("sha") != sha:
        rec = {"sha": sha, "seen": iso(led.now())}
    elif (verifying < 2 and rec.get("checked")
            and led.now() - parse(rec["checked"]) < BASE_RECHECK):
        return None
    rollup = gh.base_checks(base)
    rec.pop("checked", None)
    if (checks_state(rollup) in ("green", "none")
            and led.now() - parse(rec["seen"]) >= BASE_SETTLE):
        rec["checked"] = iso(led.now())
    led.set_kv(key, json.dumps(rec))
    return rollup


def detect_ci_blocker(ctx, project):
    """Record a project CI hold from observable failures: one required check red
    on >=2 open PRs, or red on the base branch (mahler#1240)."""
    led = ctx.led
    if ci_blockers.active(led, project):
        return
    gh = ctx.gh(project)
    base = ctx.policy(project).get("base", "main")
    try:
        prs = [i["pr"] for i in led.items(project, ["verifying"]) if i["pr"]]
        base_rollup = (_base_checks_if_due(ctx, project, gh, base, len(prs))
                       if hasattr(gh, "base_checks") else [])
        if base_rollup is None:
            return
        if len(prs) < 2 and not gh_module.failing_checks(base_rollup):
            return
        required = _ship()._required_checks(ctx, project, base)
        base_red = gh_module.failing_checks(base_rollup, required)
        stale = json.loads(led.get_kv(f"ci_blocker_stale:{project}") or "{}")
        red_by_pr, heads, rollups = {}, {}, {}
        for pr in prs:
            view = gh.pr_view(pr)
            if view.get("state") == "OPEN":
                sha = view.get("headRefOid") or ""
                # a PR head already seen red when a base-sourced hold cleared is stale
                red_by_pr[pr] = ([] if sha and stale.get(str(pr)) == sha else
                                 gh_module.failing_checks(view.get("statusCheckRollup"), required))
                heads[str(pr)] = sha
                rollups[pr] = view.get("statusCheckRollup")
        base_urls = gh_module.failing_check_urls(base_rollup, required)
        _drop_billing_stops(gh, red_by_pr, base_red, rollups, base_rollup, required)
        found = [c for c in ci_blockers.repo_wide_checks(red_by_pr, base_red)
                 if _same_step_on_prs(gh, c, red_by_pr, rollups, required)
                 or (c in base_red
                     and _base_step_shared(gh, c, base_urls.get(c), red_by_pr, rollups,
                                           required))]
        if not found:
            return
        check = found[0]
        number = None
        bot_pr = None
        for it in led.items(project):
            if (it["state"] in ("inbox", "ready", "working", "verifying")
                    and check.casefold() in (it["title"] or "").casefold()
                    and it["pr"] not in red_by_pr
                    and not _pr_fails_check(gh, it["pr"], check, required)):
                number = it["number"]
                break
        if number is None:
            bot_pr = _bot_pr(gh, led, project, check)
        if number is None and not bot_pr:
            for it in led.items(project):
                if (it["state"] in ("inbox", "ready", "working", "verifying")
                        and it["pr"] not in red_by_pr
                        and not _pr_fails_check(gh, it["pr"], check, required)):
                    number = it["number"]
                    break
        if number is None and not bot_pr:
            prs = ", ".join(f"#{p}" for p, names in red_by_pr.items() if check in names)
            title = f"Repo-wide CI failure: {check} is red"
            body = (f"The required check `{check}` fails repo-wide "
                    f"(open PRs: {prs or 'none'}; `{base}` red: {check in base_red}), "
                    "so every PR is red for the same reason. Mahler holds new builds and "
                    "fix runs in this project until it is fixed.\n\n"
                    f"Done when `{check}` passes on `{base}`.")
            pol = ctx.policy(project)
            scope = (pol["scope_label"],) if pol.get("scope") == "label" else ()
            try:
                url = gh.create_issue(title, body,
                                      labels=("type:chore", "size:m", "p2") + scope)
            except GHError:
                url = gh.create_issue(title, body, labels=scope) if scope else \
                    gh.create_issue(title, body)
            m = re.search(r"/(\d+)\s*$", url or "")
            number = int(m.group(1)) if m else None
    except (GHError, ValueError, TypeError) as exc:
        ctx.say(f"{project}: CI blocker detection failed — {exc}")
        return
    led.set_kv(f"ci_blocker:{project}", json.dumps({
        "number": number, "bot_pr": bot_pr, "check": check, "base": base,
        "source": "base" if check in base_red else "prs", "heads": heads,
        "reason": f"required check {check} fails repo-wide", "since": iso(led.now())}))
    ctx.say(f"{project}: repo-wide CI failure ({check}) — holding builds and fix runs")
