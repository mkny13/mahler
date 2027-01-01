"""The conductor ships (DESIGN D18).

The mechanical tail of a build run, in code: push the branch, open the PR,
watch CI across ticks, start a fix run when CI goes red, and squash-merge on
green. Only executing runs take capacity; conductor watch leases do not.
Never merge once the item's lease has gone to a session (D6).
"""

import hashlib
import json
import re
import subprocess
from datetime import timedelta

from . import redact, waits, dependency_vetting, capacity, ci_blockers, config, failures, no_change, platforms, review, review_stall, router, runner, screenshot_delivery, screenshots
from .finalize import CAPACITY_STOPS, retry_or_fail
from . import gh as gh_module
from .gh import GHError, checks_state, failing_checks, needs_human_of, non_required_failures, pr_body, pr_summary_of
from .ledger import CONDUCTOR, iso, parse, row_get
from .tick import busy_platforms, start
from .ci_blocker_detect import (  # noqa: F401 — re-exported (mahler#1905)
    _LEGACY_RERUN_WAIT,
    unstick,
    _pr_fails_check,
    _bot_pr_relevant,
    _bot_pr,
    refresh_ci_blocker,
    _same_step_on_prs,
    _base_step_shared,
    detect_ci_blocker,
)
from .vet_gate import (  # noqa: F401 — re-exported (mahler#1911)
    _unpack_vet_gate,
    is_fixable_block,
    _vet_pr_dependencies,
    _vet_gate,
    _UNSUPPORTED_LOCKFILE,
    vetting_reason,
    _hold_dependency_vetting,
)
from .ci_failures import (  # noqa: F401 — re-exported (mahler#1924)
    RERUN_ATTEMPT_GRACE_MINUTES,
    CANCELLED_RERUN_LIMIT,
    _PERMANENT_RERUN_ERRORS,
    _notify_rerun_403,
    _apply_run_pr_body,
    _pr_body_failure_runs,
    _refund_body_only_ci_attempt,
    _body_rerun_key,
    _body_rerun_pending,
    _push_empty_commit_for_rerun,
    _rerun_pr_body_failure,
    _stale_red_behind_base,
    _ci_rerun,
    _ci_infra_rerun,
    _ci_cancelled,
    _ci_billing,
    billing_stop,
    end_billing_spell,
    is_billing_stop,
    _red_ci,
    repo_wide_red,
    _failed_step,
    shared_failures,
    _record_ci_failed,
    _PASSING,
    requeue_ci_failed,
    hold_repo_wide,
    _record_fix_charge,
    _post_fix_push_comment,
)
from .review_gate import (  # noqa: F401 — re-exported (mahler#1936)
    _kv_json_list,
    _review_required,
    _format_design_plan,
    _PROTECTED_CATEGORIES,
    _PROTECTED_PROSE,
    _is_protected_blocker,
    _handle_design_followups,
    _maybe_start_design,
    reset_review_cycle,
    _review_in_cycle,
    _review_gate,
    _kv_json,
    _unchanged_done_review,
    _clear_charged_if_fix_completed,
    _mark_capacity_wait,
    migrate_capacity_waits,
    recover_capacity_waits,
    _pr_authors,
    _review_route,
    REVIEW_PIN_WAIT,
    REVIEW_STALL_PING,
    _review_preference,
    _start_review_run,
    _review_wait_followup,
    _capacity_wait,
    _stall_due,
    _stall_soft_candidate,
    _stall_escalation_event,
    _stall_unblock,
    _stall_ping,
    _observe_wait,
    _fix_wait,
)
from .review_fix import (  # noqa: F401 — re-exported (mahler#1939)
    _finding_files,
    _finding_locations,
    _repeat_finding,
    _review_not_converging,
    _explored_head,
    _code_source,
    _resume_source,
    _accumulated_findings,
    _finish_fresh_rebuild,
    _review_exhausted,
    _is_missing_gate_evidence_finding,
    _all_missing_gate_evidence,
    _review_triggered_fix,
)
from .dependency_prs import (  # noqa: F401 — re-exported (mahler#1902)
    _VERSION,
    _version_pair,
    _grouped_dependabot_updates,
    _with,
    _dependency_update,
    _dependency_identity,
    _dependency_update_full,
    _dependency_ready,
    DEPENDENCY_REBASE_TIMEOUT_MINUTES,
    _dependency_rebase_waits,
    _request_dependency_rebase,
    _is_bot_pr,
    _adopt_ambiguous_dependency,
    _note_ambiguous_dependency,
    _dependency_prs,
    _close_superseded_dependency_groups,
    _close_superseded_bot_prs,
    _list_open_prs,
    _BOT_BRANCHES,
)


def _required_checks(ctx, project, base_branch):
    """Retrieve and cache required status checks for a project's base branch."""
    if not base_branch:
        return set()
    cache = getattr(ctx, "_required_checks_cache", None)
    if cache is None:
        cache = {}
        ctx._required_checks_cache = cache
    key = (project, base_branch)
    if key in cache:
        return set(cache[key])
    gh = ctx.gh(project)
    if not hasattr(gh, "required_status_checks"):
        return set()
    checks = set(gh.required_status_checks(base_branch) or ())
    cache[key] = checks
    return set(checks)


def _required_checks_or_defer(ctx, project, item, pr, view):
    """Return authoritative requirements, or record an API uncertainty wait."""
    base = view.get("baseRefName") or ctx.policy(project).get("base", "main")
    try:
        return _required_checks(ctx, project, base)
    except (GHError, ValueError, TypeError) as exc:
        _ci_pending(ctx, project, item, pr, view,
                    reason=f"required check discovery failed: {exc}", lookup=True)
        return None


def ship(ctx, projects):
    """One pass over every project's finished-but-unmerged changes."""
    ctx._open_prs_cache = {}
    prepared = []
    for p in projects:
        try:
            _prepare_ship_project(ctx, p["name"])
            prepared.append(p)
        except Exception as e:                  # noqa: BLE001 — a tick must not break
            ctx.say(f"{p['name']}: ship preparation failed — {e}")

    from . import ship_reserve
    merged = set()
    for project, item, _role in ship_reserve.attempt_candidates(ctx, prepared):
        name = project["name"]
        if name in merged or item["state"] != "verifying":
            continue
        ctx.merge_requested = False
        try:
            _ship_item(ctx, name, item)
        except Exception as e:                  # noqa: BLE001 — one item can't stop the rest
            ctx.say(f"{name}#{item['number']}: shipping failed — {e}")
        if ctx.merge_requested:
            merged.add(name)

    for p in projects:
        try:
            review_stall.refresh(ctx, p["name"])
        except Exception as e:                  # noqa: BLE001 — diagnostics never stop shipping
            ctx.say(f"{p['name']}: review-stall tracking failed — {e}")

    for p in projects:
        name = p["name"]
        # One merge request per project per tick; never another project's (mahler#2587).
        ctx.merge_requested = name in merged
        _run_project_pass(ctx, name, "dependency-PR pass", _dependency_prs)
        _run_project_pass(ctx, name, "superseded bot-PR closure", _close_superseded_bot_prs)
        _run_project_pass(ctx, name, "unowned-PR check", _unowned_prs)
    ctx._open_prs_cache = None


PASS_FAILED_STREAK = 3
PASS_FAILED_REPEAT_HOURS = 6


