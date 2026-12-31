"""Conductor-owned GitHub Actions requests left by a run."""

import json
import os
import re
import stat

from . import config
from .gh import GHError
from .ledger import row_get

FILENAME = "workflow-requests.json"
MAX_BYTES = 100_000
MAX_REQUESTS = 10


def key(project, number):
    return f"workflow-requests:{project}#{number}"


def read(ctx, run):
    if run["role"] not in ("sort", "build", "fix") or not row_get(run, "log_path"):
        return None
    path = os.path.join(os.path.dirname(run["log_path"]), FILENAME)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        ctx.say(f"{run['project']}#{run['number']}: cannot read workflow requests: {type(exc).__name__}")
        return [{"status": "rejected", "error": "cannot read workflow request file"}]
    try:
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise ValueError("not a regular file")
            raw = fh.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("file is too large")
        requests = json.loads(raw)
        if not isinstance(requests, list) or not 1 <= len(requests) <= MAX_REQUESTS:
            raise ValueError("expected a nonempty list of at most 10 requests")
        for req in requests:
            if not isinstance(req, dict):
                raise ValueError("request must be an object")
            config.validate_workflow_names([req.get("workflow")])
            if req.get("action") == "dispatch":
                if (set(req) != {"action", "workflow", "ref", "inputs"}
                        or not isinstance(req["ref"], str) or not req["ref"].strip()
                        or len(req["ref"]) > 255 or not isinstance(req["inputs"], dict)
                        or len(req["inputs"]) > 25
                        or any(not isinstance(k, str) or not k or len(k) > 100
                               or not isinstance(v, str) or len(v) > 1000
                               for k, v in req["inputs"].items())):
                    raise ValueError("invalid dispatch request")
            elif req.get("action") in ("rerun", "rerun_failed_jobs"):
                if (set(req) != {"action", "workflow", "run_id"}
                        or type(req["run_id"]) is not int or req["run_id"] <= 0):
                    raise ValueError("invalid rerun request")
            else:
                raise ValueError("invalid workflow action")
        return [{"request": req, "status": "pending"} for req in requests]
    except (ValueError, UnicodeError, OSError, RecursionError) as exc:
        ctx.say(f"{run['project']}#{run['number']}: invalid workflow request file: {type(exc).__name__}")
        return [{"status": "rejected", "error": "invalid workflow request file"}]


def save(led, project, number, run_id, requests):
    led.set_kv(key(project, number), json.dumps({"run": run_id, "requests": requests}))


def _report_credentials_error(ctx, led, project):
    hold = f"workflow-credentials:{project}"
    if not led.get_kv(hold):
        led.set_kv(hold, "1")
        ctx.ping(f"GitHub Actions credentials needed — {project}",
                 "Credentials: grant the conductor Actions: read and write on this repository.",
                 project=project, tags="warning")


def _report_policy_error(ctx, led, project, number, index, reason):
    hold = f"workflow-policy:{project}"
    try:
        record = json.loads(led.get_kv(hold) or "{}")
    except ValueError:
        record = {}
    blocked = record.get("blocked", [])
    ref = f"{number}:{index}"
    if ref not in blocked:
        blocked.append(ref)
    first = not record
    led.set_kv(hold, json.dumps({"blocked": blocked}))
    if first:
        ctx.ping(f"GitHub Actions workflow policy blocks {project}",
                 reason, project=project, tags="warning")


def _clear_policy_error(led, project, number, index):
    hold = f"workflow-policy:{project}"
    try:
        record = json.loads(led.get_kv(hold) or "{}")
    except ValueError:
        return
    blocked = record.get("blocked", [])
    try:
        blocked.remove(f"{number}:{index}")
    except ValueError:
        return
    led.set_kv(hold, json.dumps({"blocked": blocked}) if blocked else None)


def process(ctx, project, number):
    """Execute pending requests at most once, retaining ambiguous outcomes for review."""
    led = ctx.led
    record = json.loads(led.get_kv(key(project, number)) or "{}")
    requests = record.get("requests", [])
    policy_reason = None
    for index in range(len(requests)):
        entry = requests[index]
        if entry["status"] in ("done", "rejected"):
            continue
        if entry["status"] == "sending":
            return False, "workflow request outcome is unknown; inspect GitHub before retrying"
        req = entry["request"]
        gh = ctx.gh(project)
        try:
            pol = ctx.policy(project)
            configured = ctx.cfg.get("projects", {}).get(project, {})
            if "allowed_workflows" in configured or pol.get("allowed_workflows"):
                allowed = pol.get("allowed_workflows", [])
            else:
                allowed = gh.project_workflow_policy(pol.get("base", "main"))
            if req["workflow"] not in config.validate_workflow_names(allowed):
                policy_reason = (f"{project}: workflow {req['workflow']} is not allowed; "
                                 "configure allowed_workflows to permit the pending request")
                entry["policy_blocked"] = True
                save(led, project, number, record["run"], requests)
                _report_policy_error(ctx, led, project, number, index, policy_reason)
                continue
            if entry.pop("policy_blocked", False):
                save(led, project, number, record["run"], requests)
                _clear_policy_error(led, project, number, index)
            exists = gh.workflow_exists(req["workflow"])
            if not exists:
                entry.update(status="rejected", error="workflow does not exist")
            elif req["action"] != "dispatch" and gh.actions_run(req["run_id"]).get("path") != (
                    ".github/workflows/" + req["workflow"]):
                entry.update(status="rejected", error="run belongs to a different workflow")
        except (GHError, ValueError) as exc:
            if isinstance(exc, GHError) and re.search(r"\b403\b", str(exc)):
                _report_credentials_error(ctx, led, project)
                return False, "conductor Actions permission refused"
            ctx.say(f"{project}#{number}: workflow lookup failed: {exc}")
            return False, "workflow lookup failed"
        if entry["status"] == "rejected":
            save(led, project, number, record["run"], requests)
            continue
        with led._tx():
            from . import waits
            current = json.loads(led.get_kv(key(project, number)) or "{}")
            item = led.item(project, number)
            if (not item or item["state"] != "waiting"
                    or (waits.load(led, project, number) or {}).get("cause") != "workflow_request"
                    or current.get("run") != record.get("run")
                    or index >= len(current.get("requests", []))
                    or current["requests"][index] != entry):
                return False, "workflow request changed before sending"
            requests = current["requests"]
            entry = requests[index]
            entry["status"] = "sending"
            save(led, project, number, record["run"], requests)
        try:
            if req["action"] == "dispatch":
                gh.dispatch_workflow(req["workflow"], req["ref"], req["inputs"])
            elif req["action"] == "rerun":
                gh.rerun_run(req["run_id"])
            else:
                gh.rerun_failed_jobs(req["run_id"])
        except GHError as exc:
            if re.search(r"\b403\b", str(exc)):
                entry["status"] = "pending"
                save(led, project, number, record["run"], requests)
                _report_credentials_error(ctx, led, project)
                return False, "conductor Actions write permission refused"
            ctx.say(f"{project}#{number}: workflow request outcome unknown: {exc}")
            return False, "workflow request outcome is unknown; inspect GitHub before retrying"
        entry["status"] = "done"
        save(led, project, number, record["run"], requests)
        led.set_kv(f"workflow-credentials:{project}", None)
    errors = [entry["error"] for entry in requests if entry["status"] == "rejected"]
    if policy_reason:
        return False, policy_reason
    return True, "; ".join(errors) if errors else "workflow requests accepted by GitHub"
