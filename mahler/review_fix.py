"""Review findings and review-triggered fixes (split out of ship.py, mahler#1939).

What happens after the adversarial review returns findings: locating them,
spotting repeated findings and reviews that are not converging, choosing where a
fix resumes, closing the review loop once it is exhausted, and starting the
review-triggered fix run. The gate itself lives in review_gate.py. ship.py
re-exports these names, so callers and tests keep using ship.*.
"""

import json
import re
from datetime import timedelta

from . import host_pressure, platforms, review, router, waits
from .ci_failures import _record_fix_charge, fix_exhausted, fix_route
from .gh import GHError, checks_state
from .ledger import CONDUCTOR, iso, row_get
from .review_gate import (
    _PROTECTED_PROSE,
    _clear_charged_if_fix_completed,
    _fix_wait,
    _format_design_plan,
    _handle_design_followups,
    _is_protected_blocker,
    _kv_json,
    _kv_json_list,
    _review_in_cycle,
    _stall_due,
    _stall_escalation_event,
    _stall_ping,
    _stall_soft_candidate,
)
from .tick import busy_platforms
from .vet_gate import _hold_dependency_vetting


def _quota_kwargs(*args):
    """tick's quota-resume lookup, imported at call time (no import cycle)."""
    from .tick import _quota_resume_kwargs
    return _quota_resume_kwargs(*args)


def _ship():
    """ship.py, looked up at call time: no import cycle, and patch.object(ship, ...)
    in tests still reaches the helpers this module borrows from it (start above all)."""
    from . import ship
    return ship


def _finding_files(findings):
    """Return each finding's leading repo-relative location without line numbers.

    The review recipe separates findings with `` | `` and requires each one to
    name its file.  Only the leading ``file:`` location is structural; dotted
    expressions later in the prose (for example ``json.loads``) are not files.
    Unknown or malformed locations are inconclusive rather than evidence of
    divergence.
    Directory paths and every dotted filename component remain significant:
    ``src/a/index.test.ts`` and ``src/b/index.test.tsx`` are distinct files.
    Extensions are optional, and leading-dot basenames are valid:
    ``Dockerfile``, ``build/Makefile``, and ``.gitignore`` all count.
    """
    locations = set()
    for finding in re.split(r"\s+\|\s+", findings or ""):
        match = re.match(
            r"\s*(?:[-*]\s+)?`?(?P<path>(?:[\w@+.-]+/)*"
            r"\.?[\w@+-]+(?:\.[\w@+-]+)*)`?:",
            finding)
        if match:
            locations.add(match.group("path"))
    return locations


def _finding_locations(findings):
    """Every finding's leading ``file:line`` as a set of (file, line), or None
    when any finding lacks one — such a review can't be judged a repeat."""
    locations = set()
    for finding in re.split(r"\s+\|\s+", findings or ""):
        if not finding.strip():
            continue
        match = re.match(r"\s*(?:[-*]\s+)?`?(?P<path>[\w@+./-]+?):(?P<line>\d+)`?\b",
                         finding)
        if not match:
            return None
        locations.add((match.group("path"), int(match.group("line"))))
    return locations or None


def _repeat_finding(ctx, project, n, view):
    """Whether this failed review repeats the previous round's finding: every
    finding names a file:line the previous round also named, on a different
    PR head, and the cited source line reads the same at both heads. A
    reviewer misreading masked tool output (`******`, mahler#628) re-fails the
    same unchanged line every round; a real regression or a changed line is
    never a repeat. Anything unreadable counts as not a repeat."""
    led, sha = ctx.led, view.get("headRefOid")
    history = [r for r in json.loads(led.get_kv(f"reviewfindings:{project}#{n}") or "[]")
               if r.get("pr", led.item(project, n)["pr"]) == led.item(project, n)["pr"]]
    if len(history) < 2 or history[-1]["sha"] != sha:
        return None
    prev, cur = history[-2], history[-1]
    if not prev.get("sha") or prev["sha"] == sha:
        return None
    if cur.get("classified") is not None or prev.get("classified") is not None:
        if (cur.get("classified") is None or prev.get("classified") is None
                or not review.same_findings(prev["classified"], cur["classified"])):
            return None
    now, before = _finding_locations(cur["findings"]), _finding_locations(prev["findings"])
    if not now or not before or not now <= before:
        return None
    gh, path = ctx.gh(project), ctx.policy(project)["path"]
    try:
        for file, line in now:
            old = gh.source_line(path, prev["sha"], file, line)
            if old is None or old != gh.source_line(path, sha, file, line):
                return None
    except GHError:
        return None
    return cur


