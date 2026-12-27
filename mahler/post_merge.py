"""Detached, exact-merge deploy/live/smoke checks (D11).

Commands receive MAHLER_PROJECT, MAHLER_ISSUE, MAHLER_MERGE_SHA,
MAHLER_TAG (the full SHA when no release tag is known), MAHLER_ARTIFACT_REF,
MAHLER_ENVIRONMENT and MAHLER_POST_MERGE_PHASE. Values are environment data,
never shell interpolation. The project gh_account selects the deployment login.
Live stdout is JSON: {"sha": "<full merge SHA>", "tag": "<supplied tag>"}.
The live command may wait for readiness; it must resolve a tag to the exact SHA.
Smoke stdout is the #617 report, with one Tag: and one Smoke: PASS/FAIL line.
Commands must target the supplied identity, not the checkout's moving HEAD.
GUI commands must themselves use `mahler desktop run -- ...` (D40).

A private, exclusively created phase directory is the durable launch intent.
A crash in the launch gap fails at the original deadline instead of relaunching.
The detached worker bounds runtime, discards stderr and publishes its result
atomically. Only a minimal sanitized PASS report is retained for D10; no raw
command output, environment or commands are persisted by this module.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import uuid
from datetime import timedelta

MAX_OUTPUT = 65536


def _read(path):
    with open(path, encoding="utf-8") as stream:
        value = stream.read(MAX_OUTPUT + 1)
    if len(value) > MAX_OUTPUT:
        raise ValueError("oversize result")
    return value


def _identity(row):
    return {k: row[k] for k in ("project", "number", "merge_sha", "phase", "tag")}


def _directory(row):
    from . import config
    key = json.dumps([row["project"], row["number"], row["merge_sha"]])
    return Path(config.STATE) / "post-merge" / hashlib.sha256(key.encode()).hexdigest() / row["phase"]


def _change(ctx, row, **values):
    changed = ctx.led.update_post_merge_check(
        row["project"], row["number"], row["merge_sha"],
        expected_phase=row["phase"], phase=values.pop("phase", row["phase"]), **values)
    if changed and values.get("status") == "PASS":
        ctx.led.set_kv(f"post-merge-consecutive:{row['project']}", json.dumps({"count": 0}))
    return changed


def _remediate(ctx, row, policy):
    project, number, sha = row["project"], row["number"], row["merge_sha"]
    rem_key = f"post-merge-remediation:{project}:{number}:{sha}"
    if ctx.led.get_kv(rem_key):
        return
    from .ledger import row_get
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
        pr = ctx.gh(project).pr_for_commit(sha)

    from . import failures
    failures.report_post_merge(ctx, project, number, sha, row["phase"],
                               row_get(row, "failure_code", ""), pr=pr, policy=policy)

    if policy.get("post_merge", {}).get("auto_revert", False) and pr:
        from .console.revert import revert
        revert(ctx, project, number, pr, source="post_merge", recover=True)

    ctx.led.set_kv(rem_key, "done")


RECOVERY_WINDOW_SECONDS = 2 * 3600
WORKFLOW_FALLBACK_LIMIT = 20


def _recoverable(policy, row):
    from .ledger import is_self_update_blocker
    return (policy.get("post_merge", {}).get("live_strategy") == "mahler"
            and not is_self_update_blocker(row)
            and (row["phase"] == "live"
                 or (row["phase"] == "smoke"
                     and row["failure_code"] in ("timeout", "awaiting_self_update"))))


def _hold_remediation(ctx, row, policy):
    """Mahler self-host failures may self-heal; file only once the window is spent."""
    if not _recoverable(policy, row):
        return False
    key = f"post-merge-live-reopened:{row['project']}:{row['number']}:{row['merge_sha']}"
    if ctx.led.get_kv(key):
        return False
    from .ledger import parse
    finished = row["finished_at"] if "finished_at" in row.keys() else None
    if not finished:
        return True
    return ctx.led.now() < parse(finished) + timedelta(seconds=RECOVERY_WINDOW_SECONDS)


def _close_resolved_bug(ctx, row):
    """A FAIL that later reached PASS must not leave its filed bug for builders."""
    project, number, sha = row["project"], row["number"], row["merge_sha"]
    bug_key = f"post-merge-bug:{project}:{number}:{sha}"
    done_key = f"post-merge-bug-closed:{project}:{number}:{sha}"
    saved = ctx.led.get_kv(bug_key)
    if not saved or ctx.led.get_kv(done_key):
        return
    try:
        bug = int(saved)
    except (ValueError, TypeError):
        return
    active = ctx.led.q1(
        "SELECT 1 FROM post_merge_checks c JOIN kv k ON "
        "k.key = 'post-merge-bug:' || c.project || ':' || c.number || ':' || c.merge_sha "
        "WHERE c.project=? AND k.value=? AND c.status IN ('FAIL','pending') LIMIT 1",
        (project, saved))
    if active:
        return
    gh = ctx.gh(project)
    if gh.issue_state(bug) == "OPEN":
        evidence = row["evidence_ref"] or "n/a"
        gh.close_issue(bug, comment=(
            "<!-- mahler:agent -->\n"
            f"Closing: the post-merge check for {project}#{number} (merge `{sha}`) later "
            f"reached PASS, so this failure self-healed.\n"
            f"Evidence: {row['summary'] or 'PASS'} (evidence: {evidence})"))
    ctx.led.release(project, bug, to_state=None, why="post-merge check later passed")
    item = ctx.led.item(project, bug)
    if item and item["state"] not in ("done", "shipped"):
        ctx.led.set_state(project, bug, "done", why="post-merge check later passed")
    ctx.led.set_kv(done_key, "done")


def _fail(ctx, row, code, policy=None):
    _change(ctx, row, status="FAIL", failure_code=code,
            summary=f"Post-merge {row['phase']}: {code}"
                    + (f" ({row['summary']})" if row["summary"] and (row["phase"] == "live" or code == "awaiting_self_update" or code.startswith("self_update_"))
                    else ""))
    policy = policy or (ctx.policy(row["project"]) if hasattr(ctx, "policy") else None)
    if policy:
        try:
            updated = ctx.led.post_merge_check(row["project"], row["number"], row["merge_sha"])
            if _hold_remediation(ctx, updated or {**row, "status": "FAIL", "failure_code": code,
                                                  "finished_at": None}, policy):
                return
            _remediate(ctx, updated or {**row, "status": "FAIL", "failure_code": code}, policy)
        except Exception:
            ctx.say(f"{row['project']}#{row['number']}: post-merge failure remediation unavailable")


def register(ctx, project, number, view):
    """Only confirmed merge metadata can create an execution identity."""
    from .ship import pr_merged
    if ctx.dry_run or not pr_merged(view):
        return
    try:
        from .ledger import row_get
        _register_workflows(ctx, project, number, view)
        item = ctx.led.item(project, number)
        if (ctx.led.get_kv(f"is-post-merge-bug:{project}:{number}") == "1"
                or (item and ("<!-- mahler:post-merge-failure" in (row_get(item, "issue_body", "") or "")
                              or re.match(r"^Post-merge .+ fail:", row_get(item, "title", "") or "")))):
            return
        sha = (view.get("mergeCommit") or {}).get("oid") or ""
        ctx.led.create_post_merge_check(project, number, sha, ctx.policy(project), tag=sha)
    except Exception:
        ctx.say(f"{project}#{number}: post-merge registration unavailable")



def _register_workflows(ctx, project, number, view):
    from .ledger import iso
    sha = (view.get("mergeCommit") or {}).get("oid") or ""
    if not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
        return
    key = f"workflow-watch:{project}:{number}:{sha}"
    if not ctx.led.get_kv(key):
        ctx.led.set_kv(key, json.dumps({
            "number": number, "sha": sha, "base": view.get("baseRefName"),
            "since": view.get("mergedAt") or iso(ctx.led.now()),
        }))


# A merge older than this whose runs are all finished (or absent) is re-read at
# most this often; a new or still-running one is read every tick.
WORKFLOW_RECHECK = timedelta(minutes=30)


def _watch_workflows(ctx, name, policy):
    """Observe Actions independently of opt-in deploy/live/smoke commands."""
    from . import failures
    from .ledger import iso, parse
    # Recover shipments whose process stopped before register(), including those
    # that already completed their separate automated-evidence journey.
    for uat in ctx.led.q("SELECT * FROM uat WHERE project=?", (name,)):
        _register_workflows(ctx, name, uat["number"], {
            "mergeCommit": {"oid": uat["sha"]}, "mergedAt": uat["shipped_at"]})
    prefix = f"workflow-watch:{name}:"
    live = []
    for watch in ctx.led.q("SELECT key,value FROM kv WHERE substr(key,1,?)=?",
                           (len(prefix), prefix)):
        try:
            row = json.loads(watch["value"])
            if not row.get("done") and ctx.led.now() < parse(row["since"]) + timedelta(days=14):
                live.append((watch["key"], row))
        except Exception:
            ctx.say(f"{name}: post-merge workflow observation unavailable")
    live.sort(key=lambda w: w[1].get("checked", ""))     # longest unread first
    if not live:
        return
    gh = ctx.gh(name)
    runs_by_sha = {}
    try:
        branch = gh.default_branch_settings()["default_branch"]
        for run in gh.workflow_runs_for_branch(branch):
            sha = run.get("head_sha")
            if sha:
                runs_by_sha.setdefault(sha, []).append(run)
    except Exception:
        ctx.say(f"{name}: post-merge workflow observation unavailable")
        return

    observed = {}
    complete = True
    fallback_count = 0
    retire = []
    settled = []
    for key, row in live:
        try:
            fallback = False
            if row.get("base") and row["base"] != branch:
                continue
            if row["sha"] in runs_by_sha:
                runs = runs_by_sha[row["sha"]]
            elif (row.get("checked")
                    and ctx.led.now() < parse(row["checked"]) + WORKFLOW_RECHECK):
                # Not re-read: its failures still outrank older successes.
                for identity, run_id, attempt in row.get("failed", ()):
                    order = (run_id, attempt)
                    if identity not in observed or order > observed[identity][0]:
                        observed[identity] = (order, None, row)
                continue
            elif fallback_count < WORKFLOW_FALLBACK_LIMIT:
                fallback_count += 1
                runs = gh.workflow_runs_for_commit(row["sha"])
                fallback = True
            else:
                # Budget deferral is not an observation error: successfully
                # fetched runs can still recover incidents and retire watches.
                continue
            latest = {}
            for run in runs:
                if (run.get("head_sha") != row["sha"] or run.get("head_branch") != branch
                        or run.get("event") != "push"):
                    continue
                identity = run.get("workflow_id") or run.get("name")
                order = (int(run["id"]), int(run.get("run_attempt") or 1))
                if identity not in latest or order > latest[identity][0]:
                    latest[identity] = (order, run)
            for identity, (order, run) in latest.items():
                if identity not in observed or order > observed[identity][0]:
                    observed[identity] = (order, run, row)
            if latest and all(
                    run.get("status") == "completed"
                    and run.get("conclusion") not in {"failure", "timed_out", "startup_failure"}
                    for _, run in latest.values()):
                retire.append((key, row))
            elif (fallback and all(run.get("status") == "completed" for _, run in latest.values())
                    and ctx.led.now() >= parse(row["since"]) + WORKFLOW_RECHECK):
                settled.append((key, {**row, "checked": iso(ctx.led.now()), "failed": [
                    [identity, *order] for identity, (order, run) in latest.items()
                    if run.get("conclusion") != "success"]}))
        except Exception:
            complete = False
            ctx.say(f"{name}: post-merge workflow observation unavailable")
    for _, run, row in observed.values():
        try:
            if run is None or run.get("status") != "completed":
                continue
            if run.get("conclusion") in {"failure", "timed_out", "startup_failure"}:
                if _refused_for_billing(ctx, name, gh, run):
                    continue
                output = f"{run.get('name')}: {run['conclusion']} — {run.get('html_url', '')}"
                failures.report_post_merge(ctx, name, row["number"], row["sha"],
                                           "workflow", "actions_failed", output=output,
                                           policy=policy, workflow=run, branch=branch)
            elif complete and run.get("conclusion") == "success":
                _recover_workflow(ctx, name, branch, run)
        except Exception:
            complete = False
            ctx.say(f"{name}: post-merge workflow observation unavailable")
    if complete:
        for key, row in settled:
            ctx.led.set_kv(key, json.dumps(row))
        for key, row in retire:
            row["done"] = True
            ctx.led.set_kv(key, json.dumps(row))


def _refused_for_billing(ctx, name, gh, run):
    """True when GitHub never started this failed run for billing reasons: nothing in
    the repo can fix it (mahler#2442). A finished attempt never changes, so it is
    looked up once, not every tick; a rerun is a new attempt."""
    from .ci_failures import billing_stop_run
    key = f"billing-run:{name}:{run['id']}:{run.get('run_attempt') or 1}"
    known = ctx.led.get_kv(key)
    if known is None:
        known = "1" if billing_stop_run(gh, run) else "0"
        ctx.led.set_kv(key, known)
        if known == "1":
            ctx.say(f"{name}: post-merge workflow {run.get('name')} was not started: "
                    "Actions billing")
    return known == "1"


def _recover_workflow(ctx, name, branch, run):
    from . import failures
    key = failures.workflow_key(name, run)
    linked = ctx.led.get_kv(key)
    for item in ctx.led.items(name, states=["needs_you"]):
        number = item["number"]
        if (str(number) != linked
                and not failures.tracks_workflow(item, run, branch)):
            continue
        gh = ctx.gh(name)
        if gh.issue_state(number) != "OPEN":
            continue
        marker = (f"<!-- mahler:workflow-recovered run={run['id']} "
                  f"attempt={run.get('run_attempt', 1)} -->")
        if not any(marker in c.get("body", "") for c in gh.issue_comments(number)):
            gh.comment_create(number,
                f"<!-- mahler:agent -->\n{marker}\n"
                f"Workflow **{run['name']}** on `{branch}` completed with success.\n\n"
                f"Run: {run['id']} — {run.get('html_url', '')}\n"
                f"SHA: `{run['head_sha']}`\n\n"
                "Returning to inbox for sort to re-check the resolved workflow blocker.")
        with ctx.led._tx():
            ctx.led.set_state(name, number, "inbox",
                              why=f"workflow {run['name']} on {branch} is green",
                              sorted_at=None, question=None)
            ctx.led.event("workflow_recovered", name, number,
                          {"workflow": run['name'], "run": run['id'],
                           "sha": run['head_sha'], "url": run.get('html_url', '')})
    ctx.led.set_kv(key, "")


def _launch(ctx, row, policy, directory, command):
    from . import config
    from .ledger import parse
    env = dict(config.run_env(ctx.cfg, config.gh_account_of(policy)) or os.environ)
    env.update({"MAHLER_PROJECT": row["project"], "MAHLER_ISSUE": str(row["number"]),
                "MAHLER_MERGE_SHA": row["merge_sha"], "MAHLER_TAG": row["tag"],
                "MAHLER_ARTIFACT_REF": row["artifact_ref"],
                "MAHLER_ENVIRONMENT": row["target"], "MAHLER_POST_MERGE_PHASE": row["phase"]})
    config.ensure_private_dir(directory.parent)
    directory.mkdir(mode=0o700)  # exclusive intent: never reuse a phase's files
    token = uuid.uuid4().hex
    manifest = {"identity": _identity(row), "token": token}
    (directory / "intent.json").write_text(json.dumps(manifest))
    remaining = (parse(row["deadline_at"]) - ctx.led.now()).total_seconds()
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), str(directory),
         str(max(0.01, remaining)), command], cwd=policy["path"], env=env,
        start_new_session=True, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # Reap without waiting in the tick (also avoids Popen ResourceWarnings).
    threading.Thread(target=proc.wait, daemon=True).start()


def _poll(ctx, row, directory):
    result_path = directory / "result.json"
    if not result_path.exists():
        return
    intent = json.loads(_read(directory / "intent.json"))
    result = json.loads(_read(result_path))
    if (intent.get("identity") != _identity(row) or result.get("identity") != _identity(row)
            or result.get("token") != intent.get("token")):
        _fail(ctx, row, "stale_result")
        return
    if result.get("error"):
        _fail(ctx, row, "command_failed")
    elif row["phase"] == "deploy":
        _change(ctx, row, phase="live")
    elif row["phase"] == "live":
        if result.get("sha") != row["merge_sha"] or result.get("tag") != row["tag"]:
            _fail(ctx, row, "identity_mismatch")
        else:
            _change(ctx, row, phase="smoke", live_sha=row["merge_sha"])
    elif result.get("pass") is not True or result.get("tag") != row["tag"]:
        _fail(ctx, row, "invalid_report")
    else:
        # Reconstruct only the validated minimum, never persist private journey details.
        report = directory / "report.md"
        report.write_text(f"Tag: {row['tag']}\nSmoke: PASS\n")
        _change(ctx, row, status="PASS", summary="Exact live identity and smoke PASS",
                evidence_ref=str(report))


def _observe_mahler(ctx, row, policy):
    """Single self-host rule for live and smoke: proof, confirmed blocker, else pending.

    Elapsed time never fails the check (DESIGN D11); the stored deadline is unused."""
    from . import config, launch_health
    project, sha = row["project"], row["merge_sha"]

    def ci(candidate):
        return ctx.gh(project).base_checks(candidate)
    obs = launch_health.observe_self_update(
        ctx.led, sha, project=project, timeout=5, ci=ci,
        env=config.run_env(ctx.cfg, config.gh_account_of(policy)))
    if obs.kind == "blocker":
        _record_smoke_diagnostic(ctx, row, obs.summary)
        _fail(ctx, {**dict(row), "summary": obs.summary}, obs.code)
    elif obs.kind != "proof":
        _record_smoke_diagnostic(ctx, row, obs.summary)
        _change(ctx, row, summary=obs.summary)
    elif row["phase"] == "live":
        _change(ctx, row, phase="smoke", live_sha=sha, artifact_ref=obs.artifact)
    else:
        _write_mahler_pass(ctx, row, obs.artifact)


def _observe_live(ctx, row, policy):
    """github-strategy live observation (Mahler self-host uses _observe_mahler)."""
    from .gh import classify_deployment_lookup_error
    from .ledger import parse
    remaining = (parse(row["deadline_at"]) - ctx.led.now()).total_seconds()
    timeout = min(5, max(.01, remaining / 2)) if remaining > 0 else 5
    reason = row["summary"] or "exact live identity not yet verified"
    artifact = None
    try:
        artifact, reason = ctx.gh(row["project"]).exact_preview(
            row["merge_sha"], row["target"], timeout=timeout, return_reason=True)
    except Exception as exc:
        # Provider/auth/JSON failures are retryable, without retaining payloads.
        reason = classify_deployment_lookup_error(exc)
    if isinstance(artifact, str) and artifact:
        _change(ctx, row, phase="smoke", live_sha=row["merge_sha"], artifact_ref=artifact)
    elif ctx.led.now() >= parse(row["deadline_at"]):
        _fail(ctx, {**dict(row), "summary": row["summary"] or reason}, "timeout")
    else:
        _change(ctx, row, summary=reason)


def _record_smoke_diagnostic(ctx, row, reason):
    """Durable post-mortem note of why exact_live could not prove the merge.

    Distinguishes "daemon not yet updated" (exact_live returned None) from an
    exact_live failure (exception) so a post-mortem can identify the failure
    mode. Mirrors the probe diagnostic kept for the github strategy.
    """
    from .ledger import iso
    project = row["project"]
    key = f"post_merge_diagnostic:{project}"
    previous = json.loads(ctx.led.get_kv(key) or "{}")
    detail = {**previous, "reason": reason, "observed_at": iso(ctx.led.now()),
              "sha": row["merge_sha"]}
    with ctx.led._tx():
        ctx.led.set_kv(key, json.dumps(detail))
        if previous.get("reason") != detail.get("reason"):
            ctx.led.event("post_merge_smoke_diagnostic", project, row["number"],
                          detail={"reason": reason, "sha": row["merge_sha"]})


def _write_mahler_pass(ctx, row, artifact):
    from . import config
    observed = artifact.removeprefix("mahler:")
    identity = "exact" if observed == row["merge_sha"] else "descendant"
    directory = _directory(row)
    config.ensure_private_dir(directory.parent)
    directory.mkdir(mode=0o700, exist_ok=True)
    report = directory / "report.md"
    report.write_text(f"Tag: {row['tag']}\nMerge: {row['merge_sha']}\n"
                      f"Live: {observed}\nIdentity: {identity}\nSmoke: PASS\n")
    _change(ctx, row, status="PASS",
            summary=f"{identity.title()} live identity PASS (mahler self-host)",
            evidence_ref=str(report))


def _advance(ctx, row, policy):
    from .ledger import parse
    if (row["phase"] in ("live", "smoke")
            and policy["post_merge"]["live_strategy"] == "mahler"):
        _observe_mahler(ctx, row, policy)
        return
    if (row["phase"] == "live"
            and policy["post_merge"]["live_strategy"] != "command"):
        _observe_live(ctx, row, policy)
        return
    directory = _directory(row)
    if directory.exists() and (directory / "result.json").exists():
        _poll(ctx, row, directory)
        return
    if ctx.led.now() >= parse(row["deadline_at"]):
        _fail(ctx, row, "timeout")
        return
    if row["phase"] == "deploy" and policy["post_merge"]["deploy_strategy"] == "watch":
        _change(ctx, row, phase="live")
        return
    if row["phase"] == "live" and policy["post_merge"]["live_strategy"] != "command":
        _observe_live(ctx, row, policy)
        return
    command = (policy.get("smoke") if row["phase"] == "smoke"
               else policy["post_merge"][row["phase"] + "_command"])
    if not command:
        _fail(ctx, row, "smoke_disabled" if row["phase"] == "smoke" else "command_missing")
        return
    if directory.exists():
        _poll(ctx, row, directory)
    else:
        _launch(ctx, row, policy, directory, command)


def _release_named_failures(ctx, project, number, item):
    """A live Mahler fix releases only the cross-project fallout it names."""
    from . import config
    from .gh import referenced_items
    from .sync import resume_item
    key = f"named-failures-released:{project}:{number}"
    if project != "mahler" or not item or ctx.led.get_kv(key):
        return
    projects = config.enabled_projects(ctx.cfg)
    url = f"https://github.com/{ctx.policy(project)['repo']}/issues/{number}"
    text = (item["title"] or "") + "\n" + (item["issue_body"] or "")
    for target, n in referenced_items(text, project, projects):
        target_key = f"{key}:{target}:{n}"
        failure = ctx.led.item(target, n)
        if (ctx.led.get_kv(target_key) or not failure
                or failure["state"] not in ("failed", "needs_you", "parked")):
            continue
        gh = ctx.gh(target)
        marker = f"<!-- mahler:named-fix {project}#{number} -->"
        if not any(marker in c.get("body", "") for c in gh.issue_comments(n)):
            gh.comment_create(n, f"<!-- mahler:agent -->\n{marker}\n"
                              f"Resuming after the Mahler fix {url} passed its live/smoke check.")
        with ctx.led._tx():
            resume_item(ctx.led, target, n, why=f"Mahler fix {url} is live")
            ctx.led.event("named_failures_released", target, n,
                          {"fix_project": project, "fix_number": number, "fix_url": url})
            ctx.led.set_kv(target_key, "done")
    ctx.led.set_kv(key, "done")


def _deliver(ctx, row):
    """Recover an uncertain post by looking up its exact immutable reference.

    D10's normal sync pass alone accepts the attributed GitHub comment.
    """
    from .gh import completion_evidence, evidence_logins
    key = "post-merge-evidence:" + str(_directory(row))
    uat = ctx.led.uat(row["project"], row["number"])
    latest = ctx.led.q1("SELECT merge_sha FROM post_merge_checks WHERE project=? AND number=? "
                        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                        (row["project"], row["number"]))
    if (not uat or uat["sha"] != row["merge_sha"]
            or latest["merge_sha"] != row["merge_sha"]):
        return
    if not ctx.led.get_kv(key):
        body = "Smoke: PASS report=" + Path(row["evidence_ref"]).as_uri()
        gh = ctx.gh(row["project"])
        logins = evidence_logins(gh, ctx.policy(row["project"])["repo"])
        if not any(comment.get("body", "").strip() == body
                   and completion_evidence(comment, uat["shipped_at"], logins)
                   for comment in gh.issue_comments(row["number"])):
            gh.comment_create(row["number"], body)
        ctx.led.set_kv(key, "posted")
    _release_named_failures(ctx, row["project"], row["number"],
                            ctx.led.item(row["project"], row["number"]))


def pause_diagnostic(led, project):
    """Active, project-scoped re-probe observations and unresolved owner request."""
    return json.loads(led.get_kv(f"post_merge_diagnostic:{project}") or "{}")


def pause_text(led, project):
    since = led.get_kv(f"post_merge_paused_at:{project}")
    start = f"since {since}" if since else "(pause began before timestamp tracking)"
    text = f"post-merge checks paused for {project} {start}."
    detail = pause_diagnostic(led, project)
    if detail.get("reason"):
        text += f" Last lookup: {detail['reason']}."
    if detail.get("observed_at"):
        text += f" last re-probe: {detail['observed_at']}."
    if detail.get("permission_request"):
        text += " " + detail["permission_request"]
    text += (" Successful exact-SHA lookup allows automatic recovery. "
             f"Manual resume (mahler resume {project}) does not grant permissions; "
             "resuming settles overdue checks without filing new bugs.")
    return text


def _record_probe(ctx, name, reason, policy):
    from .gh import classify_deployment_lookup_error
    from .ledger import iso
    # exact_preview returns fixed safe reasons. Reclassify errors defensively;
    # never persist arbitrary provider output even if an adapter regresses.
    safe_reasons = {
        "invalid merge SHA or environment", "no deployments found for environment",
        "malformed deployments or environment mismatch", "merge SHA not found",
        "multiple deployments for merge SHA", "deployment is not newest",
        "non-production deployment requires production_environment=false",
        "deployment repository mismatch", "no deployment statuses found",
        "malformed deployment statuses", "ambiguous newest deployment status",
        "deployment status environment mismatch", "invalid deployment URL",
        "exact live identity not yet verified",
        "deployment lookup failed (malformed response)",
        "deployment lookup failed (provider/auth/response error)",
        "deployment lookup failed (rate limit)",
        "deployment lookup timed out",
    } | {f"latest deployment status is {state}" for state in
         ("pending", "queued", "in_progress", "failure", "error", "inactive", "unknown")}
    reason = reason if reason in safe_reasons else classify_deployment_lookup_error(RuntimeError(reason))
    previous = pause_diagnostic(ctx.led, name)
    detail = {**previous, "reason": reason, "observed_at": iso(ctx.led.now())}
    if ("HTTP 403" in reason and policy["post_merge"]["live_strategy"] == "github"
            and not detail.get("permission_request")):
        client = ctx.gh(name)
        if client.app is not None:
            settings = "https://github.com/settings/apps"
            try:
                login = client.app_login()
                if isinstance(login, str) and re.fullmatch(r"app/[a-zA-Z0-9-]+", login):
                    settings += "/" + login[4:] + "/permissions"
            except Exception:
                pass  # Identity failure must not hide the access failure.
            detail["permission_request"] = (
                f"GitHub deployment access was denied (HTTP 403) for {policy['repo']}. "
                "This lookup requires repository Deployments: Read-only. "
                "App/account owner: check and grant that permission in the App owner's "
                f"account settings at {settings}, then approve the installation update "
                f"for {policy['repo']} in its repository owner's account settings at "
                "https://github.com/settings/installations. Fixing access allows "
                "automatic re-probe recovery; manual resume does not grant permissions.")
    with ctx.led._tx():
        ctx.led.set_kv(f"post_merge_diagnostic:{name}", json.dumps(detail))
        if any(previous.get(k) != detail.get(k) for k in ("reason", "permission_request")):
            ctx.led.event("post_merge_probe_diagnostic", name, detail={
                "reason": reason, "observed_at": detail["observed_at"],
                "permission_request": bool(detail.get("permission_request"))})


def resume(ctx, project, source="command"):
    """Clear a project's post-merge pause and settle rows that expired while paused.

    Settled rows fail without remediation or a streak count, so resuming
    never files bugs or re-trips the breaker (mahler#1472). Returns the
    number of rows settled."""
    from .ledger import parse
    settled = 0
    try:
        self_host = ctx.policy(project)["post_merge"]["live_strategy"] == "mahler"
    except Exception:
        self_host = False
    with ctx.led._tx():
        ctx.led.set_kv(f"post_merge_paused:{project}", "0")
        for prefix in ("post_merge_diagnostic", "post_merge_permission_delivered",
                       "post_merge_paused_at", "post_merge_pause_alert"):
            ctx.led.set_kv(f"{prefix}:{project}", "")
        ctx.led.set_kv(f"post-merge-consecutive:{project}", json.dumps({"count": 0}))
        for row in ctx.led.q("SELECT * FROM post_merge_checks WHERE project=? AND status='pending'",
                             (project,)):
            if ctx.led.now() < parse(row["deadline_at"]):
                continue
            if self_host and row["phase"] in ("live", "smoke"):
                continue  # self-host waits have no elapsed-time failure (D11)
            ctx.led.set_kv(f"post-merge-remediation:{project}:{row['number']}:{row['merge_sha']}", "done")
            if _change(ctx, row, status="FAIL", failure_code="paused_expired",
                       summary="Post-merge deadline expired while paused"):
                settled += 1
        ctx.led.event("post_merge_resumed", project,
                      detail={"source": source, "settled": settled})
    return settled


def _reprobe(ctx, name):
    """Is the exact-SHA lookup working again for the newest pending check?"""
    from . import config, launch_health
    row = ctx.led.q1("SELECT * FROM post_merge_checks WHERE project=? AND status='pending' "
                     "ORDER BY created_at DESC, rowid DESC LIMIT 1", (name,))
    if not row:
        return False
    policy = ctx.policy(name)
    if not policy.get("enabled") or not policy["post_merge"]["enabled"]:
        return False
    artifact = None
    reason = "exact live identity not yet verified"
    try:
        if policy["post_merge"]["live_strategy"] == "mahler":
            artifact = launch_health.exact_live(
                row["merge_sha"], timeout=5,
                env=config.run_env(ctx.cfg, config.gh_account_of(policy)))
        elif policy["post_merge"]["live_strategy"] == "github":
            artifact, reason = ctx.gh(name).exact_preview(
                row["merge_sha"], row["target"], timeout=5, return_reason=True)
        else:
            return False
    except Exception as exc:
        from .gh import classify_deployment_lookup_error
        reason = classify_deployment_lookup_error(exc)
    if not isinstance(artifact, str) or not artifact:
        _record_probe(ctx, name, reason, policy)
        return False
    return True


def _recover_live(ctx, row, policy):
    """A late exact self-host proof permits one new live/smoke observation window."""
    if (policy["post_merge"]["live_strategy"] != "mahler"
            or not _recoverable(policy, row)):
        return False
    key = f"post-merge-live-reopened:{row['project']}:{row['number']}:{row['merge_sha']}"
    if ctx.led.get_kv(key):
        return False
    from . import config, launch_health
    try:
        artifact = launch_health.exact_live(
            row["merge_sha"], timeout=5,
            env=config.run_env(ctx.cfg, config.gh_account_of(policy)))
    except Exception:
        return False
    if not isinstance(artifact, str) or not artifact:
        return False
    return ctx.led.reopen_post_merge_live(
        row["project"], row["number"], row["merge_sha"], allow_smoke_timeout=True)


def advance(ctx, projects):
    """One launch/poll per check, isolated per project and per check."""
    if ctx.dry_run:
        return
    for project in projects:
        name = project["name"]
        try:
            policy = ctx.policy(name)
            if not policy.get("enabled"):
                continue
            _watch_workflows(ctx, name, policy)
            if ctx.led.get_kv(f"post_merge_paused:{name}") == "1":
                if _reprobe(ctx, name):
                    resume(ctx, name, source="re_probe")
                else:
                    from .failures import deliver_post_merge_pause_alert
                    deliver_post_merge_pause_alert(ctx, name)
                    continue
            if not policy["post_merge"]["enabled"]:
                continue
            # Recover registration after a crash following the shipped transaction.
            for uat in ctx.led.q("SELECT u.* FROM uat u JOIN items i USING(project,number) "
                                 "WHERE u.project=? AND i.state='shipped'", (name,)):
                register(ctx, name, uat["number"], {"state": "MERGED", "mergeCommit": {"oid": uat["sha"]}})
            for row in ctx.led.q("SELECT * FROM post_merge_checks WHERE project=? "
                                 "AND status IN ('pending','PASS','FAIL')", (name,)):
                if ctx.led.get_kv(f"post_merge_paused:{name}") == "1":
                    break
                try:
                    if row["status"] == "PASS":
                        _deliver(ctx, row)
                        _close_resolved_bug(ctx, row)
                    elif row["status"] == "FAIL":
                        if (not _recover_live(ctx, row, policy)
                                and not _hold_remediation(ctx, row, policy)):
                            _remediate(ctx, row, policy)
                    else:
                        _advance(ctx, row, policy)
                except Exception:
                    if row["status"] == "pending":
                        _fail(ctx, row, "execution_error", policy=policy)
                    ctx.say(f"{name}#{row['number']}: post-merge action unavailable")
        except Exception:
            ctx.say(f"{name}: post-merge pass unavailable")


def _worker(directory, timeout, command):
    """Standalone child: blocking work happens here, never inside a tick."""
    directory = Path(directory)
    intent = json.loads(_read(directory / "intent.json"))
    result = dict(intent)
    proc = None
    output = b""
    try:
        proc = subprocess.Popen(["/bin/sh", "-c", command], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        def kill():
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                # Some hosts deny group signals after the shell exits.
                proc.kill()
        timer = threading.Timer(timeout, kill)
        timer.start()
        try:
            with proc.stdout:
                output = proc.stdout.read(MAX_OUTPUT + 1)
            if len(output) > MAX_OUTPUT:
                kill()
                raise ValueError("oversize")
            if proc.wait() != 0:
                raise ValueError("exit")
        finally:
            timer.cancel()
            kill()  # remove background descendants too
            proc.wait()
            if output:
                try:
                    (directory / "output.log").write_bytes(output[:MAX_OUTPUT])
                except OSError:
                    pass
        text = output.decode("utf-8")
        phase = intent["identity"]["phase"]
        if phase == "live":
            live = json.loads(text)
            if (live.get("sha") == intent["identity"]["merge_sha"]
                    and live.get("tag") == intent["identity"]["tag"]):
                result.update(sha=live["sha"], tag=live["tag"])
        elif phase == "smoke":
            tags = re.findall(r"^Tag:[ \t]*(.*)$", text, re.M)
            verdicts = re.findall(r"^Smoke:[ \t]*(.*)$", text, re.M)
            valid = tags == [intent["identity"]["tag"]] and verdicts == ["PASS"]
            result.update(tag=intent["identity"]["tag"] if valid else None,
                          **{"pass": valid})
    except Exception:
        if output:
            try:
                (directory / "output.log").write_bytes(output[:MAX_OUTPUT])
            except OSError:
                pass
        result = {**intent, "error": "command_failed"}
    temporary = directory / "result.tmp"
    temporary.write_text(json.dumps(result))
    temporary.replace(directory / "result.json")


if __name__ == "__main__":
    os.umask(0o077)
    _worker(sys.argv[1], float(sys.argv[2]), sys.argv[3])
