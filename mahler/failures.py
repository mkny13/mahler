"""Durable, per-attempt diagnostics for terminal failures (mahler#612)."""

import json
import os
import re

from .gh import GHError
from .ledger import iso, row_get
from .redact import redact


def log_tail(path):
    if not path:
        return ""
    try:
        with open(path, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 16384))
            text = stream.read().decode("utf-8", errors="replace")
        if size > 16384:
            text = text.partition("\n")[2]
        return "\n".join(text.splitlines()[-30:])
    except OSError:
        return ""


def failure_class(reason):
    text = (reason or "").lower()
    for words, kind in (("verify", "verify_failed"), ("ci", "ci_failed"),
                        ("review", "review_rejected"), ("closed without merging", "pr_closed"),
                        ("setup", "setup_failed"), ("hung", "hung"),
                        ("timeout", "timeout"), ("silent", "silent"),
                        ("exit", "crashed"), ("no status", "silent"),
                        ("crashed", "crashed"), ("blocked", "blocked"),
                        ("yielded", "yielded"), ("push", "push_failed"),
                        ("dependency", "dependency")):
        if re.search(r"\b" + re.escape(words) + r"(?:\b|_)", text):
            return kind
    return "unknown"


def _marker_from(body):
    return next((line for line in body.splitlines()
                 if line.startswith("<!-- mahler:failed ") and line.endswith(" -->")), "")


def _already_delivered(ctx, project, number, marker):
    if not marker:
        ctx.say(f"{project}#{number}: couldn't reconcile failure comment — marker missing")
        return None
    try:
        comments = ctx.gh(project).issue_comments(number)
    except GHError as err:
        ctx.say(f"{project}#{number}: couldn't reconcile failure comment — {err}")
        return None
    return any(marker in ((comment.get("body") or "") if isinstance(comment, dict) else comment)
               for comment in comments)


def _retry_pending(ctx, project, number, key, pending):
    """Deliver a saved diagnostic even if the item's state or attempt has changed."""
    payload = json.loads(pending)
    body = payload["body"]
    marker = payload.get("marker") or _marker_from(body)
    delivered = _already_delivered(ctx, project, number, marker)
    if delivered is None:
        return
    if not delivered:
        try:
            ctx.gh(project).comment(number, body)
        except GHError as err:
            ctx.say(f"{project}#{number}: couldn't post failure comment — {err}")
            return
    ctx.led.set_kv(key, "sent")


def report(ctx, project, number, reason=None, *, run=None, output=None, branch=None):
    """Persist the diagnostic before posting; failed deliveries retry on ticks."""
    if ctx.dry_run:
        return
    led = ctx.led
    item = led.item(project, number)
    run = dict(run or led.last_run(project, number) or {})
    attempt = item["attempts"]
    latest = led.last_run(project, number)
    identity = latest["id"] if latest else run.get("id", 0)
    key = (f"failed_comment:{project}#{number}:{attempt}:"
           f"{identity}:{row_get(item, 'setup_fails', 0)}")
    cycle = led.get_kv(f"attempt_cycle:{project}#{number}")
    if cycle:
        key += f":cycle={cycle}"
    if led.get_kv(key) == "sent":
        return
    pending = led.get_kv(key)
    if pending:
        _retry_pending(ctx, project, number, key, pending)
        return
    else:
        if not reason:
            event = led.q1("SELECT detail FROM events WHERE project=? AND number=? "
                           "AND kind='state' ORDER BY id DESC LIMIT 1", (project, number))
            reason = event["detail"] if event else run.get("stop_reason") or run.get("outcome")
        kind = failure_class(reason)
        if kind == "unknown":
            reason = run.get("stop_reason") or run.get("outcome") or reason
            kind = failure_class(reason)
        platform = run.get("platform") or "not recorded"
        conf = ctx.cfg.get("platforms", {}).get(platform, {})
        model = (run.get("model") or conf.get(f"{run.get('role', 'build')}_model")
                 or conf.get("model") or "not recorded")
        branch = branch or item["branch"] or run.get("branch")
        if output is None and kind == "ci_failed" and branch:
            try:
                _, output = ctx.gh(project).failed_run_log(branch, tail=30)
            except GHError as err:
                output = f"CI output unavailable: {err}"
        if output is None and kind == "review_rejected":
            review = json.loads(led.get_kv(f"review:{project}#{number}") or "{}")
            output = review.get("findings")
        if output is None and kind == "setup_failed" and run.get("log_path"):
            output = log_tail(os.path.join(os.path.dirname(run["log_path"]), "setup.log"))
        if output is None and kind == "verify_failed" and run.get("log_path"):
            output = log_tail(os.path.join(os.path.dirname(run["log_path"]), "verify.log"))
        if output is None:
            output = log_tail(run.get("log_path"))
        tail = "\n".join((output or "reason not recorded — output unavailable").splitlines()[-30:])[-16384:]
        limit = ctx.policy(project)["max_attempts"]
        budget = (f"attempt {attempt} of {limit}" if attempt <= limit else
                  f"attempt budget exhausted ({attempt} attempts; limit {limit})")
        cycle_marker = f" cycle={cycle}" if cycle else ""
        body = (f"<!-- mahler:agent -->\n"
                f"<!-- mahler:failed attempt={attempt} run={run.get('id', 0)} class={kind}{cycle_marker} -->\n"
                f"**Run failed** — {platform} / {model}; {budget}.\n\n"
                f"Failure class: `{kind}`. {reason or 'reason not recorded'}\n\n"
                + (f"Consecutive setup failures: {item['setup_fails']}.\n\n"
                   if kind == "setup_failed" else "")
                +
                f"Resume from: {branch or 'none recorded (no saved branch or snapshot)'}.\n\n"
                "Comment `/mahler go` to retry once the cause is fixed.\n\n"
                "Last output (up to 30 lines):\n\n" +
                "\n".join("> " + line for line in tail.splitlines()))
        body = redact(body)
        led.set_kv(key, json.dumps({"body": body, "marker": _marker_from(body)}))
    try:
        ctx.gh(project).comment(number, body)
    except GHError as err:
        ctx.say(f"{project}#{number}: couldn't post failure comment — {err}")
        return
    led.set_kv(key, "sent")