def _run_project_pass(ctx, project, name, run):
    """Run one trailing pass in isolation and track consecutive failed attempts.
    `run` returns False when it skipped (no attempt, so no evidence either way)."""
    error = None
    try:
        if run(ctx, project) is False:
            return
    except gh_module.GHRateLimit as e:          # backoff is not an attempt
        ctx.say(f"{project}: {name} failed — {e}")
        return
    except Exception as e:                      # noqa: BLE001 — a tick must not break
        ctx.say(f"{project}: {name} failed — {e}")
        error = e
    if ctx.dry_run:
        return
    try:
        _track_pass(ctx.led, project, name, error)
    except Exception as e:                      # noqa: BLE001 — bookkeeping never stops a pass
        ctx.say(f"{project}: {name} failure tracking failed — {e}")


def _track_pass(led, project, name, error):
    """A success ends the streak. From the third failure in a row, record a
    `pass_failed` event (shown by `status --summary`) at most every 6 hours."""
    key = f"pass-streak:{project}:{name}"
    state = _kv_json(led, key)
    if error is None:
        if state:
            led.set_kv(key, None)
        return
    streak = state.get("streak", 0) + 1
    reported = state.get("reported")
    with led._tx():
        if streak >= PASS_FAILED_STREAK and (
                not reported
                or led.now() - parse(reported) >= timedelta(hours=PASS_FAILED_REPEAT_HOURS)):
            reported = iso(led.now())
            led.event("pass_failed", project, None,
                      {"pass": name, "streak": streak, "error": redact.redact(str(error))[:500]})
        led.set_kv(key, json.dumps({"streak": streak, "reported": reported}))


UNOWNED_SCAN_MINUTES = 15


def _fixes_matches(body):
    body = re.sub(r"<!--.*?-->", lambda m: re.sub(r"[^\n]", " ", m.group()),
                  body, flags=re.DOTALL)
    fenced = None
    offset = 0
    for line in body.splitlines(keepends=True):
        fence = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            token = fence.group(1)
            if fenced is None:
                fenced = token
            elif token[0] == fenced[0] and len(token) >= len(fenced):
                fenced = None
        elif not fenced and not line.lstrip().startswith(">") and not line.startswith(("    ", "\t")):
            masked = re.sub(r"(`+).*?\1", lambda m: " " * len(m.group()), line)
            for match in re.finditer(r"(?i)\bfixes[ \t]+#([1-9]\d*)\b", masked):
                yield offset + match.start(), offset + match.end(), int(match.group(1))
        offset += len(line)


def _fixes_issue(body):
    return next((number for _, _, number in _fixes_matches(body)), None)


def _protect_parent_targets(ctx, project, item, pr, gh, view):
    """Keep a goal with open children from being closed by this shipment."""
    from .sync import _parent_children

    body = view.get("body") or ""
    matches = list(_fixes_matches(body))
    protected = set()
    try:
        for number in {number for _, _, number in matches}:
            target = ctx.led.item(project, number)
            if not target or not (target["state"] == "parent" or
                                  set(json.loads(target["labels"] or "[]")) &
                                  {"type:goal", "mahler:parent"}):
                continue
            children = _parent_children(gh.issue_body(number), ctx.policy(project)["repo"])
            children.update(gh.sub_issues(number))
            children.update(it["number"] for it in ctx.led.items(project) if it["parent"] == number)
            children.discard(number)
            for child in sorted(children):
                state = gh.issue_state(child)
                if state not in {"OPEN", "CLOSED"}:
                    raise GHError(f"unknown state for child #{child}")
                if state == "OPEN":
                    protected.add(number)
                    break
        if not protected:
            return True
        if item["number"] in protected:
            ctx.led.set_kv(f"parent-ship:{project}#{item['number']}", str(pr))
        updated = body
        for start, end, number in reversed(matches):
            if number in protected:
                updated = updated[:start] + "Refs" + updated[start + 5:end] + updated[end:]
        gh.pr_edit_body(pr, updated)
        if (gh.pr_view(pr).get("body") or "") != updated:
            raise GHError("PR body edit could not be confirmed")
        ctx.say(f"{project}#{item['number']}: PR #{pr} — preserved parent issue "
                + ", ".join(f"#{number}" for number in sorted(protected)))
        return True
    except (GHError, ValueError, TypeError, KeyError) as exc:
        ctx.say(f"{project}#{item['number']}: PR #{pr} — parent protection failed; "
                f"merge held: {exc}")
        return False


def _adopt_labelled_pr(ctx, project, gh, pr):
    """Adopt a labelled chat PR, retrying GitHub operations after interruptions."""
    from .cli import _record_ship_handoff

    led = ctx.led
    number = pr["number"]
    adopted_key = f"ship-label-adopted:{project}#{number}"
    if not led.get_kv(adopted_key):
        body = pr.get("body") or ""
        linked_issue = _fixes_issue(body)
        issue_key = f"ship-label-issue:{project}#{number}"
        issue = led.get_kv(issue_key)
        if not issue and linked_issue:
            issue = linked_issue
        if not issue:
            marker = f"<!-- mahler:ship-pr:{number} -->"
            url = gh.issue_by_marker(marker)
            if not url:
                pol = ctx.policy(project)
                labels = ["type:chore", "size:m", "p2"]
                if pol.get("scope") == "label":
                    labels.append(pol["scope_label"])
                pr_url = pr.get("url") or f"https://github.com/{pol['repo']}/pull/{number}"
                url = gh.create_issue(f"Ship PR #{number}: {pr.get('title', '')}"[:240],
                                      f"{marker}\n\nTrack and ship {pr_url}.\n", labels)
            issue = str(int(url.rstrip("/").rsplit("/", 1)[-1]))
        issue = int(issue)
        led.set_kv(issue_key, str(issue))
        if linked_issue != issue:
            gh.pr_edit_body(number, f"Fixes #{issue}\n\n{body}")
        branch = pr.get("headRefName")
        if not branch:
            raise ValueError(f"PR #{number} has no head branch")
        try:
            worktree = runner.find_worktree_for_branch(ctx.policy(project)["path"], branch)
        except (runner.GitError, OSError, subprocess.SubprocessError) as exc:
            ctx.say(f"{project}: couldn't record worktree for cleanup — {exc}")
            worktree = None
        with led._tx():
            item = led.item(project, issue)
            lease = led.lease(project, issue)
            if item and item["state"] == "done":
                raise ValueError(f"{project}#{issue} is already done")
            if lease and lease["kind"] != "interactive":
                raise ValueError(f"{project}#{issue} is held by {lease['holder']}")
            _record_ship_handoff(led, project, issue, number, branch,
                                 (item["title"] if item else None) or pr.get("title"),
                                 "labelled PR", worktree=worktree, lease=lease)
            led.set_kv(adopted_key, str(issue))
            led.event("ship_label_adopted", project, issue, {"pr": number})
        ctx.say(f"{project}: adopted labelled PR #{number} for issue #{issue}")
    gh.remove_label(number, "mahler:ship")