def _review_not_converging(ctx, project, item, pr, view):
    """Record two divergent transitions as evidence, without stopping shipping."""
    led, n = ctx.led, item["number"]
    window = review.window(led, project, n, pr)
    rounds = [{"sha": r["sha"], "findings": review.render(r["reviews"][-1]["classified"])
               if r["reviews"][-1].get("classified") is not None
               else r["reviews"][-1].get("findings") or ""} for r in window]
    # Legacy failed-review evidence remains useful during rollout.
    if len(rounds) < 3:
        history = json.loads(led.get_kv(f"reviewfindings:{project}#{n}") or "[]")
        rounds = [r for r in history[int(led.get_kv(f"reviewconvergence:{project}#{n}") or 0):]
                  if r.get("pr", pr) == pr]
    if len(rounds) < 3 or rounds[-1]["sha"] != view.get("headRefOid"):
        if not ctx.dry_run and len(rounds) < 3:
            led.set_kv(f"reviewdrift:{project}#{n}:{pr}", None)
        return False

    # A location-less review is inconclusive. Overlap with any earlier round
    # means the latest problem is not new, so it resets the divergence streak.
    seen_files = set()
    divergent = 0
    for round_ in rounds:
        files = _finding_files(round_["findings"])
        if not files or files & seen_files:
            divergent = 0
        elif seen_files:
            divergent += 1
        seen_files.update(files)
    if divergent < 2:
        if not ctx.dry_run:
            led.set_kv(f"reviewdrift:{project}#{n}:{pr}", None)
        return False

    # File drift is diagnostic evidence, never a reason to demote a blocker
    # or ask the owner to arbitrate review scope.
    if not ctx.dry_run:
        led.set_kv(f"reviewdrift:{project}#{n}:{pr}", json.dumps({
            "sha": view.get("headRefOid"), "rounds": rounds,
            "reason": "Different files signal scope drift; classified evidence decides blocking."}))
    return True


def _explored_head(led, project, n):
    """Whether the PR head now failing came from an exploration run (mahler#423).

    Judged by the run that pushed it — the latest build/fix that ended DONE —
    not the latest row: a fix that failed to launch or died on quota leaves a
    newer row with explore=0, and must not turn an explored failure into a
    spent attempt on the next tick."""
    run = led.q1("SELECT explore FROM runs WHERE project=? AND number=? "
                 "AND role IN ('build','fix') AND outcome='DONE' "
                 "ORDER BY id DESC LIMIT 1", (project, n))
    return bool(run and run["explore"])


def _code_source(led, project, number, branch):
    return led.q1("SELECT * FROM runs WHERE project=? AND number=? AND branch=? "
                  "AND role IN ('build','fix') AND status='ended' AND outcome='DONE' "
                  "AND coalesce(stop_reason, '') NOT IN ('resume_rejected', 'preempted', 'lost-lease') "
                  "ORDER BY id DESC LIMIT 1", (project, number, branch))


def _resume_source(ctx, project, item, head, key, busy, size, min_tier):
    # Reserving the cycle before launch bounds retries even across a crash.
    if ctx.led.get_kv(f"{key}:resume"):
        return None
    source = _ship()._code_source(ctx.led, project, item["number"], head)
    if not source or not row_get(source, "session_id"):
        return None
    name = source["platform"]
    if not platforms.supports_resume(ctx.cfg["platforms"].get(name, {})):
        return None
    if router.preferred_for_project(
            ctx.cfg, ctx.led, ctx.policy(project), "fix", name, item["pin"], busy,
            size=size, min_tier=min_tier, burst_lines=ctx.burst_lines, item=item):
        return source
    return None