def backfill(ctx, projects):
    """Once per failed attempt, including historical items with no surviving run."""
    if ctx.dry_run:
        return
    for project in projects:
        name = project["name"]
        prefix = f"failed_comment:{name}#"
        pending = ctx.led.q(
            "SELECT key,value FROM kv WHERE substr(key, 1, ?)=? "
            "AND value IS NOT NULL AND value != 'sent' ORDER BY key",
            (len(prefix), prefix))
        for saved in pending:
            try:
                number = int(saved["key"][len(prefix):].split(":", 1)[0])
                _retry_pending(ctx, name, number, saved["key"], saved["value"])
            except Exception as err:
                ctx.say(f"{name}: failure delivery backfill failed — {err}")
        for item in ctx.led.items(name, states=("failed", "needs_you")):
            try:
                if (item["state"] == "failed" or
                        item["attempts"] >= ctx.policy(name)["max_attempts"] or
                        row_get(item, "setup_fails", 0) >= 2):
                    report(ctx, name, item["number"])
            except Exception as err:
                ctx.say(f"{name}#{item['number']}: failure backfill failed — {err}")


def workflow_key(project, workflow, failure_code="actions_failed"):
    identity = workflow.get("workflow_id") or workflow["name"]
    return f"open-post-merge-bug:{project}:workflow:{identity}:{failure_code}"


def tracks_workflow(item, workflow, branch):
    """Match only explicit evidence that Mahler recorded this workflow."""
    text = "\n".join(str(row_get(item, k, "") or "")
                     for k in ("title", "issue_body", "question"))
    url = workflow.get("html_url")
    if url and url in text:
        return True
    run_id = workflow.get("id")
    if run_id is not None and re.search(r"(?<!\d)" + re.escape(str(run_id)) + r"(?!\d)",
                                        text):
        return True
    identity = workflow.get("workflow_id") or workflow.get("name")
    return bool(identity and "<!-- mahler:post-merge-failure " in text
                and re.search(r"\bworkflow=" + re.escape(str(identity)) + r"\b", text))


