"""Independent review of clean zero-ahead DONE claims, without a PR."""

import json
import re

from . import config, host_pressure, issue_drafts, practices_audit, redact, router, runner, waits
from .ledger import CONDUCTOR


MAX_NO_CHANGE_REFUSALS = 2


def key(project, number):
    return f"no_change:{project}#{number}"


def read(led, project, number):
    return json.loads(led.get_kv(key(project, number)) or "{}")


def save(led, project, number, record):
    led.set_kv(key(project, number), json.dumps(record))


def begin(e):
    old = read(e.led, e.project, e.number)
    if old.get("claim_run") != e.run["id"]:
        save(e.led, e.project, e.number, {
            "mode": "claim", "claim_run": e.run["id"], "base_sha": e.no_work_base,
            "evidence": e.rest or "", "build_evidence": e.log.get("final") or e.log.get("last_text") or "",
            "human_checks": [], "phase": "waiting", "inconclusive": 0})
    e.set_state("verifying", "no-change DONE awaiting independent base review",
                summary=e.rest or e.item["title"])


PR_KINDS = {"pr_merged": "MERGED", "pr_closed": "CLOSED", "pr_open": "OPEN",
            "pr_metadata_moot": "MERGED"}


def _valid_check(c):
    """A GitHub-side criterion the conductor can actually verify: base CI or a PR's state."""
    if not isinstance(c, dict) or not isinstance(c.get("text"), str) or not c["text"].strip():
        return False
    if c.get("kind") == "base_ci":
        return True
    return (c.get("kind") in PR_KINDS and isinstance(c.get("pr"), int)
            and not isinstance(c["pr"], bool) and c["pr"] > 0)


def _verify_checks(gh, base, checks):
    """Return (failed, lines): the conductor's own read of each declared criterion."""
    failed, lines = False, []
    for c in checks:
        if c["kind"] == "base_ci":
            state, detail = _base_ci_state(gh, base)
            ok, fact = state == "success", f"base CI {state} — {detail}"
        else:
            state = (gh.pr_view(c["pr"]).get("state") or "").upper()
            ok, fact = state == PR_KINDS[c["kind"]], f"PR #{c['pr']} is {state}"
            if c["kind"] == "pr_metadata_moot" and ok:
                fact += "; description/body/comment requirement is moot after merge"
        failed = failed or not ok
        lines.append(f"Conductor-verified {'OK' if ok else 'FAILED'}: {c['text']} ({fact})")
    return failed, lines


def parse_payload(text):
    payload = json.loads(text or "")
    if not isinstance(payload, dict) or payload.get("mode") != "claim":
        raise ValueError("expected claim-mode JSON")
    for field in ("evidence", "human_checks"):
        values = payload.get(field)
        if (not isinstance(values, list)
                or any(not isinstance(v, str) or not v.strip() for v in values)):
            raise ValueError(f"invalid {field}")
    if not payload["evidence"]:
        raise ValueError("missing evidence")
    pending = payload.get("pending_practices_checks", [])
    if (not isinstance(pending, list) or any(
            not isinstance(c, str) or c not in config.PRACTICES_AUDIT_CHECKS for c in pending)):
        raise ValueError("invalid pending_practices_checks")
    conductor = payload.get("conductor_checks", [])
    if not isinstance(conductor, list) or any(not _valid_check(c) for c in conductor):
        raise ValueError("invalid conductor_checks")
    question = payload.get("owner_question")
    if question is not None and (not isinstance(question, str) or not question.strip()):
        raise ValueError("invalid owner_question")
    if "findings" in payload:
        from . import review
        findings = review.parse("pass", json.dumps({"findings": payload["findings"]}))
        if any("criterion" in f and (not isinstance(f["criterion"], str)
                                    or not f["criterion"].strip()) for f in findings):
            raise ValueError("invalid finding criterion")
        payload["findings"] = findings
    return payload


def _inconclusive(led, project, number, record, run):
    from .finalize import REVIEW_INCONCLUSIVE_CAP

    key = f"reviewinconclusive:{project}#{number}:{record['base_sha']}"
    seen = json.loads(led.get_kv(key) or "[]")
    if run and run["id"] not in [r.get("run_id") for r in seen]:
        seen.append({"run_id": run["id"], "platform": run["platform"]})
        led.set_kv(key, json.dumps(seen))
        record["inconclusive"] += 1
    elif not run:
        record["inconclusive"] += 1
    if record["inconclusive"] >= REVIEW_INCONCLUSIVE_CAP:
        led.set_kv(f"reviewescalate:{project}#{number}:{record['base_sha']}", "1")
    record["phase"] = "waiting"