def launchable(ctx, project, items):
    """(item, route) for each of `items` whose failed review a fix run could
    pick up (DESIGN D63). Read-only: ledger evidence, no GitHub calls."""
    led, out = ctx.led, []
    for item in items:
        n, pr = item["number"], item["pr"]
        if not pr:
            continue
        ci = _kv_json(led, f"ci:{project}#{n}:{pr}")
        sha = ci.get("sha")
        if ci.get("state") not in ("green", "none") or not sha:
            continue
        info = _kv_json(led, f"review:{project}#{n}")
        if (not _review_in_cycle(led, project, n, info, completed=True)
                or review.effective_for_item(led, project, n, pr=pr, sha=sha) != "fail"):
            continue
        key = f"reviewfix:{project}#{n}:{pr}:{sha}"
        if fix_exhausted(ctx, project, item, key):
            continue
        out.append((item, {**fix_route(ctx, project, item), "resume_key": key}))
    return out


def _accumulated_findings(led, project, n, pr, latest):
    """Every distinct blocking finding the reviewers raised on this PR."""
    seen, parts = set(), []
    history = [r for r in _kv_json_list(led, f"reviewfindings:{project}#{n}")
               if r.get("pr", pr) == pr]
    for text in [r.get("findings") or "" for r in history] + [latest or ""]:
        if text and text not in seen:
            seen.add(text)
            parts.append(text)
    return "\n\n".join(f"- {t}" for t in parts)


def _finish_fresh_rebuild(ctx, project, item, marker):
    """Second half of the fresh rebuild, after the PR is closed: drop its branch, then
    spend the single allowance and queue the build. False means retry on a later tick."""
    led, cfg, n = ctx.led, ctx.cfg, item["number"]
    pol, pr = ctx.policy(project), marker["pr"]
    try:
        if marker.get("branch"):
            ctx.gh(project).delete_branch(marker["branch"])
    except GHError as e:
        ctx.say(f"{project}#{n}: fresh rebuild of PR #{pr}: branch cleanup deferred — {e}")
        return False
    # One local transaction: any failure rolls back to the pending marker and the tracked
    # PR, so `_closed_pr` retries the whole handoff instead of failing a closed PR.
    with led._tx():
        led.set_kv(f"fresh-rebuild:{project}#{n}", f"{pr}@{marker.get('sha', '')}")
        led.set_kv(f"rebuild-context:{project}#{n}", marker.get("findings", ""))
        led.set_kv(f"unowned-rebuild:{project}#{pr}", iso(led.now()))
        led.set_kv(f"agent_steps:{project}#{n}", None)
        led.set_kv(f"pr-body:{project}#{n}", None)
        led.upsert_item(project, n, pr=None, attempts=0, esc_fails=0, branch=None,
                        esc_tier=router.cap_escalation(cfg, pol, 99, marker.get("size"),
                                                       pin=item["pin"]))
        waits.hold(led, project, n, "review_nonconvergent",
                   f"PR #{pr} kept failing review; rebuilding from base at the top tier",
                   resume="ready")
        rec = waits.load(led, project, n) or {}
        rec["next_at"] = iso(led.now() + timedelta(minutes=30))
        led.set_kv(waits.key(project, n), json.dumps(rec))
        led.set_kv(f"fresh-rebuild-closing:{project}#{n}", None)
    led.release(project, n, holder=CONDUCTOR)
    return True