def _unowned_prs(ctx, project):
    """Ping once for each open PR no live item tracks (mahler#407).
    On a later scan, close orphans tracked by done/shipped items (mahler#1516).
    Sessions that
    open a PR and neither merge it nor `mahler ship` it leave it open, and
    nothing here would otherwise notice: the ship pass only watches items a
    build (or `mahler ship`) put in `verifying`. Checked every 15 min, and
    only for PRs older than `unowned_pr_hours` (default 2).
    Returns False when it skipped the scan."""
    if ctx.dry_run:
        return False
    led = ctx.led
    key = f"unowned-scan:{project}"
    last = led.get_kv(key)
    if last and led.now() - parse(last) < timedelta(minutes=UNOWNED_SCAN_MINUTES):
        return False
    led.set_kv(key, iso(led.now()))
    hours = ctx.policy(project).get("unowned_pr_hours", 2)
    items = led.items(project)
    tracked = {it["pr"] for it in items
               if it["pr"] and it["state"] not in ("done", "shipped")}
    done = {it["pr"]: it for it in items
            if it["pr"] and it["state"] in ("done", "shipped")}
    # A replaced PR whose close failed at shipping time. Its rebuild marker hides
    # it from the scan below, so nothing else would close it (mahler#2437).
    for it in items:
        rec = _kv_json(led, f"replaced-prs:{project}#{it['number']}")
        shipped_pr = rec.get("shipped") or (it["pr"] if it["state"] == "shipped" else None)
        if rec.get("prs") and shipped_pr:
            _close_replaced_prs(ctx, project, it["number"], shipped_pr)
    gh = ctx.gh(project)
    # A rebuild marker lingers once the rebuild re-adopts its PR; a done item
    # still recording the PR is no rebuild window, so the marker doesn't shield it.
    for pr in _list_open_prs(ctx, project, gh):
        n = pr["number"]
        if (pr.get("isDraft")
                or (pr.get("headRefName") or "").startswith(_BOT_BRANCHES)
                or led.get_kv(f"unowned-closed:{project}#{n}")):
            continue
        if "mahler:ship" in gh_module.label_names(pr):
            if n not in tracked or led.get_kv(f"ship-label-adopted:{project}#{n}"):
                try:
                    _adopt_labelled_pr(ctx, project, gh, pr)
                except gh_module.GHRateLimit:
                    raise
                except Exception as exc:  # isolate each PR and retry on the next scan
                    ctx.say(f"{project}: adopting labelled PR #{n} failed — {exc}")
            continue
        if (n in tracked
                or led.now() - parse(pr["createdAt"]) < timedelta(hours=hours)
                or (n not in done and led.get_kv(f"unowned-rebuild:{project}#{n}"))):
            continue
        if led.get_kv(f"unowned:{project}#{n}"):
            item = done.get(n)
            if item:
                issue = item["number"]
                try:
                    gh.pr_close(n, f"Closing this orphan PR because {project}#{issue} is "
                                f"{item['state']} and no live item is shipping it. "
                                "The conductor previously reported it as unowned.")
                    with led._tx():
                        led.set_kv(f"unowned-closed:{project}#{n}", iso(led.now()))
                        led.event("unowned_pr_closed", project, issue, {"pr": n})
                    ctx.say(f"{project}: closed orphan PR #{n} ({project}#{issue} is {item['state']})")
                except gh_module.GHRateLimit:
                    raise
                except Exception as exc:  # retry API failures on the next scan
                    ctx.say(f"{project}: closing orphan PR #{n} failed — {exc}")
            continue
        led.set_kv(f"unowned:{project}#{n}", iso(led.now()))
        led.event("unowned_pr", project, None, {"pr": n, "branch": pr.get("headRefName")})
        ctx.ping(f"PR nobody is shipping — {project} PR #{n}",
                 f"“{pr.get('title', '')}” has been open {hours}h+ and no item tracks it. "
                 f"Merge it, close it, or `mahler ship {project}#<issue> --pr {n}`.",
                 tags="hourglass")
        ctx.say(f"{project}: PR #{n} is open with no item tracking it — pinged")


def _prepare_ship_project(ctx, project):
    if not ctx.dry_run:
        refresh_ci_blocker(ctx, project)
        detect_ci_blocker(ctx, project)
        try:
            requeue_ci_failed(ctx, project)
        except Exception as e:                  # noqa: BLE001 — never break the pass
            ctx.say(f"{project}: ci_failed re-queue failed — {e}")
    unstick(ctx, project)
    no_change.recover_legacy(ctx, project)
    try:
        waits.migrate_legacy(ctx, project)
    except Exception as e:                      # noqa: BLE001 — never break the pass
        ctx.say(f"{project}: wait migration failed — {e}")
    try:
        waits.migrate_vetting_parks(ctx, project)
    except Exception as e:                      # noqa: BLE001 — never break the pass
        ctx.say(f"{project}: vetting-park migration failed — {e}")
    migrate_capacity_waits(ctx, project)
    recover_capacity_waits(ctx, project)
    try:
        waits.recheck(ctx, project)
    except Exception as e:                      # noqa: BLE001 — never break the pass
        ctx.say(f"{project}: wait recheck failed — {e}")


def _ship_project(ctx, project):
    _prepare_ship_project(ctx, project)
    ctx.merge_requested = False
    for item in ctx.led.items(project, ["verifying"]):
        try:
            _ship_item(ctx, project, item)
        except Exception as e:                  # noqa: BLE001 — one item can't stop the rest
            ctx.say(f"{project}#{item['number']}: shipping failed — {e}")
        # One conductor serializes merge requests; next tick rechecks base freshness.
        if ctx.merge_requested:
            break
    try:
        review_stall.refresh(ctx, project)
    except Exception as e:                      # noqa: BLE001 — diagnostics never stop shipping
        ctx.say(f"{project}: review-stall tracking failed — {e}")


def _ship_lease(ctx, project, item):
    """Take the conductor's lease on an item that is ready to ship.
    -> True when we hold it; each refusal says why and leaves the PR alone."""
    led, n = ctx.led, item["number"]
    lease, info = led.claim(project, n, CONDUCTOR, "auto",
                            ctx.policy(project)["auto_lease_minutes"], capacity=False)
    if lease is not None:
        return True
    if "unavailable" in info:
        ctx.say(f"{project}#{n}: canonical lease host unavailable — shipping skipped")
    else:                                       # a session pre-empted the item (D6)
        pr = f"PR #{item['pr']}" if item["pr"] else "its PR (not yet open)"
        led.set_state(project, n, "working",
                      f"handed to {info['held_by']['holder']} — {pr} stays open, unmerged")
        ctx.ping(f"Handoff to you — {project} #{n}",
                 "you hold this item now; the conductor won't merge " + pr,
                 project, n, priority="low", card=True)
    return False


def _rebuild_on_base(ctx, project, item, pr, base):
    """The base moved into conflict with the PR: drop it and build again on
    current base (D19). No attempt is counted — the work was fine, the ground
    moved. A PR that is only behind is updated in place instead."""
    led, n = ctx.led, item["number"]
    reason = f"conflicts with {base}"
    # The PR stays open while the item briefly has no PR link.  Remember that
    # this is a conductor-owned transition so the unowned-PR backstop does not
    # mistake the rebuild window for an abandoned interactive session.
    led.set_kv(f"unowned-rebuild:{project}#{pr}", iso(led.now()))
    key = f"replaced-prs:{project}#{n}"
    led.set_kv(key, json.dumps(
        {"prs": sorted({*_kv_json(led, key).get("prs", []), pr})}))
    led.upsert_item(project, n, pr=None)
    led.set_state(project, n, "ready", f"PR #{pr} {reason} — rebuilding on it")
    led.release(project, n, holder=CONDUCTOR)
    ctx.ping(f"Rebuilding — {project} #{n}",
             f"PR #{pr} {reason}; the next build starts on current {base}",
             project, n, priority="low", card=True)