def report_post_merge(ctx, project, number, merge_sha, phase, failure_code, *,
                      pr=None, output=None, policy=None, workflow=None, branch="main"):
    """File a linked p1 bug and send durable notification for post-merge failure."""
    if ctx.dry_run:
        return None
    policy = policy or (ctx.policy(project) if hasattr(ctx, "policy") else {})
    if pr is None:
        uat = ctx.led.uat(project, number)
        pr = (row_get(uat, "pr") if uat else None) or (row_get(ctx.led.item(project, number), "pr") if ctx.led.item(project, number) else None)
        if not pr:
            ev = ctx.led.q1("SELECT detail FROM events WHERE project=? AND number=? AND kind='shipped' ORDER BY id DESC LIMIT 1", (project, number))
            if ev:
                try:
                    pr = json.loads(ev["detail"]).get("pr")
                except (json.JSONDecodeError, AttributeError):
                    pass
        if not pr and hasattr(ctx.gh(project), "pr_for_commit"):
            pr = ctx.gh(project).pr_for_commit(merge_sha)

    bug_key = f"post-merge-bug:{project}:{number}:{merge_sha}"
    marker = f"<!-- mahler:post-merge-failure project={project} number={number} sha={merge_sha} -->"
    if workflow:
        identity = str(workflow.get("workflow_id") or workflow["name"])
        suffix = ":workflow:" + identity
        bug_key += suffix
        marker = marker.removesuffix(" -->") + f" workflow={identity} -->"
    bug = None
    saved = ctx.led.get_kv(bug_key)
    if saved:
        try:
            bug = int(saved)
        except (ValueError, TypeError):
            pass
    if bug is None:
        existing = ctx.gh(project).issue_by_marker(marker)
        if existing:
            try:
                bug = int(str(existing).rstrip("/").rsplit("/", 1)[-1])
            except (ValueError, TypeError):
                bug = None
            if bug is not None:
                ctx.led.set_kv(bug_key, str(bug))

    check = ctx.led.post_merge_check(project, number, merge_sha)
    diagnostic = row_get(check, "summary", "") if check else (redact(output or "")[:16384])
    title = f"Post-merge {phase} fail: {project}#{number}"
    labels = ["type:bug", "p1"]
    if policy.get("scope") == "label":
        labels.append(policy["scope_label"])

    legacy_open_key = f"open-post-merge-bug:{project}:{phase}:{failure_code}"
    open_key = legacy_open_key
    if workflow:
        open_key = workflow_key(project, workflow, failure_code)
    repeated = False
    migrated_legacy_key = False
    if bug is None:
        candidate = ctx.led.get_kv(open_key)
        if candidate and ctx.gh(project).issue_state(int(candidate)) != "OPEN":
            candidate = None
        if not candidate and workflow:
            candidate = ctx.led.get_kv(legacy_open_key)
            if candidate and ctx.gh(project).issue_state(int(candidate)) == "OPEN":
                migrated_legacy_key = True
            else:
                candidate = None
        if not candidate:
            for item in ctx.led.items(project):
                body = row_get(item, "issue_body", "") or ""
                matches = (tracks_workflow(item, workflow, branch) if workflow else
                           "<!-- mahler:post-merge-failure" in body
                           and f"- **Failed phase:** `{phase}`" in body
                           and f"- **Failure code:** `{failure_code}`" in body)
                if matches and ctx.gh(project).issue_state(item["number"]) == "OPEN":
                    candidate = str(item["number"])
                    break
        # Lookup failures propagate: uncertainty must never create a duplicate.
        if candidate and ctx.gh(project).issue_state(int(candidate)) == "OPEN":
            bug = int(candidate)
            repeated = True

    if bug is None or repeated:
        if output is not None:
            tail = "\n".join(output.splitlines()[-30:])[-16384:]
        else:
            from . import post_merge
            log_path = post_merge._directory({"project": project, "number": number, "merge_sha": merge_sha, "phase": phase}) / "output.log"
            tail = log_tail(str(log_path)) if log_path.exists() else ""
        lines = [
            "<!-- mahler:agent -->",
            marker,
            f"**Post-merge {phase} check failed** for #{number} ({project}#{number}).",
            "",
            f"- **Source issue:** #{number}",
            f"- **Pull request:** PR #{pr}" if pr else "- **Pull request:** none",
            f"- **Merge SHA:** `{merge_sha}`",
            f"- **Failed phase:** `{phase}`",
            f"- **Failure code:** `{failure_code}`",
        ]
        if workflow:
            lines.append(f"- **Workflow:** {workflow['name']} on {branch}")
        if diagnostic:
            lines.append(f"- **Diagnostic:** {diagnostic}")
        if tail:
            lines += [
                "",
                "Last output (up to 30 lines):",
                "",
                "\n".join("> " + line for line in tail.splitlines())
            ]
        body = redact("\n".join(lines))
        if repeated:
            # Recover a comment accepted by GitHub before the local checkpoint.
            if not any(marker in c.get("body", "")
                       for c in ctx.gh(project).issue_comments(bug)):
                ctx.gh(project).comment_create(bug, body)
        else:
            url = ctx.gh(project).create_issue(title, body, labels)
            bug = int(str(url).rstrip("/").rsplit("/", 1)[-1])
            ctx.led.upsert_item(project, bug, title=title, issue_body=body,
                                priority=1, labels=json.dumps(labels))
        ctx.led.set_kv(bug_key, str(bug))

    # Replaying an old exact-check report must not replace a newer open bug.
    if not saved or not ctx.led.get_kv(open_key):
        ctx.led.set_kv(open_key, str(bug))
    if migrated_legacy_key:
        ctx.led.set_kv(legacy_open_key, "")
    ctx.led.set_kv(f"is-post-merge-bug:{project}:{bug}", "1")
    if ctx.led.item(project, bug) is None:
        ctx.led.upsert_item(project, bug, title=title, priority=1, labels=json.dumps(labels))
    _post_merge_streak(ctx, project, number, merge_sha, phase, failure_code, bug, pr, diagnostic)

    ping_key = f"post-merge-ping:{project}:{number}:{merge_sha}"
    if workflow:
        ping_key += suffix
    if not repeated and not ctx.led.get_kv(ping_key):
        from . import notify
        click = ctx.url(project, bug) if hasattr(ctx, "url") else None
        ping_title = f"Post-merge {phase} failed: {project}#{number}"
        ping_msg = f"Check failed ({failure_code}) on {merge_sha[:10]}. Bug: #{bug}."
        notify.send(ctx.cfg, ping_title, ping_msg, click=click, priority="high")
    ctx.led.set_kv(ping_key, "sent")

    return bug