def _review_exhausted(ctx, project, item, pr, view, findings, size):
    """A review that will not converge never ends in `failed` (mahler#1262): merge
    with follow-ups when nothing protected blocks, else one fresh rebuild from
    base at the top tier with the accumulated findings, else one owner question."""
    led, cfg, n = ctx.led, ctx.cfg, item["number"]
    pol = ctx.policy(project)
    sha = view.get("headRefOid") or ""
    info = _kv_json(led, f"review:{project}#{n}")
    if (not _review_in_cycle(led, project, n, info, completed=True)
            or (led.get_kv(f"review-cycle:{project}#{n}") is not None
                and (info.get("sha") != sha or info.get("pr") != pr))):
        if not _review_in_cycle(led, project, n, info):
            led.set_kv(f"review:{project}#{n}", None)
        _ship()._review_gate(ctx, project, item, pr, view)
        return True
    history = [r for r in _kv_json_list(led, f"reviewfindings:{project}#{n}")
               if r.get("pr", pr) == pr]
    classified = next((r["classified"] for r in reversed(history)
                       if isinstance(r.get("classified"), list)), None)
    blocking = [f for f in (classified or []) if isinstance(f, dict)
                and f.get("severity") == "blocking"]
    protected = [f for f in blocking if _is_protected_blocker(f)]
    if classified is None and _PROTECTED_PROSE.search(str(findings or "")):
        protected = [{"location": "review", "scenario": str(findings)[:120]}]
    try:
        base = view.get("baseRefName") or pol.get("base", "main")
        green = checks_state(view.get("statusCheckRollup"),
                             required=_ship()._required_checks(ctx, project, base)) == "green"
    except (GHError, ValueError, TypeError):
        green = False
    if classified is not None and blocking and not protected and green:
        record = {"disposition": "followups", "findings": blocking,
                  "run_id": f"exhausted-{sha[:8]}",
                  "justification": "Review did not converge after the maximum fix attempts; "
                                   "no remaining blocker is protected and CI is green."}
        led.set_kv(f"design:{project}#{n}:{pr}:{sha}", json.dumps(record))
        if _handle_design_followups(ctx, project, item, pr, view, sha, record,
                                    _kv_json(led, f"review:{project}#{n}")):
            return True

    if not led.get_kv(f"fresh-rebuild:{project}#{n}"):
        # Close the PR and drop its branch before the item moves on: a surviving remote
        # branch would make the next build start from the rejected work. The marker lets a
        # later tick finish the job (`_closed_pr`) if a step fails after the PR is closed.
        gh = ctx.gh(project)
        marker = {"pr": pr, "sha": sha, "branch": view.get("headRefName") or item["branch"],
                  "findings": _accumulated_findings(led, project, n, pr, findings), "size": size}
        led.set_kv(f"fresh-rebuild-closing:{project}#{n}", json.dumps(marker))
        try:
            try:
                gh.pr_close(
                    pr, "Closing: independent review did not converge on this branch; the "
                        "conductor is rebuilding from base with all accumulated findings.")
            except GHError:
                if gh.pr_view(pr).get("state") == "OPEN":
                    raise
        except GHError as e:
            led.set_kv(f"fresh-rebuild-closing:{project}#{n}", None)
            ctx.say(f"{project}#{n}: fresh rebuild of PR #{pr} deferred — {e}")
            return False
        return _finish_fresh_rebuild(ctx, project, item, marker)

    summary = "; ".join(f"{f.get('location', '?')}: {f.get('scenario', '')}"
                        for f in protected[:3]) or str(findings or "see the review comments")[:200]
    question = (f"Review keeps blocking PR #{pr} on: {summary}. Merge and track these as "
                "follow-ups, or rethink the issue?")
    options = ["merge with follow-ups", "rethink issue"]
    led.set_state(project, n, "needs_you", question, question=question, options=json.dumps(options))
    ctx.ping(f"Needs you — {project} #{n}", question, project, n, priority="high", tags="warning", card=True)
    led.release(project, n, holder=CONDUCTOR)
    return True


def _is_missing_gate_evidence_finding(text):
    text = str(text)
    has_evidence_ref = bool(re.search(
        r"conductor.*(?:dependency[- ]vetting|gate)|"
        r"dependency[- ]vetting(?:\s+gate)?|"
        r"gate\s+evidence",
        text, re.I))
    has_missing_ref = bool(re.search(
        r"missing|lack[s]?|not (?:posted|provided|found|given|run)|no (?:gate )?evidence|absent|unavailable|without",
        text, re.I))
    return has_evidence_ref and has_missing_ref