def finish(e):
    """Called inside finalization's epoch-fenced transaction; no external writes."""
    record = read(e.led, e.project, e.number)
    if (record.get("run_id") != e.run["id"]
            or record.get("epoch") != e.run["epoch"]
            or record.get("phase") != "reviewing"):
        return
    try:
        if e.reason or e.verb not in ("REVIEW-PASS", "REVIEW-FAIL"):
            raise ValueError("no completed verdict")
        payload = parse_payload(e.rest)
    except (ValueError, TypeError):
        _inconclusive(e.led, e.project, e.number, record, e.run)
    else:
        findings = payload.get("findings", [])
        record.update(phase="verdict", verdict="pass" if e.verb == "REVIEW-PASS" else "fail",
                      review_evidence=payload["evidence"], human_checks=payload["human_checks"],
                      findings=findings,
                      pending_practices_checks=payload.get("pending_practices_checks", []),
                      conductor_checks=payload.get("conductor_checks", []),
                      owner_question=payload.get("owner_question"))
        if e.verb == "REVIEW-PASS" and findings:
            from . import review, sync
            raw = e.led.get_kv(sync.evidence_key(e.project, e.number, record["claim_run"]))
            entries = json.loads(raw).get("entries", []) if raw else []
            unmet = {sync._criterion_norm(entry["criterion"]) for entry in entries if not entry["met"]}
            fileable = [f for f in findings
                        if not f.get("criterion") or sync._criterion_norm(f["criterion"]) not in unmet]
            review.remember(e, {"sha": record["base_sha"]}, fileable)
    save(e.led, e.project, e.number, record)
    e.set_state("verifying", "no-change claim review awaiting conductor")