def _close_replaced_prs(ctx, project, n, shipped_pr):
    """Close the PRs a rebuild of this item left open, now that another PR has
    shipped it (mahler#2437). Best effort: the shipment is already recorded, so
    nothing here may raise. A failed close keeps its record, and `_unowned_prs`
    retries it."""
    led, key = ctx.led, f"replaced-prs:{project}#{n}"
    try:
        prs = _kv_json(led, key).get("prs", [])
        if not prs:
            return
        others = {it["pr"] for it in led.items(project)
                  if it["number"] != n and it["pr"]}
        current = led.item(project, n)
        current_pr = current["pr"] if current else None
        gh, left = ctx.gh(project), []
        for old in prs:
            if old == shipped_pr or old == current_pr or old in others:
                continue                 # shipped or currently tracked by an item
            try:
                if gh.pr_view(old)["state"] == "OPEN":
                    gh.pr_close(old, f"Superseded by #{shipped_pr}, which shipped "
                                     f"{project}#{n}.")
                    ctx.say(f"{project}#{n}: closed replaced PR #{old}")
            except Exception as exc:     # noqa: BLE001 — never fail the shipment
                left.append(old)
                ctx.say(f"{project}#{n}: couldn't close replaced PR #{old} — {exc}")
        led.set_kv(key, json.dumps({"prs": left, "shipped": shipped_pr}) if left else "")
    except Exception as exc:             # noqa: BLE001 — never fail the shipment
        ctx.say(f"{project}#{n}: replaced PR clean-up failed — {exc}")


def _branch_update_guard(ctx, project, item, pr, view):
    """authorize() for a branch update: the PR is still open on the inspected
    head and target, and the conductor still holds the item."""
    def authorize():
        fresh = ctx.gh(project).pr_view(pr)
        return (fresh.get("state") == "OPEN"
                and all(fresh.get(k) == view.get(k) for k in
                        ("headRefOid", "headRefName", "baseRefName"))
                and _ship_lease(ctx, project, item))
    return authorize


def _record_awaiting_ci(led, project, n, pr, sha):
    key = f"awaiting-ci:{project}#{n}:{pr}"
    shas = (led.get_kv(key) or "").split()
    if sha not in shas:
        led.set_kv(key, " ".join([*shas, sha]))


def _expect_ci(ctx, project, item, pr, view):
    """before_push() for a branch update: when the old head had checks, remember
    that the new one must report some too. GitHub lists none until CI registers,
    which looks the same as a repo without CI. Saved before the push, so a push
    whose answer is lost is covered as well."""
    def before_push(sha, _unchanged=None):
        led, n = ctx.led, item["number"]
        if view.get("statusCheckRollup") or led.get_kv(f"awaiting-ci:{project}#{n}:{pr}"):
            _record_awaiting_ci(led, project, n, pr, sha)
    return before_push


def _awaiting_ci(led, project, n, pr, view):
    """True while an updated head that must report checks still lists none."""
    sha = view.get("headRefOid")
    return bool(sha and not view.get("statusCheckRollup")
                and sha in (led.get_kv(f"awaiting-ci:{project}#{n}:{pr}") or "").split())


def _update_unreviewed_pr(ctx, project, item, pr, view):
    """A PR the review gate let through without a pass is only behind its base:
    merge the base in and wait for fresh CI (mahler#2437). Touches no review
    record, so it neither grants a review nor starts requiring one. Each update
    needs a new green head first, so a moving base can't repeat it every tick."""
    authorize = _branch_update_guard(ctx, project, item, pr, view)
    try:
        result = ctx.gh(project).update_reviewed_branch(
            ctx.policy(project)["path"], view.get("headRefName"),
            view.get("baseRefName"), view["headRefOid"], authorize,
            before_push=_expect_ci(ctx, project, item, pr, view))
        if not _ship_lease(ctx, project, item):
            return
        if result is None:
            if not authorize():
                raise GHError("update: PR or lease changed before the rebuild")
            _rebuild_on_base(ctx, project, item, pr, view["baseRefName"])
            return
        _ci_pending(ctx, project, item, pr, {**view, "headRefOid": result[0]},
                    reason="PR branch updated; waiting for fresh CI and base verification")
    except (GHError, ValueError) as exc:
        _ci_pending(ctx, project, item, pr, view, reason=f"PR update failed: {exc}")


def _update_reviewed_pr(ctx, project, item, pr, view):
    """Keep reviewed work on its PR; never turn update uncertainty into a build."""
    led, n = ctx.led, item["number"]
    key = f"review:{project}#{n}"
    info = _kv_json(led, key)
    passed = (review.effective(info, pr=pr, sha=view.get("headRefOid")) == "pass")
    retained_key = f"reviewed-pr:{project}#{n}"
    if not passed and led.get_kv(retained_key) != str(pr):
        return False
    led.set_kv(retained_key, str(pr))
    gh = ctx.gh(project)
    authorize = _branch_update_guard(ctx, project, item, pr, view)
    try:
        result = gh.update_reviewed_branch(
            ctx.policy(project)["path"], view.get("headRefName"),
            view.get("baseRefName"), view["headRefOid"], authorize,
            before_push=_expect_ci(ctx, project, item, pr, view))
        if not _ship_lease(ctx, project, item):
            return True
        if result is None:
            if not authorize():
                raise GHError("update: PR or lease changed before conflict fix")
            _review_triggered_fix(ctx, project, item, pr, view,
                f"Merge origin/{view['baseRefName']} into this PR's existing branch, "
                "resolve conflicts while preserving the reviewed work, verify and push "
                "to the same PR. Do not reset to base or open a replacement PR.",
                base_conflict=True)
            return True
        sha, unchanged = result
        if unchanged and passed:
            led.set_kv(key, json.dumps({**info, "sha": sha, "updated_from": info["sha"]}))
        else:
            led.set_kv(key, json.dumps({"sha": sha, "verdict": "required"}))
        _ci_pending(ctx, project, item, pr, {**view, "headRefOid": sha},
                    reason="PR branch updated; waiting for fresh CI and base verification")
    except (GHError, ValueError) as exc:
        _ci_pending(ctx, project, item, pr, view, reason=f"PR update failed: {exc}")
    return True


def _closed_pr(ctx, project, item, pr, view):
    """Recover an unmerged closure without recording any shipped evidence."""
    led, n = ctx.led, item["number"]
    pending = _kv_json(led, f"fresh-rebuild-closing:{project}#{n}")
    if pending.get("pr") == pr and not ctx.dry_run:
        if _ship_lease(ctx, project, item):
            _finish_fresh_rebuild(ctx, project, item, pending)
        return
    head = view.get("headRefName") or item["branch"]
    replacement = None
    if head:
        try:
            replacement = ctx.gh(project).pr_for_head(head)
        except (GHError, ValueError) as e:
            ctx.say(f"{project}#{n}: PR #{pr} closed, but replacement lookup failed — {e}")
            if not ctx.dry_run:
                led.release(project, n, holder=CONDUCTOR)
            return
    reason = f"PR #{pr} was closed without merging"
    if replacement and replacement != pr:
        if not ctx.dry_run:
            if not _ship_lease(ctx, project, item):
                return
            led.upsert_item(project, n, pr=replacement, branch=head)
        action = f"verifying replacement PR #{replacement}"
    else:
        action = "failed" if item["attempts"] + 1 >= ctx.policy(project)["max_attempts"] else "ready"
        if not ctx.dry_run:
            if not _ship_lease(ctx, project, item):
                return
            snapshot = led.get_kv(f"ship_snapshot:{project}#{n}")
            led.upsert_item(project, n, pr=None, branch=snapshot or item["branch"])
            retry_or_fail(ctx, project, n, led.item(project, n), None, reason)
    ctx.say(f"{project}#{n}: {reason} — {'would go to ' if ctx.dry_run else ''}{action}")
    if not ctx.dry_run:
        led.release(project, n, holder=CONDUCTOR)