def _all_missing_gate_evidence(findings, led=None, project=None, number=None):
    blocker_texts = []
    if led and project and number is not None:
        try:
            info = json.loads(led.get_kv(f"review:{project}#{number}") or "{}")
            classified = info.get("classified")
            if isinstance(classified, list) and classified:
                for f in classified:
                    if isinstance(f, dict) and f.get("severity") == "blocking":
                        blocker_texts.append(
                            f"{f.get('scenario', '')} {f.get('consequence', '')} "
                            f"{f.get('location', '')} {f.get('done_when', '')}"
                        )
        except Exception:
            pass

    if not blocker_texts and findings:
        if isinstance(findings, list):
            for item in findings:
                if isinstance(item, dict):
                    if item.get("severity") == "blocking":
                        blocker_texts.append(
                            f"{item.get('scenario', '')} {item.get('consequence', '')} "
                            f"{item.get('location', '')} {item.get('done_when', '')}"
                        )
                elif isinstance(item, str) and item.strip():
                    blocker_texts.append(item.strip())
        elif isinstance(findings, str) and findings.strip():
            raw = findings.strip()
            if " | " in raw:
                parts = raw.split(" | ")
            elif "\n" in raw:
                parts = raw.splitlines()
            else:
                parts = [raw]
            for p in parts:
                cleaned = p.strip().lstrip("-* ").strip()
                if not cleaned:
                    continue
                if re.search(r"\[\s*nonblocking\b", cleaned, re.I):
                    continue
                blocker_texts.append(cleaned)

    if not blocker_texts:
        return False

    return all(_is_missing_gate_evidence_finding(t) for t in blocker_texts)