def _post_merge_streak(ctx, project, number, sha, phase, code, bug, pr, diagnostic=""):
    """Count each failed check once, including remediation retries after restart."""
    counted = f"post-merge-counted:{project}:{number}:{sha}"
    key = f"post-merge-consecutive:{project}"
    pause = f"post_merge_paused:{project}"
    alert_key = f"post_merge_pause_alert:{project}"
    alert = False
    with ctx.led._tx():
        if ctx.led.get_kv(counted):
            return
        previous = json.loads(ctx.led.get_kv(key, "{}"))
        count = (previous.get("count", 0) + 1
                 if (previous.get("phase"), previous.get("failure_code")) == (phase, code)
                 else 1)
        ctx.led.set_kv(key, json.dumps({"count": count, "phase": phase, "failure_code": code}))
        ctx.led.set_kv(counted, "1")
        ctx.led.event("post_merge_failed", project, number,
                      {"merge_sha": sha, "bug": bug, "phase": phase,
                       "failure_code": code, "pr": pr, "diagnostic": redact(diagnostic)})
        if count >= 3 and ctx.led.get_kv(pause) != "1":
            ctx.led.set_kv(pause, "1")
            ctx.led.set_kv(f"post_merge_paused_at:{project}", iso(ctx.led.now()))
            ctx.led.event("post_merge_paused", project, number,
                          {"phase": phase, "failure_code": code, "count": count, "bug": bug})
            ctx.led.set_kv(alert_key, json.dumps({
                "status": "pending", "count": count, "phase": phase,
                "failure_code": code, "bug": bug,
            }))
            alert = True
    if alert:
        deliver_post_merge_pause_alert(ctx, project)


def deliver_post_merge_pause_alert(ctx, project):
    """Retry a failed pause notification on later ticks until ntfy accepts it."""
    from .post_merge import pause_diagnostic
    from . import notify
    request = pause_diagnostic(ctx.led, project).get("permission_request")
    delivered_key = f"post_merge_permission_delivered:{project}"
    if request:
        if ctx.led.get_kv(delivered_key):
            return False
        sent = notify.send(ctx.cfg, f"Post-merge deployment access denied: {project}",
                           request, priority="high")
        if sent:
            with ctx.led._tx():
                ctx.led.set_kv(delivered_key, "1")
                ctx.led.event("post_merge_permission_delivered", project,
                              detail={"permission": "Deployments: Read-only"})
        return sent
    alert_key = f"post_merge_pause_alert:{project}"
    raw = ctx.led.get_kv(alert_key)
    if not raw:
        return False
    alert = json.loads(raw)
    if alert.get("status") != "pending":
        return False

    from . import notify
    bug = alert["bug"]
    click = ctx.url(project, bug) if hasattr(ctx, "url") else None
    sent = notify.send(
        ctx.cfg, f"Post-merge checks paused: {project}",
        f"{alert['count']} consecutive {alert['phase']} failures "
        f"({alert['failure_code']}). Bug: #{bug}.",
        click=click, priority="high")
    if sent:
        alert["status"] = "sent"
        ctx.led.set_kv(alert_key, json.dumps(alert))
    return sent