def _missing_remote_ref(error, ref):
    message = str(error).lower()
    return (bool(ref) and f"refs/heads/{ref}".lower() in message
            and ("couldn't find remote ref" in message or
                 "could not find remote ref" in message))


def _mergeability_observation(ctx, project, item, pr, view):
    """Nudge GitHub across ticks; REST is only a trigger, never merge evidence."""
    led = ctx.led
    key = f"mergeability:{project}#{item['number']}:{pr}"
    info = _kv_json(led, key)
    identity = {"sha": view.get("headRefOid"), "base": view.get("baseRefName")}
    if view.get("state") != "OPEN" or view.get("mergeable") != "UNKNOWN":
        led.set_kv(key, "")
        return view
    if any(info.get(k) != v for k, v in identity.items()) or not info:
        info = dict(identity, observations=0, refreshes=0, since=iso(led.now()))
    info["observations"] += 1
    due = (info["observations"] > 2 and
           (not info.get("last_refresh") or
            (info["refreshes"] < 3 and not info.get("error")) or
            led.now() - parse(info["last_refresh"]) >= timedelta(minutes=5)))
    if due:
        info["refreshes"] += 1
        info["last_refresh"] = iso(led.now())
        # Persist before network work, including failed requests, for restart safety.
        led.set_kv(key, json.dumps(info))
        try:
            ctx.gh(project).pr_refresh_mergeability(pr)
            fresh = ctx.gh(project).pr_view(pr)
        except (GHError, ValueError) as exc:
            info["error"] = f"mergeability refresh failed: {exc}"
        else:
            info.pop("error", None)
            if (fresh.get("state") != "OPEN" or fresh.get("mergeable") != "UNKNOWN"):
                led.set_kv(key, "")
                return fresh
            fresh_identity = {"sha": fresh.get("headRefOid"), "base": fresh.get("baseRefName")}
            if fresh_identity != identity:
                info = dict(fresh_identity, observations=1, refreshes=0, since=iso(led.now()))
            view = fresh
    led.set_kv(key, json.dumps(info))
    return view


def _watch_pr(ctx, project, item, pr):
    """One step of the open PR's state machine, one step per tick: gone,
    conflicting, CI still running, CI red, or green and (queued to be)
    merged."""
    led, n = ctx.led, item["number"]
    gh = ctx.gh(project)
    try:
        view = gh.pr_view(pr)
    except (GHError, ValueError) as e:
        _ci_pending(ctx, project, item, pr, {}, reason=f"PR lookup failed: {e}",
                    lookup=True)
        return
    if not _ship_lease(ctx, project, item):
        return
    view = _mergeability_observation(ctx, project, item, pr, view)
    if not _ship_lease(ctx, project, item):
        return
    if view["state"] == "MERGED":
        view = _apply_run_pr_body(led, project, item, pr, gh, view)
        led.set_kv(f"pr-lookup:{project}#{n}:{pr}", None)
        end_billing_spell(led, project, view)
        _shipped(ctx, project, n, pr, led.item(project, n), view, merged=False)
        return
    if view["state"] != "OPEN":
        led.set_kv(f"pr-lookup:{project}#{n}:{pr}", None)
        _closed_pr(ctx, project, item, pr, view)
        return
    # Incomplete observations cannot establish absent CI or erase its budget.
    if (not view.get("headRefOid")
            or not isinstance(view.get("statusCheckRollup"), list)):
        _ci_pending(ctx, project, item, pr, view,
                    reason="PR lookup incomplete: head or checks missing", lookup=True)
        return
    view = _apply_run_pr_body(led, project, item, pr, gh, view)
    blocker = ci_blockers.active(led, project)
    waiting = ci_blockers.pending(led, project, n)
    if waiting:
        _ci_pending(ctx, project, item, pr, view,
                    reason=f"held waiting for CI blocker {waiting}", held=True)
        return
    req = _required_checks_or_defer(ctx, project, item, pr, view)
    if req is None:
        return
    led.set_kv(f"pr-lookup:{project}#{n}:{pr}", None)
    if (ci_blockers.holds(blocker, n) and
            checks_state(view.get("statusCheckRollup"), required=req) == "red"):
        _ci_pending(ctx, project, item, pr, view,
                    reason=f"held waiting for CI blocker {ci_blockers.label(blocker)}", held=True)
        return
    if _missing_ci(ctx, project, item, pr, view, req):
        return
    if view.get("mergeable") == "CONFLICTING":
        base = view.get("baseRefName") or ctx.policy(project).get("base", "main")
        if not _update_reviewed_pr(ctx, project, item, pr, view):
            _rebuild_on_base(ctx, project, item, pr, base)
        return
    # Before anything that reruns or pushes: billing would refuse that CI as well.
    billing = _ci_billing(ctx, project, item, pr, view, req)
    if billing and billing != "mixed":
        return
    if _stale_red_behind_base(ctx, project, item, pr, view, req):
        return
    # A mixed rollup still needs a fix for its real failure, but rerunning or
    # fetching logs for whole workflows can hit the billing-refused job.
    if billing != "mixed" and _ci_rerun(ctx, project, item, pr, view, req):
        return
    if billing != "mixed" and _ci_infra_rerun(ctx, project, item, pr, view, req):
        return
    if _ci_cancelled(ctx, project, item, pr, view, req):
        return
    if not _ship_lease(ctx, project, item):
        return
    state = checks_state(view.get("statusCheckRollup"), required=req)
    if state == "green":
        end_billing_spell(led, project, view)
    if _body_rerun_pending(ctx, project, item, pr, view, req):
        return
    body_failure = None
    if state == "red" and billing != "mixed":
        body_failure = _pr_body_failure_runs(gh, view, req)
        if _rerun_pr_body_failure(
                ctx, project, item, pr, view, req, failure=body_failure):
            return
    # Keep the console's explanation in step with the state this watcher saw.
    # The timestamp for a pending head is initialized by _ci_pending; recording
    # the terminal state here prevents an old pending timestamp from being
    # mistaken for the current wait after CI finishes.
    if state == "pending":
        _ci_pending(ctx, project, item, pr, view)
        return
    ci_key = f"ci:{project}#{item['number']}:{pr}"
    ci_seen = led.get_kv(ci_key)
    ci_info = json.loads(ci_seen) if ci_seen else {}
    ci_info["state"] = state
    ci_info["base"] = view.get("baseRefName")
    if view.get("headRefOid"):
        ci_info["sha"] = view["headRefOid"]
    if req is not None:
        non_req = non_required_failures(view.get("statusCheckRollup"), required=req)
        if non_req:
            ci_info["non_required_failures"] = non_req
        else:
            ci_info.pop("non_required_failures", None)
    led.set_kv(ci_key, json.dumps(ci_info))
    if state == "red":
        # D18 (mahler#18): red CI starts a fix run from the PR branch, with the
        # failing log in its prompt. The conductor's lease goes to the run.
        red_key = f"red:{project}#{n}:{pr}:{view.get('headRefOid') or ''}"
        body_fix = bool(body_failure and not led.get_kv(f"{red_key}:body-fix"))
        _red_ci(ctx, project, item, pr, view, allow_exhausted=body_fix)
        return
    if view.get("mergeable") == "UNKNOWN":
        wait = _kv_json(led, f"mergeability:{project}#{n}:{pr}")
        detail = f"; {wait['error']}" if wait.get("error") else ""
        ctx.say(f"{project}#{n}: PR #{pr} — mergeability unknown{detail}")
        return
    screenshots.capture(ctx, project, item, pr, view)
    screenshot_delivery.deliver(ctx, project, item, pr, view)
    _review_gate(ctx, project, item, pr, view, req)