def _base_ci_state(gh, base):
    """(state, detail) of the checks on the configured base, read by the conductor."""
    rollup = gh.base_checks(base)
    if not rollup:
        return "none", "no checks reported on base"
    bad, pending = [], []
    for c in rollup:
        name = c.get("name") or c.get("context") or "check"
        status, concl, state = (c.get("status") or ""), (c.get("conclusion") or ""), (c.get("state") or "")
        if status and status != "COMPLETED" or state in ("PENDING", "EXPECTED"):
            pending.append(name)
        elif concl in ("FAILURE", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE", "ACTION_REQUIRED") \
                or state in ("FAILURE", "ERROR"):
            bad.append(name)
    if bad:
        return "failure", "failing: " + ", ".join(bad)
    if pending:
        return "pending", "pending: " + ", ".join(pending)
    return "success", f"{len(rollup)} checks passed"


def github_facts(gh, base):
    """GitHub-side facts the reviewer cannot read, verified by the conductor."""
    try:
        state, detail = _base_ci_state(gh, base)
    except Exception as exc:  # advisory for the reviewer; the verdict gate re-reads it
        return f"CI state on {base}: unavailable ({redact.redact(str(exc))})"
    return f"CI state on {base} (conductor-verified): {state} — {detail}"


def pr_facts(gh, text):
    """State and body of PRs the claim mentions, read by the conductor (best effort)."""
    out = []
    for num in list(dict.fromkeys(re.findall(r"#(\d{1,7})", text or "")))[:5]:
        try:
            view = gh.pr_view(int(num))
        except Exception:
            continue  # an issue number, or unreadable: nothing to assert
        out.append(f"PR #{num} (conductor-verified): state {view.get('state')}, "
                   f"mergedAt {view.get('mergedAt')}, body: {redact.redact((view.get('body') or '')[:1500])}")
    return out


def fetched_base(ctx, project):
    pol = ctx.policy(project)
    base = pol.get("base", "main")
    ref = f"refs/remotes/origin/{base}"
    runner.git(pol["path"], "fetch", "--quiet", "origin", f"+refs/heads/{base}:{ref}",
               env=config.run_env(ctx.cfg, config.gh_account_of(pol)))
    return runner.git(pol["path"], "rev-parse", "--verify", f"{ref}^{{commit}}")


def _owned(ctx, project, number, epoch):
    lease = ctx.led.lease(project, number)
    return bool(lease and lease["holder"] == CONDUCTOR and lease["epoch"] == epoch)


def advance(ctx, project, item):
    """Return true for claim mode so it can never fall through to PR shipping."""
    from . import review_gate, ship
    from .finalize import retry_or_fail, REVIEW_INCONCLUSIVE_CAP

    led, n = ctx.led, item["number"]
    record = read(led, project, n)
    if not record or item["pr"]:
        return False
    if ctx.dry_run:
        return True
    if record["phase"] in ("rejected", "manual", "owner", "done", "exhausted"):
        return True
    # The same rules as PR review: an active reviewer owns its lease until finalize.
    if any(r["project"] == project and r["number"] == n for r in led.active_runs()):
        return True
    if not ship._ship_lease(ctx, project, item):
        return True
    epoch = led.lease(project, n)["epoch"]
    sha = fetched_base(ctx, project)
    if not _owned(ctx, project, n, epoch):
        return True
    if sha != record["base_sha"]:
        record.update(base_sha=sha, phase="waiting", run_id=None, epoch=None, inconclusive=0)
        record.pop("verdict", None)
        save(led, project, n, record)
    if record["phase"] == "reviewing":
        # A launch interrupted before its receipt or an expired run is inconclusive.
        _inconclusive(led, project, n, record, led.run(record["run_id"]))
        save(led, project, n, record)
    if record["phase"] == "verdict" and record.get("owner_question"):
        from .finalize import OWNER_CATEGORIES, parse_needs_you_category
        category, text = parse_needs_you_category(record["owner_question"])
        if category in OWNER_CATEGORIES:
            record["owner_question"] = text
        else:       # not an owner decision (D52): evidence for the human check, not a park
            record["human_checks"] = record["human_checks"] + [text]
            record["owner_question"] = None
        save(led, project, n, record)
    if record["phase"] == "verdict":
        gh = ctx.gh(project)
        if record["verdict"] == "pass":
            try:
                body = gh.issue_body(n)
                checks = practices_audit.proposal_checks(project, body)
                pending = record.get("pending_practices_checks", [])
                if any(c not in checks for c in pending):
                    raise ValueError("deferred check lacks matching proposal marker")
                results = []
                for check in checks:
                    finding = practices_audit.verify_proposal(ctx, project, body, check, sha)
                    results.append(f"Practices {check}: {finding.state} at {sha}: {finding.reason}")
                    if finding.state == "gap":
                        record["verdict"] = "fail"
                    elif finding.state != "pass":
                        raise ValueError("; ".join(results))
                record["practices_evidence"] = results
            except Exception as exc:  # evidence collection is retryable, never approval
                if not _owned(ctx, project, n, epoch):
                    return True
                record.update(phase="waiting", inconclusive=record["inconclusive"] + 1,
                              practices_error=redact.redact(str(exc)))
                save(led, project, n, record)
                return True
            if not _owned(ctx, project, n, epoch):
                return True
            save(led, project, n, record)
        if record["verdict"] == "pass" and record.get("conductor_checks"):
            try:
                failed, lines = _verify_checks(gh, ctx.policy(project).get("base", "main"),
                                               record["conductor_checks"])
            except Exception as exc:  # unreadable evidence is retryable, never approval
                if not _owned(ctx, project, n, epoch):
                    return True
                record.update(phase="waiting", inconclusive=record["inconclusive"] + 1,
                              practices_error=redact.redact(str(exc)))
                save(led, project, n, record)
                return True
            if failed:
                record["verdict"] = "fail"
            record["practices_evidence"] = record.get("practices_evidence", []) + lines
            save(led, project, n, record)
        marker = f"<!-- mahler:no-change claim={record['claim_run']} review={record['run_id']} -->"
        if not any(marker in c["body"] for c in gh.issue_comments(n)):
            if not _owned(ctx, project, n, epoch):
                return True
            gh.comment(n, "<!-- mahler:agent -->\n" + marker
                       + f"\n**Independent no-change review: {record['verdict']}**\n\n"
                       + f"Configured base: `{sha}`.\n\n"
                       + "\n".join(f"- {e}" for e in record["review_evidence"] + record.get("practices_evidence", []))
                       + "\n\nNeeds a human to check:\n"
                       + ("\n".join(f"- {c}" for c in record["human_checks"]) or "None."))
        # Recheck after slow GitHub calls; never accept an observed base drift.
        if fetched_base(ctx, project) != sha or not _owned(ctx, project, n, epoch):
            return True
        if record["verdict"] == "fail":
            with led._tx():
                if not _owned(ctx, project, n, epoch):
                    return True
                pending = issue_drafts.unfiled(led, project, n)
                if pending:
                    # Decision 2350: a build cannot supply links that do not exist yet. Drop
                    # this verdict; the same claim is reviewed again once they do.
                    record["phase"] = "waiting"
                    for field in ("verdict", "run_id", "epoch", "practices_evidence"):
                        record.pop(field, None)
                    save(led, project, n, record)
                    waits.hold(led, project, n, "issue_drafts",
                               "no-change review failed while the conductor still has issue "
                               f"drafts to file ({', '.join(pending)})", resume="verifying")
                else:
                    record["phase"] = "rejected"
                    save(led, project, n, record)
                    retry_or_fail(ctx, project, n, led.item(project, n), "review_rejected",
                                  "review_rejected: no-change claim rejected: " + " | ".join(record["review_evidence"] + record.get("practices_evidence", [])),
                                  run=led.run(record["run_id"]))
            led.release(project, n, holder=CONDUCTOR)
        elif record.get("owner_question"):
            record["phase"] = "owner"
            with led._tx():
                if not _owned(ctx, project, n, epoch):
                    return True
                save(led, project, n, record)
                led.set_state(project, n, "needs_you", record["owner_question"],
                              question=record["owner_question"], options="[]")
            ctx.ping(f"Decision needed — {project} #{n}", record["owner_question"], project, n, card=True)
            led.release(project, n, holder=CONDUCTOR)
        else:
            if record.get("findings"):
                from . import review
                if not review.file_followups(ctx, project, item, claim_run_id=record["run_id"]):
                    return True
                if fetched_base(ctx, project) != sha or not _owned(ctx, project, n, epoch):
                    return True
            if gh.issue_state(n) != "CLOSED":
                if not _owned(ctx, project, n, epoch):
                    return True
                gh.close_issue(n)
            if gh.issue_state(n) == "CLOSED" and _owned(ctx, project, n, epoch):
                record["phase"] = "done"
                with led._tx():
                    if not _owned(ctx, project, n, epoch):
                        return True
                    save(led, project, n, record)
                    led.set_state(project, n, "done", "independently verified on configured base")
                led.release(project, n, holder=CONDUCTOR)
        return True
    if record["inconclusive"] > REVIEW_INCONCLUSIVE_CAP:
        record["phase"] = "exhausted"
        with led._tx():
            save(led, project, n, record)
            reason = ("Independent no-change reviews exhausted inconclusive attempts; "
                      "retrying later with another reviewer")
            waits.hold(led, project, n, "review_inconclusive", reason, resume="verifying",
                       wake={"sha": record["base_sha"]})
        led.release(project, n, holder=CONDUCTOR)
        return True
    active = led.active_runs()
    pin, size, exclude = ship._review_route(ctx, project, item, sha)
    busy = ship.busy_platforms(ctx.cfg, active)
    pol = ctx.policy(project)
    min_tier = 2 if led.get_kv(f"reviewescalate:{project}#{n}:{sha}") else 0
    capacity = router.capacity_recovery(ctx.cfg, led, pol, "review", pin, busy,
                                       size=size, burst_lines=ctx.burst_lines, exclude=exclude, min_tier=min_tier,
                                       item=item)
    full = len(active) >= host_pressure.effective_cap(ctx.cfg, led, ctx)
    platform, reasons = None, []
    if not full:
        platform, reasons = router.pick_for_project(
            ctx.cfg, led, pol, "review", pin, busy, size=size, exclude=exclude, min_tier=min_tier,
            scorecard_rows=getattr(ctx, "scorecard_rows", None), burst_lines=ctx.burst_lines,
            item=item)
    wait_key, ping_key = f"review-wait:{project}#{n}", f"review-pinged:{project}#{n}"
    if full or not capacity[0] or capacity[2] or not platform:
        detail = "every run slot is busy" if full else (
            "; ".join(reasons) or "no eligible platform for review")
        review_gate._capacity_wait(ctx, project, item, wait_key, sha, detail, "review",
                                   (capacity[0], None, None) if full else capacity, min_tier)
        if not full:
            review_gate._review_wait_followup(ctx, project, item, wait_key, ping_key, pol, pin, busy,
                                              size, min_tier, exclude, sha, None, reasons)
        return True
    if platform:
        gh = ctx.gh(project)
        record["github_facts"] = "\n".join(
            [github_facts(gh, pol.get("base", "main"))]
            + pr_facts(gh, (record.get("evidence") or "") + " " + (record.get("build_evidence") or "")))
        save(led, project, n, record)
        if ship.start(ctx, project, {**item, "claim_base_sha": sha}, "review", platform,
                      handoff_from=(CONDUCTOR, epoch), size=size):
            led.set_kv(wait_key, "")
            led.set_kv(ping_key, "")
    return True


def recover_legacy(ctx, project):
    """Recover eligible parked no-change claims; never interpret legacy prose."""
    if ctx.dry_run:
        return
    led = ctx.led
    for item in led.items(project, ["parked"]):
        n = item["number"]
        record = read(led, project, n)
        if item["pr"] or record.get("phase") != "manual" or record.get("verdict") != "pass":
            continue
        if any(r["project"] == project and r["number"] == n for r in led.active_runs()):
            continue
        lease = led.lease(project, n)
        if lease and lease["holder"] != CONDUCTOR:
            continue
        lease, _ = led.claim(project, n, CONDUCTOR, "auto",
                             ctx.policy(project)["auto_lease_minutes"], capacity=False)
        if not lease:
            continue
        sha = fetched_base(ctx, project)
        with led._tx():
            if not _owned(ctx, project, n, lease["epoch"]):
                continue
            record["legacy_evidence"] = {k: record.get(k) for k in
                                         ("review_evidence", "human_checks", "base_sha")}
            record.update(phase="waiting", base_sha=sha, run_id=None, epoch=None,
                          inconclusive=0, human_checks=[], pending_practices_checks=[],
                          owner_question=None)
            record.pop("verdict", None)
            save(led, project, n, record)
            led.set_state(project, n, "verifying", "legacy no-change claim requires fresh review")
    _recover_rejected_parent_verify(ctx, project)


def _recover_rejected_parent_verify(ctx, project):
    """Resume a parked parent-verification item once after its base advances."""
    from . import sync

    led = ctx.led
    for item in led.items(project, ["parked"]):
        n = item["number"]
        record = read(led, project, n)
        marker = f"no_change_recovered:{project}#{n}"
        if (item["pr"] or sync.parent_verify_parent(item) is None
                or record.get("phase") != "rejected"
                or len(record.get("refusals") or []) < MAX_NO_CHANGE_REFUSALS
                or not record.get("base_sha") or led.get_kv(marker)):
            continue
        if any(run["number"] == n for run in led.active_runs(project)):
            continue
        lease = led.lease(project, n)
        if lease and lease["holder"] != CONDUCTOR:
            continue

        base_sha = fetched_base(ctx, project)
        if base_sha == record["base_sha"]:
            continue
        lease, _ = led.claim(project, n, CONDUCTOR, "auto",
                             ctx.policy(project)["auto_lease_minutes"], capacity=False)
        if not lease:
            continue
        with led._tx():
            if not _owned(ctx, project, n, lease["epoch"]):
                continue
            current = led.item(project, n)
            current_record = read(led, project, n)
            if (not current or current["state"] != "parked" or current["pr"]
                    or sync.parent_verify_parent(current) is None
                    or current_record.get("phase") != "rejected"
                    or current_record.get("base_sha") == base_sha
                    or len(current_record.get("refusals") or []) < MAX_NO_CHANGE_REFUSALS
                    or led.get_kv(marker)
                    or any(run["number"] == n for run in led.active_runs(project))):
                continue
            sync._require_parent_evidence_review(
                led, project, n, current_record.get("claim_run"))
            led.set_kv(key(project, n), None)
            led.set_kv(marker, "1")
            sync.resume_item(led, project, n,
                             "base moved after rejected parent-verification claim")