def _review_triggered_fix(ctx, project, item, pr, view, findings, *, base_conflict=False, design_plan=None):
    """A failed review feeds back as a fix round (BACKLOG's resolved "output
    shape"): the same routing and attempts/escalation bookkeeping as a red-CI
    fix (`_red_ci`), except the fix prompt carries the review's findings
    instead of a failing-log tail, and the dedup key is its own so a review
    failure and a CI failure on the same sha are never double-counted as one
    event. Left as its own function rather than sharing `_red_ci`'s body
    (mahler#232's per-cycle dedup fix lives there) so this new path can never
    perturb that already-hardened one."""
    led, cfg, n = ctx.led, ctx.cfg, item["number"]
    sha = view.get("headRefOid") or ""
    # A lost lease or replayed tick must not launch alongside an existing fix.
    if any(r["project"] == project and r["number"] == n and r["role"] == "fix"
           for r in led.active_runs()):
        ctx.say(f"{project}#{n}: PR #{pr} — review fix still in progress")
        return
    if not base_conflict and not design_plan and _all_missing_gate_evidence(findings, led=led, project=project, number=n):
        ctx.say(f"{project}#{n}: PR #{pr}: review blocked because conductor dependency-vetting "
                "gate evidence was missing or disputed")
        _hold_dependency_vetting(
            ctx, project, item, pr, ctx.gh(project), view, "", kind="evidence",
            comment_key=f"review-missing-gate-evidence:{project}#{n}:{pr}:{sha}")
        return
    dup_key = f"reviewdup:{project}#{n}"
    if (not base_conflict and _kv_json(led, dup_key).get("sha") != sha
            and not led.get_kv(f"reviewdone:{project}#{n}:{pr}:{sha}")):
        repeated = _ship()._repeat_finding(ctx, project, n, view)
        if repeated:
            # Same finding on the same unchanged line: a second opinion, not
            # another fix run, ping or tier escalation. If the alternate
            # reviewer fails it too, the record above lets the normal fix flow run.
            led.set_kv(dup_key, json.dumps({
                "sha": sha, "reviewer": repeated.get("platform")}))
            led.set_kv(f"review:{project}#{n}", None)
            ctx.say(f"{project}#{n}: PR #{pr} — review repeats its previous finding on an "
                    "unchanged line; asking a reviewer on another platform")
            led.event("review_repeat", project, n,
                      {"sha": sha, "reviewer": repeated.get("platform")})
            return
    pol = ctx.policy(project)
    head = view.get("headRefName") or item["branch"]
    last = led.last_run(project, n, roles=("build", "fix"))
    explore_failure = base_conflict or _explored_head(led, project, n)
    attempts = item["attempts"] + (0 if explore_failure else 1)
    size = next((l.split(":", 1)[1] for l in json.loads(row_get(item, "labels", "[]"))
                 if l.startswith("size:")), None)
    cur_tier = router.cap_escalation(cfg, pol, row_get(item, "esc_tier", 0),
                                     size, pin=item["pin"])
    if cur_tier != row_get(item, "esc_tier", 0):
        led.upsert_item(project, n, esc_tier=cur_tier)
    key = f"reviewfix:{project}#{n}:{pr}:{view.get('headRefOid') or ''}"
    launched = _kv_json(led, f"{key}:run")
    previous_fix = led.run(launched["run_id"]) if launched.get("run_id") else None
    if previous_fix and (previous_fix["status"] != "ended" or not previous_fix["outcome"]):
        return  # finalization has not accounted for this run yet
    _clear_charged_if_fix_completed(led, project, n, key)
    if led.get_kv(f"{key}:charged"):
        attempts = item["attempts"]
    if not led.get_kv(key):
        led.set_kv(key, iso(led.now()))

        cur_fails = row_get(item, "esc_fails", 0)
        new_fails = cur_fails + (0 if explore_failure else 1)
        new_tier = cur_tier
        last_platform = last["platform"] if last else None
        run_tier = router.tier_of(cfg.get("platforms", {}).get(last_platform, {})) if last_platform else 1
        if not explore_failure and new_fails >= 2:
            # At the highest eligible tier cap_escalation returns the same
            # tier.  Keep the ordinary retry path: max_attempts, not the
            # escalation cap, decides when this becomes Stuck.
            new_tier = router.cap_escalation(cfg, pol, max(cur_tier, run_tier) + 1,
                                              size, pin=item["pin"])
            new_fails = 0
            ctx.say(f"{project}#{n}: escalated to tier {new_tier} after a failed review on tier <= {max(cur_tier, run_tier)}")
            led.event("escalated", project, n, {"tier_from": cur_tier, "tier_to": new_tier,
                      "platform": last_platform, "reason": "failed review"})

        if not explore_failure and attempts >= pol["max_attempts"]:
            if not design_plan and _ship()._maybe_start_design(ctx, project, item, pr, view, sha, {"findings": findings}):
                return
            if not design_plan:
                if not _review_exhausted(ctx, project, item, pr, view, findings, size):
                    led.set_kv(key, None)       # nothing was spent; retry next tick
                return

        led.upsert_item(project, n, esc_tier=new_tier, esc_fails=new_fails)
        cur_tier = new_tier
        ctx.ping(f"{'Base conflict' if base_conflict else 'Review failed'} — {project} #{n}",
                 (f"PR #{pr}: conflicts with its target; " if base_conflict else
                  f"PR #{pr}: the independent review found blocking issues; ") +
                 "the conductor starts a fix run on it",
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
        ctx.say(f"{project}#{n}: PR #{pr} — review failed, but every run slot is busy; "
                "the fix waits for the next tick")
        due = _stall_due(ctx, project, item, "fix")
        reasons = []
        if due:
            _, reasons = router.pick_for_project(
                cfg, led, pol, "fix", item["pin"], busy, size=size,
                min_tier=effective_min_tier, burst_lines=ctx.burst_lines, item=item)
            _, soft_reasons, _ = _stall_soft_candidate(
                ctx, project, item, "fix", item["pin"], busy, size,
                effective_min_tier)
            reasons = soft_reasons or reasons
        _fix_wait(ctx, project, item, key, "every run slot is busy",
                  required_tier=effective_min_tier)
        _stall_ping(ctx, project, item, "fix", reasons)
        return
    capacity = router.capacity_recovery(
        cfg, led, pol, "fix", item["pin"], busy, size=size,
        min_tier=effective_min_tier, burst_lines=ctx.burst_lines, item=item)
    source = _resume_source(ctx, project, item, head, key, busy, size, effective_min_tier)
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
            if not _stall_due(ctx, project, item, "fix"):
                _fix_wait(ctx, project, item, key, "no eligible route with capacity",
                          required_tier=effective_min_tier, capacity=capacity)
                return
        platform, reasons = router.pick_for_project(
            cfg, led, pol, "fix", item["pin"], busy, size=size,
            scorecard_rows=getattr(ctx, "scorecard_rows", None), burst_lines=ctx.burst_lines, min_tier=effective_min_tier,
            item=item)
        if not platform and _stall_due(ctx, project, item, "fix"):
            platform, reasons, stall_escalation = _stall_soft_candidate(
                ctx, project, item, "fix", item["pin"], busy, size, effective_min_tier)
    if not platform:
        ctx.say(f"{project}#{n}: PR #{pr} — review failed, no platform for a fix run — "
                f"{'; '.join(reasons)}")
        _fix_wait(ctx, project, item, key, "; ".join(reasons) or "no eligible route",
                  required_tier=effective_min_tier, capacity=capacity)
        _stall_ping(ctx, project, item, "fix", reasons)
        return
    resume_kw = ({"resume_from": source["id"], "resume_cycle": key} if source
                 else _quota_kwargs(
                     ctx, project, {**item, "branch": head}, "fix", platform))
    led.upsert_item(project, n, branch=head)
    conductor = led.lease(project, n)
    handoff_from = ((CONDUCTOR, conductor["epoch"])
                    if conductor and (conductor["holder"] == CONDUCTOR
                                      or conductor["holder"].endswith("/conductor")) else None)
    if design_plan:
        plan_text = _format_design_plan(design_plan)
        context = (
            "- a design pass produced this implementation plan for the blocking review issues; "
            f"execute every step, verify, commit locally, and end with STATUS: DONE; "
            f"the conductor pushes the branch:\n\n{plan_text}"
        )
    elif findings:
        context = ("- an independent review of this PR found blocking issues (posted as a PR "
                   f"comment already); address every one of them, verify, commit locally, "
                   f"and end with STATUS: DONE; the conductor pushes the branch:\n\n{findings}")
    else:
        context = ("- an independent review of this PR found blocking issues (see the PR "
                   "comments); address them, verify, commit locally, and end with STATUS: DONE; "
                   "the conductor pushes the branch")
    if previous_fix:
        context = (f"- the previous fix run (run {previous_fix['id']}) left no new commit on "
                   f"`{head}`. Commit your work locally; the conductor pushes the PR branch.\n" +
                   context)
    if base_conflict:
        context = findings
    if _ship().start(ctx, project, {**item, "branch": head}, "fix", platform,
             handoff_from=handoff_from, size=size, context=context, fix_reason="review",
             **({"explore": True} if explore else {}),
             **resume_kw):
        led.set_kv(f"reviewfix-status:{project}#{n}", None)
        before = {k: item[k] for k in ("attempts", "esc_tier", "esc_fails")}
        led.upsert_item(project, n, attempts=attempts)
        led.set_kv(f"{key}:charged", "1")
        _record_fix_charge(led, project, n, key, before)
        fix_run = led.last_run(project, n, roles=("fix",))
        if fix_run:
            trigger = "merge conflicts" if base_conflict else "review findings"
            led.set_kv(f"fix-trigger:{fix_run['id']}", trigger)
        if design_plan:
            design_key = f"design:{project}#{n}:{pr}:{sha}"
            rec = _kv_json(led, design_key)
            if rec:
                rec["consumed"] = True
                led.set_kv(design_key, json.dumps(rec))
            led.set_kv(f"design-consumed:{project}#{n}:{pr}:{sha}", "1")
            ctx.say(f"{project}#{n}: PR #{pr} — consumed design plan for fix run on head {sha[:8]}")
        if not base_conflict:
            run = led.last_run(project, n, roles=("fix",))
            verdict = _kv_json(led, f"review:{project}#{n}")
            led.set_kv(f"{key}:run", json.dumps({
                "run_id": run["id"] if run else None,
                "verdict": verdict}))
            review_run_id = verdict.get("run_id")
            if not review_run_id:
                last_rev = led.last_run(project, n, roles=("review",))
                if last_rev:
                    review_run_id = last_rev["id"]
            if run and review_run_id:
                fix_run_id = run["id"]
                reviewed_sha = verdict.get("sha") or sha
                existing = led.q(
                    "SELECT detail FROM events WHERE project=? AND number=? AND kind='review_fix_trigger'",
                    (project, n)
                )
                already_linked = False
                for erow in existing:
                    try:
                        d = json.loads(erow["detail"] or "{}")
                        if d.get("fix_run") == fix_run_id and d.get("review_run") == review_run_id:
                            already_linked = True
                            break
                    except (ValueError, TypeError):
                        pass
                if not already_linked:
                    led.event("review_fix_trigger", project, n, {
                        "version": 1,
                        "fix_run": fix_run_id,
                        "review_run": review_run_id,
                        "reviewed_sha": reviewed_sha,
                        "pr": pr,
                    })
        if stall_escalation:
            _stall_escalation_event(ctx, project, item, "fix", platform,
                                    *stall_escalation)
    else:
        _stall_ping(ctx, project, item, "fix", reasons)