def _ship_item(ctx, project, item):
    led, n = ctx.led, item["number"]
    if no_change.advance(ctx, project, item):
        return
    branch = item["branch"]
    has_snapshot = bool(branch and branch.startswith("mahler/snapshot/"))
    if ctx.dry_run:
        if item["pr"] and not has_snapshot:
            view = ctx.gh(project).pr_view(item["pr"])
            if view["state"] not in ("OPEN", "MERGED"):
                _closed_pr(ctx, project, item, item["pr"], view)
                return
        ctx.say(f"{project}#{n}: would ship "
                f"{'PR #' + str(item['pr']) if (item['pr'] and not has_snapshot) else '(opening the PR)'}")
        return
    if not _ship_lease(ctx, project, item):
        return
    if item["pr"] and not has_snapshot:
        _watch_pr(ctx, project, item, item["pr"])
        return
    # no PR yet, or a rebuild finished with a snapshot: open it — its CI is watched from the next tick
    unconfirmed = bool(led.get_kv(f"unconfirmed:{project}#{n}"))
    _open_pr(ctx, project, item, ctx.gh(project), ctx.policy(project),
             unconfirmed=unconfirmed)


MISSING_CI_GRACE = timedelta(minutes=10)


def _missing_ci(ctx, project, item, pr, view, required):
    """Reserve one recovery per absent-CI episode, including its resulting head.

    Persist the exact candidate before pushing so a lost response cannot make
    our own head look external, while genuinely external heads get a new episode.
    """
    if view.get("mergeable") == "CONFLICTING":
        return False
    led, n = ctx.led, item["number"]
    key = f"ci-missing:{project}#{n}:{pr}"
    sha = view.get("headRefOid")
    awaited = _awaiting_ci(led, project, n, pr, view)
    if not (required or awaited) or view.get("statusCheckRollup") != [] or not sha:
        if not ctx.dry_run and isinstance(view.get("statusCheckRollup"), list):
            led.set_kv(key, None)
        return False
    if ctx.dry_run:
        return True
    rec = _kv_json(led, key)
    if not rec or sha not in (rec.get("original"), rec.get("recovery_sha")):
        rec = {"original": sha, "since": iso(led.now())}
        led.set_kv(key, json.dumps(rec))
    if rec.get("reserved") and sha == rec.get("recovery_sha") and not rec.get("reconciled"):
        rec["reconciled"] = True
        led.set_kv(key, json.dumps(rec))
    if not rec.get("reserved"):
        if led.now() - parse(rec["since"]) < MISSING_CI_GRACE:
            ctx.say(f"{project}#{n}: PR #{pr} — waiting for CI to start")
            return True
        gh = ctx.gh(project)
        def authorize():
            fresh = gh.pr_view(pr)
            return (fresh.get("state") == "OPEN"
                    and all(fresh.get(k) == view.get(k) for k in
                            ("headRefOid", "headRefName", "baseRefName", "baseRefOid"))
                    and fresh.get("statusCheckRollup") == []
                    and _ship_lease(ctx, project, item))
        if not authorize():
            return True
        rec.update(reserved=True, requested_at=iso(led.now()), outcome="recovery response uncertain")
        led.set_kv(key, json.dumps(rec))
        def before_push(candidate, unchanged):
            rec.update(recovery_sha=candidate)
            led.set_kv(key, json.dumps(rec))
            if awaited:
                _record_awaiting_ci(led, project, n, pr, candidate)
        try:
            if view.get("mergeStateStatus") == "BEHIND":
                result = gh.update_reviewed_branch(
                    ctx.policy(project)["path"], view.get("headRefName"),
                    view.get("baseRefName"), sha, authorize, before_push=before_push)
                if result is None:
                    raise GHError("branch update conflicts with base")
                recovered, unchanged = result
            else:
                recovered = _push_empty_commit_for_rerun(
                    gh, ctx.policy(project)["path"], view.get("headRefName"), sha,
                    authorize=authorize, before_push=before_push)
                unchanged = True
            rec.update(recovery_sha=recovered, reconciled=True, outcome="recovery pushed")
            info = _kv_json(led, f"review:{project}#{n}")
            if unchanged and review.effective(info, pr=pr, sha=sha) == "pass":
                info.update(sha=recovered, updated_from=sha)
            else:
                info = {"sha": recovered, "verdict": "required"}
            led.set_kv(f"review:{project}#{n}", json.dumps(info))
        except (GHError, ValueError, AttributeError) as exc:
            rec["outcome"] = f"recovery unavailable or uncertain: {exc}"
            # Read-only reconciliation on later ticks also covers a process crash.
            try:
                fresh = gh.pr_view(pr)
                if (fresh.get("state") == "OPEN"
                        and fresh.get("headRefOid") == rec.get("recovery_sha")):
                    rec.update(reconciled=True, outcome="recovery push confirmed after uncertain response")
            except (GHError, ValueError):
                pass
            rec["failed"] = not rec.get("reconciled", False)
        led.set_kv(key, json.dumps(rec))
    if not rec.get("failed") and led.now() - parse(rec["requested_at"]) < MISSING_CI_GRACE:
        return True
    if not _ship_lease(ctx, project, item):
        return True
    rec.setdefault("hold_since", iso(led.now()))
    led.set_kv(key, json.dumps(rec))
    waits.hold(led, project, n, "ci_missing",
               f"PR #{pr}: CI never started; {rec['outcome']}", resume="verifying",
               since=rec["hold_since"], wake={"pr": pr, "sha": rec.get("recovery_sha") or sha,
                                              "original": rec["original"]})
    led.release(project, n, holder=CONDUCTOR)
    return True


def _ci_pending(ctx, project, item, pr, view, *, reason="CI still running", lookup=False, held=False):
    """CI still running. It is watched across ticks (the 30s loop never blocks
    a tick), but a hung CI must not park the item silently: past
    verify_timeout_minutes it goes to ``waiting`` (cause ci_stalled, D52). A new head SHA
    (e.g. a fix run's push) restarts the wait, because CI starts over.
    Lookup outages have their own timer, cleared by a successful lookup, so
    a single network failure cannot inherit hours spent watching CI."""
    if not _ship_lease(ctx, project, item):
        return
    led, n = ctx.led, item["number"]
    pol = ctx.policy(project)
    key = f"{'pr-lookup' if lookup else 'ci'}:{project}#{n}:{pr}"
    sha = view.get("headRefOid") or ""
    seen = led.get_kv(key)
    info = json.loads(seen) if seen else None
    if not info or not info.get("since") or (sha and info.get("sha") != sha):
        info = {"sha": sha, "since": iso(led.now())}
    if held or info.pop("held", False):
        info["since"] = iso(led.now())
    info["state"] = "pending"
    if held:
        info["held"] = True
    led.set_kv(key, json.dumps(info))
    if led.now() - parse(info["since"]) <= timedelta(minutes=pol["verify_timeout_minutes"]):
        ctx.say(f"{project}#{n}: PR #{pr} — {reason}")
        return
    elapsed = int((led.now() - parse(info["since"])).total_seconds() // 60)
    last = led.last_run(project, n, roles=("build", "fix"))
    if (last and (last["outcome"] or "").startswith("launch failed:")
            and last["ended_at"] and parse(last["ended_at"]) >= parse(item["state_changed_at"])):
        reason = last["outcome"]
    reason = f"PR #{pr}: {reason} after {elapsed} min"
    waits.hold(led, project, n, "ci_stalled", reason, resume="verifying", wake={"pr": pr})
    led.release(project, n, holder=CONDUCTOR)


def _merge_queued(ctx, project, item, pr, view, required=None):
    """Checks are acceptable: request the merge, then watch for it to land.

    mahler#211 — GitHub's native merge queue (once enabled on the base branch)
    re-tests the PR against the *actual* combined state before merging, not
    just the PR in isolation, so `gh pr merge` may only enqueue it rather than
    merge it on the spot. Re-viewing right after the request catches the
    common case (no queue, or the queue was empty and free) in the same tick,
    the same way a direct merge always has. A PR that stays open and green
    past `verify_timeout_minutes` — the queue's re-test failed and it was
    kicked back out, or the queue is stuck — goes to ``waiting`` (cause
    merge_queue, D52) and retries with backoff, rather than waiting silently forever."""
    led, n = ctx.led, item["number"]
    gh = ctx.gh(project)
    pol = ctx.policy(project)
    key = f"queue:{project}#{n}:{pr}"
    sha = view.get("headRefOid") or ""
    seen = led.get_kv(key)
    info = json.loads(seen) if seen else None
    if not info or info.get("sha") != sha:
        try:
            fresh = gh.pr_view(pr)
            if (not sha or not view.get("baseRefName") or
                    fresh.get("headRefOid") != sha or
                    fresh.get("baseRefName") != view.get("baseRefName") or
                    fresh.get("state") != "OPEN" or
                    fresh.get("mergeable") != "MERGEABLE" or
                    _awaiting_ci(led, project, n, pr, fresh) or
                    checks_state(fresh.get("statusCheckRollup"), required=required) not in ("green", "none")):
                _ci_pending(ctx, project, item, pr, fresh,
                            reason="PR changed or metadata incomplete; retrying verification")
                return
            contains = gh.base_in_head(pol["path"], fresh["baseRefName"], sha)
            if contains is not True and contains is not False:
                raise GHError("freshness: ancestry is unknown")
        except (GHError, ValueError) as e:
            _ci_pending(ctx, project, item, pr, view, reason=f"freshness check failed: {e}")
            return
        # Fetch/API calls can take long enough for an interactive claim (D6).
        if not _ship_lease(ctx, project, item):
            return
        if not contains:
            if not _update_reviewed_pr(ctx, project, item, pr, fresh):
                _update_unreviewed_pr(ctx, project, item, pr, fresh)
            return
        if not _vet_pr_dependencies(ctx, project, item, pr, gh, fresh):
            return
        if not _protect_parent_targets(ctx, project, item, pr, gh, fresh):
            return
        if not _ship_lease(ctx, project, item):
            return
        ctx.merge_requested = True  # even an uncertain API failure consumes this tick
        gh.pr_merge(pr, sha)
        led.set_kv(key, json.dumps({"sha": sha, "since": iso(led.now())}))
        after = gh.pr_view(pr)
        if after["state"] == "MERGED":
            _shipped(ctx, project, n, pr, led.item(project, n), after)
        elif after["state"] != "OPEN":
            _closed_pr(ctx, project, item, pr, after)
        else:
            ctx.say(f"{project}#{n}: PR #{pr} — checks acceptable, merge requested; waiting for GitHub")
        return
    if led.now() - parse(info["since"]) <= timedelta(minutes=pol["verify_timeout_minutes"]):
        ctx.say(f"{project}#{n}: PR #{pr} — waiting for the merge queue")
        return
    elapsed = int((led.now() - parse(info["since"])).total_seconds() // 60)
    reason = (f"PR #{pr} passed checks but hasn't merged in {elapsed} min — "
              "check the merge queue")
    waits.hold(led, project, n, "merge_queue", reason, resume="verifying", wake={"pr": pr})
    led.release(project, n, holder=CONDUCTOR)


def _open_pr(ctx, project, item, gh, pol, unconfirmed=False):
    led, n = ctx.led, item["number"]
    ref = item["branch"]
    if not ref:
        retry_or_fail(ctx, project, n, led.item(project, n), None, "nothing to ship")
        led.release(project, n, holder=CONDUCTOR)
        return
    base = pol.get("base", "main")
    branch = None
    existing_view = None
    if item["pr"]:
        try:
            existing_view = gh.pr_view(item["pr"])
            if existing_view["state"] == "MERGED":
                existing_view = _apply_run_pr_body(
                    led, project, item, item["pr"], gh, existing_view)
                _shipped(ctx, project, n, item["pr"], item, existing_view, merged=False)
                return
            if existing_view.get("headRefName"):
                branch = existing_view["headRefName"]
        except (GHError, ValueError) as e:
            ctx.say(f"{project}#{n}: existing PR #{item['pr']} lookup failed — {e}")
            led.release(project, n, holder=CONDUCTOR)
            return

    if not branch:
        branch = f"mahler/{n}-{runner.slug(item['title'])}"

    try:
        old_head = existing_view.get("headRefOid") if existing_view else None
        sha = gh.push_branch(pol["path"], branch, ref)   # the branch, pushed if needed
        pr = gh.pr_for_head(branch)
        body_key = f"pr-body:{project}#{n}"
        body_section = led.get_kv(body_key) or ""
        manual = row_get(item, "manual_steps")
        if manual is not None:
            body_section = gh_module.merge_pr_body(
                body_section, "## Manual steps for the owner\n" + manual)
        body_section = redact.redact(body_section)
        created = False
        if pr is None:
            needs = needs_human_of(gh.issue_body(n))
            body = pr_body(n, item["summary"], needs, unconfirmed=unconfirmed)
            body = gh_module.merge_pr_body(body, body_section)
            pr = gh.pr_create(branch, base, item["title"],
                              body)
            created = True
            if body_section:
                led.set_kv(body_key, None)
        else:
            if body_section:
                current_view = (existing_view if item["pr"] == pr and existing_view
                                else gh.pr_view(pr))
                _apply_run_pr_body(led, project, item, pr, gh, current_view)
            if existing_view and old_head and sha and sha != old_head:
                last_run = led.last_run(project, n, roles=("build", "fix"))
                if (last_run and row_get(last_run, "role") == "fix"
                        and row_get(last_run, "outcome", "").startswith("DONE")):
                    _post_fix_push_comment(ctx, project, n, pr, pol["path"], gh, last_run, old_head, sha)
    except (GHError, ValueError) as e:
        if isinstance(e, GHError) and _missing_remote_ref(e, ref):
            led.set_kv(f"ship_snapshot:{project}#{n}", None)
            if (item["pr"] and existing_view and existing_view.get("state") == "OPEN"
                    and existing_view.get("headRefName")):
                led.upsert_item(project, n, branch=existing_view["headRefName"])
                led.event("snapshot_missing", project, n, {
                    "ref": ref, "pr": item["pr"], "recovery": "watch_open_pr"})
                ctx.say(f"{project}#{n}: saved ref `{ref}` is missing; continuing to watch "
                        f"open PR #{item['pr']}")
            else:
                reason = f"saved ref `{ref}` is missing — rebuilding from current base"
                led.set_state(project, n, "ready", reason, pr=None, branch=None)
                led.event("snapshot_missing", project, n, {
                    "ref": ref, "recovery": "rebuild_from_base"})
                ctx.ping(f"Rebuilding — {project} #{n}",
                         f"The saved branch `{ref}` is missing; a clean rebuild from current "
                         "base is queued.",
                         project, n, priority="low", card=True)
            led.release(project, n, holder=CONDUCTOR)
            return
        ctx.say(f"{project}#{n}: opening PR failed — {e}")
        led.release(project, n, holder=CONDUCTOR)
        return
    # Keep the durable rebuild fallback separately from the branch watched for
    # CI: a closed PR's head may be deleted before runner.prepare fetches/prunes.
    # Save it first so a crash cannot leave only the disposable PR head recorded.
    if ref.startswith("mahler/snapshot/"):
        led.set_kv(f"ship_snapshot:{project}#{n}", ref)
    led.upsert_item(project, n, pr=pr, branch=branch,
                    **({"attempts": 0, "esc_fails": 0} if item["pr"] != pr else {}))
    led.event("pr_opened", project, n, {"pr": pr, "branch": branch, "sha": sha})
    action = f"opened PR #{pr}" if created else f"adopted PR #{pr}"
    ctx.say(f"{project}#{n}: {action} from `{branch}` (base {base}) — verifying")


def pr_merged(view):
    """True only with proof the PR merged: a closed-unmerged PR also leaves
    'not OPEN' behind, and must not become UAT, release-note or scorecard
    evidence of a shipped change."""
    return view.get("state") == "MERGED" or bool(view.get("mergedAt"))


def record_uat_if_needed(ctx, project, n, pr, item, view):
    """Register every confirmed merge, preserving custom checks when supplied.

    Used by the conductor and by sync's recovery of externally merged PRs.
    A temporary write failure is retried by the closed-shipment evidence poll.
    """
    needs = needs_human_of(view.get("body"))
    if not pr_merged(view):
        return needs
    needs = needs or "- Verify the shipped change and record passing evidence."
    sha = (view.get("mergeCommit") or {}).get("oid") or ""
    try:
        ctx.led.add_uat(project, n, pr, sha, row_get(item, "title", ""), needs,
                        shipped_at=view.get("mergedAt"))
    except Exception as e:                  # noqa: BLE001 — a ship must not break
        ctx.say(f"{project}#{n}: couldn't record the UAT item — {e}")
    return needs


def record_release_item_if_needed(ctx, project, n, pr, item, view):
    """Snapshot shipped issue into the project's unreleased draft (DESIGN D31).
    Bookkeeping — a failure here never stops the ship."""
    if not pr_merged(view):
        return
    sha = (view.get("mergeCommit") or {}).get("oid") or view.get("headRefOid") or ""
    summary = row_get(item, "summary", "") or pr_summary_of(view.get("body")) or ""
    labels = row_get(item, "labels", "[]")
    title = row_get(item, "title", "")
    try:
        ctx.led.snapshot_release_item(
            project, n, pr=pr, title=title, summary=summary,
            merge_sha=sha, labels=labels, shipped_at=view.get("mergedAt") or iso(ctx.led.now()))
    except Exception as e:                  # noqa: BLE001 — a ship must not break
        ctx.say(f"{project}#{n}: couldn't snapshot release item — {e}")


def _cleanup_interactive_worktree(ctx, project, n, view):
    key = f"ship_worktree:{project}#{n}"
    branch_key = f"ship_worktree_branch:{project}#{n}"
    wt = ctx.led.get_kv(key)
    if wt:
        notice = runner.cleanup_interactive_worktree(
            ctx.policy(project)["path"], wt, ctx.led.get_kv(branch_key),
            view.get("headRefOid"))
        ctx.say(f"{project}#{n}: {notice}")
    ctx.led.set_kv(key, None)
    ctx.led.set_kv(branch_key, None)


def _shipped(ctx, project, n, pr, item, view, merged=True):
    """Close the loop: comment the summary plus the issue's 'Needs a human to
    check' list, ping, and mark the item shipped."""
    if not pr_merged(view):
        raise ValueError(f"PR #{pr} has not been confirmed merged")
    led = ctx.led
    _cleanup_interactive_worktree(ctx, project, n, view)
    how = "squash-merged" if merged else "merged"
    lines = [f"**Shipped** — PR #{pr} {how}.", "",
             item["summary"] or pr_summary_of(view.get("body")) or ""]
    screenshot_delivery.record_merge(ctx, project, n, pr, view)
    needs = record_uat_if_needed(ctx, project, n, pr, item, view)
    record_release_item_if_needed(ctx, project, n, pr, item, view)
    if needs:
        lines += ["", "## Needs a human to check", needs]
    try:
        ctx.gh(project).comment(n, "\n".join(lines))
    except GHError as e:
        ctx.say(f"{project}#{n}: couldn't post the shipped comment — {e}")
    ctx.ping(f"Shipped — {project} #{n}", item["title"], project, n, tags="rocket", card=True)
    parent = led.get_kv(f"parent-ship:{project}#{n}") == str(pr)
    led.set_state(project, n, "parent" if parent else "shipped", f"shipped via PR #{pr}")
    led.set_kv(f"rebuild-context:{project}#{n}", "")
    ci_blockers.active(led, project)
    maintenance = config.maintenance_policy(ctx.cfg, project)
    passes = maintenance["passes"] if maintenance["enabled"] else ()
    led.event("shipped", project, n, {"pr": pr, "merged": pr_merged(view)}, passes=passes)
    # Platform-audit pass (mahler#206) is not one of the eight D20 passes and
    # isn't per-project opt-in, so it isn't in `passes` above — it anchors on
    # its own configured project's throughput instead.
    audit_pol = config.platform_audit_policy(ctx.cfg)
    if audit_pol["enabled"] and project == audit_pol["project"]:
        led.increment_maintenance_merged(project, config.PLATFORM_AUDIT_PASS)
    practices_pol = config.practices_audit_policy(ctx.cfg)
    if practices_pol["enabled"] and project == practices_pol["project"]:
        led.increment_maintenance_merged(project, config.PRACTICES_AUDIT_PASS)
    led.release(project, n, holder=CONDUCTOR)
    from . import post_merge
    post_merge.register(ctx, project, n, view)
    if not parent:
        mirror_shipped(ctx, project, led.item(project, n))
    _close_replaced_prs(ctx, project, n, pr)


def mirror_shipped(ctx, project, item):
    """Close and label a shipment, retryable even after it leaves the open poll."""
    n = item["number"]
    try:
        gh = ctx.gh(project)
        if gh.issue_state(n) != "CLOSED":
            gh.close_issue(n)
        # Closure is confirmed independently of the label write, so a later
        # owner reopen is still adverse evidence if the label write fails.
        ctx.led.set_kv(f"shipped_closed:{project}:{n}", "1")
        current = gh.issue_labels(n)
        gh.set_state_label(n, "shipped", current)
        ctx.led.upsert_item(project, n, mirror="mahler:shipped")
        ctx._labels.pop((project, n), None)
    except GHError as e:
        ctx.say(f"{project}#{n}: shipped label update failed — {e}")
