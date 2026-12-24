"""The console's writes (D27).

Each is a POST to /api/<name> that records a ledger event, like the CLI
command it mirrors. The ones here touch only local state the tick doesn't own
(ledger KV, holds, attachments, config.toml) — the same writes other processes
already do outside the tick (`mahler pause`, `mahler peak --off`) — so they
apply at once. Writes that reach GitHub or a running agent go through the tick
instead, so all GitHub traffic keeps the project's own login (D25).
"""

import json
import math
import re
from datetime import timedelta

from .. import config, holds, presence, redact, router
from ..ledger import OPEN_ACTION_STATUSES, iso
from ..gh import AGENT_MARK, parse_command
from .state import CAPTURE_RECENT_MINUTES, SEEN_KEY, brief_seen_key


class ActionError(ValueError):
    """A request the console can't act on: bad input or a stale page."""


# The names `attach` gives uploads; serve.py serves only these. Use fullmatch.
ATTACHMENT_NAME = re.compile(r"[0-9a-f]{32}\.(png|jpe?g|gif|webp|heic)")
MAX_NOTES = 64 * 1024          # characters; the HTTP body cap (serve.MAX_BODY)


def _attachment(body):
    """The uploaded file's name, or None. It is copied into an issue body, so
    nothing but an upload-route name gets through."""
    name = body.get("attachment")
    if name is None or name == "":
        return None
    if not isinstance(name, str) or not ATTACHMENT_NAME.fullmatch(name):
        raise ActionError("attachment must be an uploaded file")
    return name


def client_log(cfg, led, body):
    """Best-effort browser diagnostics, including untrusted or malformed input."""
    try:
        if not isinstance(body, dict):
            return
        if body.get("kind") == "longtask":
            fields = ("duration_ms", "elements", "fragment_bytes", "minutes_since_load")
            if any(isinstance(body.get(k), bool) or
                   not isinstance(body.get(k), (int, float)) or
                   not math.isfinite(body[k]) or body[k] < 0 for k in fields):
                return
            if body["duration_ms"] < 1000 or body.get("layout") not in ("desktop", "phone"):
                return
            from .page import VIEWS, TABS
            if body.get("view") not in (TABS if body["layout"] == "phone" else dict(VIEWS)):
                return
            detail = {k: body[k] for k in fields}
            detail.update(layout=body["layout"], view=body["view"])
            heap = body.get("heap_bytes")
            if isinstance(heap, (int, float)) and not isinstance(heap, bool) and math.isfinite(heap) and heap >= 0:
                detail["heap_bytes"] = heap
            led.event("console_client_longtask", detail=detail)
            return
        action, error, elapsed = (body.get(key) for key in ("action", "error", "elapsed_ms"))
        if (not isinstance(action, str) or not isinstance(error, str)
                or isinstance(elapsed, bool) or not isinstance(elapsed, (int, float))
                or not math.isfinite(elapsed)):
            return
        led.event("console_client_error", detail={
            "action": redact.redact(action), "error": redact.redact(error),
            "elapsed_ms": elapsed,
        })
    except Exception:
        pass


def pause(cfg, led, body):
    led.set_kv("paused", "1")
    led.event("pause", detail="paused from the console")


def resume(cfg, led, body):
    led.set_kv("paused", "0")
    led.event("resume", detail="resumed from the console")


def end_session(cfg, led, body):
    """Lift this project's advisory hold until transcript activity resumes."""
    project = body.get("project")
    projects = {p["name"]: p for p in config.enabled_projects(cfg)}
    if not isinstance(project, str) or project not in projects:
        raise ActionError("project must be enabled")
    led.set_kv(presence.HOT_HOLD_END_PREFIX + project,
               presence.end_marker(led, project, projects[project].get("path") or ""))
    led.event("hot_hold_end", project, detail="session ended from the console")


def peak_override(cfg, led, body):
    """Let Claude build through the peak window until you switch back (D22)."""
    if not (cfg.get("claude_peak") or {}).get("enabled", True):
        raise ActionError("the peak window is switched off in config")
    led.set_kv(router.PEAK_OVERRIDE, router.PEAK_MANUAL)
    led.event("peak_override", detail="peak override on from the console, until switched back")


def peak_restore(cfg, led, body):
    if led.get_kv(router.PEAK_OVERRIDE):
        led.set_kv(router.PEAK_OVERRIDE, None)
        led.event("peak_override", detail="peak override cleared from the console")


def clear_backoff(cfg, led, body):
    """Lift a backoff or startup hold by hand. Only what a backoff wrote is
    dropped: the hold row, and an unmetered platform's quota-error rows — a
    metered platform's real readings stay."""
    names = body.get("platforms")
    if not isinstance(names, list) or not names:
        raise ActionError("platforms: a non-empty list")
    cleared = []
    for name in names:
        pconf = cfg["platforms"].get(name) if isinstance(name, str) else None
        if pconf is None:
            raise ActionError(f"unknown platform {name!r}")
        group = pconf.get("quota_group", name)
        for peer, pc in cfg["platforms"].items():
            if pc.get("quota_group", peer) != group:
                continue
            windows = [router.HOLD]
            if not router.is_metered(led, peer, pc):
                windows += [w for w, u in led.usage(peer).items() if u["used_pct"] >= 100]
            if led.clear_usage(peer, windows):
                led.set_kv(f"hold_reason:{peer}", None)
                cleared.append(peer)
    led.event("backoff_cleared", detail={"platforms": sorted(set(cleared)),
                                         "asked": names, "by": "console"})


def unhold(cfg, led, body):
    """Clear explicit platform holds through the shared hold operation."""
    names = body.get("platforms")
    if names is None:
        names = [body.get("platform")]
    if (not isinstance(names, list) or not names
            or any(not isinstance(name, str) for name in names)):
        raise ActionError("platform must be a configured platform name")
    try:
        # Validate the complete request before changing any platform.
        for name in names:
            holds.inspect(cfg, led, name)
        return {"platforms": [holds.clear(cfg, led, name, by="console")["platform"]
                              for name in names]}
    except ValueError as exc:
        raise ActionError(str(exc)) from exc


def digest_seen(cfg, led, body):
    """Mark the event stream seen up to an event id — the "N new" chip clears."""
    upto = body.get("upto")
    if not isinstance(upto, int) or isinstance(upto, bool) or upto < 0:
        raise ActionError("upto: a non-negative event id")
    # A future id would keep the "N new" chip clear for events not yet seen.
    if upto > (led.q1("SELECT MAX(id) AS id FROM events")["id"] or 0):
        raise ActionError("upto: no such event yet")
    try:
        seen = int(led.get_kv(SEEN_KEY) or 0)
    except (TypeError, ValueError):
        seen = 0
    if upto > seen:
        led.set_kv(SEEN_KEY, str(upto))
        led.event("console_seen", detail={"upto": upto})


def save_settings(cfg, led, body):
    """Validate and atomically replace the editable config projection."""
    try:
        saved = config.save_settings(body)
    except (OSError, ValueError) as exc:
        raise ActionError(str(exc)) from exc
    led.event("settings_saved", detail={
        "platforms": len(saved["platforms"]),
        "routes": len(saved["routing"]),
    })
    return {"settings": saved}


def _enabled_project(cfg, body):
    project = body.get("project")
    if not isinstance(project, str) or \
            project not in {p["name"] for p in config.enabled_projects(cfg)}:
        raise ActionError("project must be enabled")
    return project


def set_max_parallel(cfg, led, body):
    """Targeted stepper write: reloads config.toml and changes only this
    project's max_parallel, never a stale full Settings projection."""
    project = _enabled_project(cfg, body)
    value = body.get("value")
    if type(value) is not int or not 1 <= value <= 64:
        raise ActionError("value must be a whole number from 1 to 64")
    if value == config.project_policy(cfg, project).get("max_parallel", 1):
        return {"project": project, "max_parallel": value, "deduplicated": True}
    try:
        value = config.set_project_max_parallel(project, value)
    except (OSError, ValueError) as exc:
        raise ActionError(str(exc)) from exc
    led.event("max_parallel_set", project, detail={"max_parallel": value})
    return {"project": project, "max_parallel": value}


def _set_project_pause(cfg, led, body, paused):
    project = _enabled_project(cfg, body)
    key = config.project_pause_key(project)
    with led._tx():
        if (led.get_kv(key) == "1") == paused:
            return {"project": project, "paused": paused, "deduplicated": True}
        led.set_kv(key, "1" if paused else "0")
        led.event("project_pause" if paused else "project_resume", project,
                  detail="project paused from the console" if paused
                  else "project resumed from the console")
    return {"project": project, "paused": paused}


def pause_project(cfg, led, body):
    """Stop new launches for one project; its active runs keep going."""
    return _set_project_pause(cfg, led, body, True)


def resume_project(cfg, led, body):
    return _set_project_pause(cfg, led, body, False)


def queue_move(cfg, led, body):
    from .. import work_order
    project = _enabled_project(cfg, body)
    number, direction, order = (body.get(key) for key in ("number", "direction", "order"))
    if type(number) is not int or number <= 0:
        raise ActionError("number must be a positive issue number")
    if (not isinstance(order, list) or
            any(not isinstance(ref, list) or len(ref) != 2 or
                not isinstance(ref[0], str) or type(ref[1]) is not int or ref[1] <= 0
                for ref in order)):
        raise ActionError("order must be a list of project and issue number pairs")
    target = (project, number)
    try:
        moved = led.move_queue(lambda: work_order.lane(cfg, led, target),
                               [tuple(ref) for ref in order], target, direction)
    except ValueError as exc:
        raise ActionError(str(exc)) from exc
    return {"order": moved}


def _priority_boost_start(cfg, led, body, *, extending=False):
    project = _enabled_project(cfg, body)
    duration = body.get("duration")
    if not isinstance(duration, str) or duration not in led.PRIORITY_BOOST_DURATIONS:
        raise ActionError("duration must be 1h, 1d, or 1w")
    current = led.priority_boost()
    if extending and (current is None or current["project"] != project):
        raise ActionError("there is no active priority boost for this project")
    if (current is not None and current["project"] != project
            and body.get("confirm_replace") is not True):
        raise ActionError(
            f"confirm replacing {current['project']} priority boost with {project}")
    replace_project = (body.get("active_project")
                       if body.get("confirm_replace") is True else
                       current["project"] if current else None)
    try:
        record = led.start_priority_boost(
            project, duration, replace_project=replace_project,
            require_replace_match=True)
    except ValueError as exc:
        raise ActionError(str(exc)) from exc
    return record


def priority_boost_start(cfg, led, body):
    return _priority_boost_start(cfg, led, body)


def priority_boost_extend(cfg, led, body):
    return _priority_boost_start(cfg, led, body, extending=True)


def priority_boost_stop(cfg, led, body):
    project = _enabled_project(cfg, body)
    if not led.stop_priority_boost(project):
        raise ActionError(f"no matching priority boost is active for {project}")
    return {"stopped": True, "project": project}


def brief_seen(cfg, led, body):
    """Acknowledge exactly the shipped-event cursor shown for one project."""
    project, upto = body.get("project"), body.get("upto")
    if not isinstance(project, str) or \
            project not in {p["name"] for p in config.enabled_projects(cfg)}:
        raise ActionError("project must be enabled")
    if type(upto) is not int or upto <= 0:
        raise ActionError("upto must be a positive shipped event id")
    with led._tx():
        event = led.q1(
            "SELECT id FROM events WHERE id=? AND kind='shipped' AND project=?",
            (upto, project))
        if event is None:
            raise ActionError("upto must be a shipped event for this project")
        key = brief_seen_key(project)
        try:
            seen = int(led.get_kv(key) or 0)
        except (TypeError, ValueError):
            seen = 0
        if upto <= seen:
            return {"upto": seen, "deduplicated": True}
        led.set_kv(key, str(upto))
        led.event("console_brief_seen", project, detail={"upto": upto})
    return {"upto": upto}


def stop_run(cfg, led, body):
    """Stop & hand off (DESIGN D27): queue the run for a watchdog-driven stop
    so the tick's own login does the terminating, not the console process."""
    run_id = body.get("run")
    if type(run_id) is not int or run_id <= 0:
        raise ActionError("run must be a positive run id")
    with led._tx():
        run = led.run(run_id)
        if run is None or run["status"] not in ("running", "stopping"):
            raise ActionError("the run has already ended")
        for row in led.open_actions("stop_run"):
            if json.loads(row["payload"]).get("run") == run_id:
                return {"id": row["id"]}          # already queued
        id = led.queue_action("stop_run", run["project"], run["number"], {"run": run_id})
        led.event("console_stop_queued", run["project"], run["number"], {"id": id, "run": run_id})
    return {"id": id}


def capture(cfg, led, body):
    """Type-or-dictate capture (mahler#251): files straight into a project's
    backlog — there is no inbox (owner, 2026-09-15)."""
    text, project = body.get("text"), body.get("project")
    if not isinstance(project, str) or project not in {p["name"] for p in config.enabled_projects(cfg)}:
        raise ActionError("project must be enabled")
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 8000:
        raise ActionError("text must be 1-8000 characters")
    client_id = body.get("client_id")
    if client_id is not None and (not isinstance(client_id, str)
                                  or not 1 <= len(client_id) <= 200):
        raise ActionError("client_id must be 1-200 characters")
    payload = {"text": text.strip()}
    attachment = _attachment(body)
    if attachment:
        payload["attachment"] = attachment
    if client_id is not None:
        payload["client_id"] = client_id
    with led._tx():
        if client_id is not None:
            recent_since = iso(led.now() - timedelta(minutes=CAPTURE_RECENT_MINUTES))
            rows = led.open_actions("capture")
            rows += led.q(
                "SELECT * FROM console_actions "
                "WHERE kind='capture' AND status='done' AND created_at>=? "
                "ORDER BY created_at,id", (recent_since,))
            for row in rows:
                if json.loads(row["payload"]).get("client_id") == client_id:
                    return {"id": row["id"], "deduplicated": True}
        id = led.queue_action("capture", project, None, payload)
        led.event("console_capture_queued", project, None, {"id": id})
    return {"id": id}


def answer(cfg, led, body):
    project, number, text = (body.get(k) for k in ("project", "number", "text"))
    if not isinstance(project, str) or project not in {p["name"] for p in config.enabled_projects(cfg)}:
        raise ActionError("project must be enabled")
    if type(number) is not int or number <= 0:
        raise ActionError("number must be a positive issue number")
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 4000:
        raise ActionError("text must be 1–4000 characters")
    text = text.strip()
    if text.startswith(AGENT_MARK):
        raise ActionError("an answer cannot start with the agent marker")
    with led._tx():
        item = led.item(project, number)
        if item is None or (item["state"] not in ("needs_you", "failed")
                            and not (item["state"] == "waiting" and text == "/mahler go")):
            raise ActionError("the item moved on")
        resuming = item["state"] == "failed" and parse_command(text) is None
        for row in led.pending_actions("answer"):
            if (row["project"], row["number"]) == (project, number):
                led.cancel_action(row["id"])
        id = led.queue_action("answer", project, number, {"text": text}, delay_seconds=60)
        led.event("console_answer_queued", project, number, {"id": id})
    return {"id": id, "resuming": resuming}


def answer_undo(cfg, led, body):
    id = body.get("id")
    if type(id) is not int or id <= 0:
        raise ActionError("id must be a positive action id")
    with led._tx():
        row = led.q1("SELECT * FROM console_actions WHERE id=? AND kind='answer'", (id,))
        if row is None or not led.cancel_action(id):
            raise ActionError("already sent")
        led.event("console_answer_cancelled", row["project"], row["number"], {"id": id})


ATTENTION_OPS = {"retry": ("failed", "parked", "waiting"),
                 "accept": ("failed", "parked"),
                 "drop": ("failed", "parked", "needs_you"),
                 "park": ("inbox", "ready")}


def attention(cfg, led, body):
    """Queue retry / accept / drop for one owner-attention item: the same 60-second
    outbox and Undo as an answer (mahler#2049). `expect` is the state the owner
    saw; a moved-on item is refused here and again when applied."""
    project, number, op, expect = (body.get(k) for k in ("project", "number", "op", "expect"))
    if not isinstance(project, str) or project not in {p["name"] for p in config.enabled_projects(cfg)}:
        raise ActionError("project must be enabled")
    if type(number) is not int or number <= 0:
        raise ActionError("number must be a positive issue number")
    if op not in ATTENTION_OPS:
        raise ActionError("op must be retry, accept, drop or park")
    if expect not in ATTENTION_OPS[op]:
        raise ActionError("that action does not apply to this item")
    with led._tx():
        item = led.item(project, number)
        if item is None or item["state"] != expect:
            raise ActionError("the item moved on")
        payload = {"op": op, "expect": expect, "since": item["state_changed_at"]}
        for row in led.open_actions("attention"):
            if (row["project"], row["number"]) == (project, number):
                if json.loads(row["payload"]) == payload:
                    return {"id": row["id"], "deduplicated": True}
                led.cancel_action(row["id"])
        id = led.queue_action("attention", project, number, payload, delay_seconds=60)
        led.event("console_attention_queued", project, number, {"id": id, "op": op})
    return {"id": id}


def attention_undo(cfg, led, body):
    id = body.get("id")
    if type(id) is not int or id <= 0:
        raise ActionError("id must be a positive action id")
    with led._tx():
        row = led.q1("SELECT * FROM console_actions WHERE id=? AND kind='attention'", (id,))
        if row is None or not led.cancel_action(id):
            raise ActionError("already applied")
        led.event("console_attention_cancelled", row["project"], row["number"], {"id": id})


def revert(cfg, led, body):
    event = body.get("event")
    if type(event) is not int or event <= 0:
        raise ActionError("event must be a positive shipped event id")
    with led._tx():
        row = led.q1("SELECT * FROM events WHERE id=? AND kind='shipped'", (event,))
        if row is None:
            raise ActionError("the event is not a merged change")
        if row["project"] not in {p["name"] for p in config.enabled_projects(cfg)}:
            raise ActionError("project must be enabled")
        pr = json.loads(row["detail"]).get("pr")
        if type(pr) is not int or pr <= 0 or not row["number"]:
            raise ActionError("the event has no pull request")
        for action in led.q("SELECT * FROM console_actions WHERE kind='revert'"):
            payload = json.loads(action["payload"])
            if (action["project"] == row["project"] and payload.get("pr") == pr
                    and action["status"] in (*OPEN_ACTION_STATUSES, "done")):
                raise ActionError("a revert is already queued or requested")
        if led.get_kv(f"revert:{row['project']}:{pr}"):
            raise ActionError("a revert issue already exists")
        id = led.queue_action("revert", row["project"], row["number"],
                              {"event": event, "pr": pr})
        led.event("console_revert_queued", row["project"], row["number"], {"id": id})
    return {"id": id}


# ---------- Atlas project states (mahler#1537) ----------

ATLAS_STATES = ("park", "archive", "restore")


def atlas_state(cfg, led, body):
    from .. import atlas
    key, verb = body.get("key"), body.get("state")
    if not isinstance(key, str) or not key or len(key) > 1024:
        raise ActionError("key must be a project key")
    if verb not in ATLAS_STATES:
        raise ActionError("state must be park, archive or restore")
    with led._tx():
        if not atlas.has_key(led, key):
            raise ActionError("that project is not in the latest scan")
        for action in led.pending_actions("atlas_state"):
            if json.loads(action["payload"]).get("key") == key:
                led.cancel_action(action["id"])      # the newest request wins
        id = led.queue_action("atlas_state", None, None, {"key": key, "state": verb},
                              delay_seconds=60)
        led.event("console_atlas_state_queued", None, None, {"id": id, "key": key, "state": verb})
    return {"id": id}


def atlas_state_undo(cfg, led, body):
    id = body.get("id")
    if type(id) is not int or id <= 0:
        raise ActionError("id must be a positive action id")
    with led._tx():
        row = led.q1("SELECT * FROM console_actions WHERE id=? AND kind='atlas_state'", (id,))
        if row is None or not led.cancel_action(id):
            raise ActionError("already applied")
        led.event("console_atlas_state_cancelled", None, None, {"id": id})


ATLAS_ISSUE_KINDS = ("file_issue", "onboard", "file_first_issue")


def atlas_issue(cfg, led, body):
    """Queue an Incubator issue (mahler#1538). The target comes from config and the
    cached record, never from the request; the tick rechecks everything."""
    from .. import atlas
    from .state import issue_target
    key, kind, title, text = (body.get(k) for k in ("key", "kind", "title", "body"))
    if not isinstance(key, str) or not key or len(key) > 1024:
        raise ActionError("key must be a project key")
    if kind not in ATLAS_ISSUE_KINDS:
        raise ActionError("kind must be file_issue, onboard or file_first_issue")
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 200 or "\n" in title:
        raise ActionError("title must be 1-200 characters on one line")
    if not isinstance(text, str) or len(text) > 8000:
        raise ActionError("body must be at most 8000 characters")
    client_id = body.get("client_id")
    if client_id is not None and (not isinstance(client_id, str)
                                  or not 1 <= len(client_id) <= 200):
        raise ActionError("client_id must be 1-200 characters")
    with led._tx():
        rec = next((p for p in atlas.load(led) if p.get("key") == key), None)
        if rec is None:
            raise ActionError("that project is not in the latest scan")
        target, reason = issue_target(cfg, rec, kind)
        if target is None:
            raise ActionError(reason)
        payload = {"key": key, "kind": kind, "phase": rec["phase"], "target": target,
                   "title": title.strip(), "body": text.strip()}
        if client_id is not None:
            payload["client_id"] = client_id
            for row in led.open_actions("atlas_issue") + led.q(
                    "SELECT * FROM console_actions WHERE kind='atlas_issue' AND status='done'"):
                if json.loads(row["payload"]).get("client_id") == client_id:
                    return {"id": row["id"], "deduplicated": True}
        id = led.queue_action("atlas_issue", target, None, payload, delay_seconds=60)
        led.event("console_atlas_issue_queued", target, None, {"id": id, "key": key, "kind": kind})
    return {"id": id}


def atlas_issue_undo(cfg, led, body):
    id = body.get("id")
    if type(id) is not int or id <= 0:
        raise ActionError("id must be a positive action id")
    with led._tx():
        row = led.q1("SELECT * FROM console_actions WHERE id=? AND kind='atlas_issue'", (id,))
        if row is None or not led.cancel_action(id):
            raise ActionError("already filed")
        led.event("console_atlas_issue_cancelled", row["project"], None, {"id": id})


# ---------- Shipment failure reports ----------

def _shipment_target(cfg, led, body):
    project, number = body.get("project"), body.get("number")
    if not isinstance(project, str) or \
            project not in {p["name"] for p in config.enabled_projects(cfg)}:
        raise ActionError("project must be an enabled project")
    if type(number) is not int or number <= 0:
        raise ActionError("number must be a positive issue number")
    row = led.uat(project, number)
    if row is None:
        raise ActionError("no such UAT item")
    return row


def _failure_report_pending(led, project, number):
    """A failure report queued but not yet run: nothing else may
    queue a second one."""
    return any(r["project"] == project and r["number"] == number
               for r in led.open_actions("uat_fail"))


def _queue_failure_report(cfg, led, body, payload):
    with led._tx():
        row = _shipment_target(cfg, led, body)
        if (row["bug"] or row["verdict"] == "fail") or _failure_report_pending(led, row["project"], row["number"]):
            raise ActionError("the verdict is already recorded or queued")
        id = led.queue_action("uat_fail", row["project"], row["number"], payload,
                              delay_seconds=0)
        led.event("console_uat_queued", row["project"], row["number"],
                  {"verdict": "fail", "id": id})
    return {"id": id}


def uat_fail(cfg, led, body):
    note = body.get("note")
    if not isinstance(note, str) or len(note) > 2000:
        raise ActionError("note must be a string of at most 2000 characters")
    payload = {"note": note}
    attachment = _attachment(body)
    if attachment:
        payload["attachment"] = attachment
    return _queue_failure_report(cfg, led, body, payload)


def attach(cfg, led, body):
    import base64
    import os
    import uuid
    import binascii
    
    name = body.get("name")
    ctype = body.get("type")
    data_b64 = body.get("data")
    
    if not isinstance(name, str) or not name:
        raise ActionError("name is required")
    if not isinstance(ctype, str) or not ctype:
        raise ActionError("type is required")
    if not isinstance(data_b64, str):
        raise ActionError("data must be base64 string")
        
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in ("png", "jpg", "jpeg", "gif", "webp", "heic"):
        raise ActionError(f"unsupported extension: {ext}")
        
    expected_ctype = {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "gif": "image/gif",
        "webp": "image/webp",
        "heic": "image/heic"
    }.get(ext)
    
    if ctype != expected_ctype:
        raise ActionError(f"content type mismatch: {ctype} for ext {ext}")
        
    try:
        data = base64.b64decode(data_b64)
    except binascii.Error:
        raise ActionError("invalid base64 data")
        
    if len(data) > 10 * 1024 * 1024:
        raise ActionError("attachment too large (10MB limit)")
        
    valid = False
    if ext == "png":
        valid = data.startswith(b"\x89PNG\r\n\x1a\n")
    elif ext in ("jpg", "jpeg"):
        valid = data.startswith(b"\xff\xd8\xff")
    elif ext == "gif":
        valid = data.startswith(b"GIF87a") or data.startswith(b"GIF89a")
    elif ext == "webp":
        valid = data.startswith(b"RIFF") and len(data) >= 12 and data[8:12] == b"WEBP"
    elif ext == "heic":
        valid = len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1")
        
    if not valid:
        raise ActionError("magic bytes do not match extension")
        
    config.ensure_private_dir(config.ATTACHMENTS_DIR, mode=0o700)
    
    file_id = uuid.uuid4().hex
    filename = f"{file_id}.{ext}"
    file_path = os.path.join(config.ATTACHMENTS_DIR, filename)
    
    fd = os.open(file_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        f = os.fdopen(fd, "wb")
        fd = None  # The file object now owns the descriptor.
        with f:
            f.write(data)
    except BaseException as exc:
        try:
            if fd is not None:
                os.close(fd)
        finally:
            os.remove(file_path)
        if isinstance(exc, Exception):
            raise ActionError("failed to write attachment") from exc
        raise
        
    led.event("attachment_saved", detail={"id": filename, "name": name})
    return {"id": filename, "name": name}


def cut_release(cfg, led, body):
    project = body.get("project")
    if not isinstance(project, str) or project not in {p["name"] for p in config.enabled_projects(cfg)}:
        raise ActionError("project must be enabled")
    version = body.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ActionError("version is required")
    from .. import releases
    try:
        norm_ver = releases.normalize_semver(version)
        parsed = releases.version_key(norm_ver)
    except Exception as exc:
        raise ActionError(f"invalid version: {exc}")

    checkpoint_sha = body.get("checkpoint_sha")
    if not checkpoint_sha or not isinstance(checkpoint_sha, str):
        raise ActionError("checkpoint SHA is required")

    draft = releases.get_draft(led, project)
    if not draft.items:
        raise ActionError("no unreleased changes to release")
    if draft.checkpoint_sha != checkpoint_sha:
        raise ActionError("draft has changed since preview; please preview again")

    previewed_items = body.get("item_numbers")
    if previewed_items is not None:
        if (not isinstance(previewed_items, list)
                or any(type(n) is not int for n in previewed_items)):
            raise ActionError("item_numbers must be a list of numbers")
        current_numbers = sorted(it.number for it in draft.items)
        if sorted(previewed_items) != current_numbers:
            raise ActionError("draft has changed since preview; please preview again")

    notes = body.get("notes")
    if notes is not None and (not isinstance(notes, str) or len(notes) > MAX_NOTES):
        raise ActionError(f"notes must be text of at most {MAX_NOTES} characters")

    latest_rel = led.latest_release(project)
    if latest_rel:
        last_parsed = releases.parse_semver(latest_rel["version"])
        if last_parsed and parsed <= releases.version_key(latest_rel["version"]):
            raise ActionError(f"version {norm_ver} must be greater than latest recorded version {latest_rel['version']}")

    with led._tx():
        existing_rel = led.get_release(project, version=norm_ver)
        if existing_rel and existing_rel["state"] == "published":
            raise ActionError(f"release v{norm_ver} is already published")
        for row in led.open_actions("cut_release"):
            if row["project"] == project:
                p = json.loads(row["payload"])
                if p.get("version") == norm_ver and p.get("checkpoint_sha") == checkpoint_sha:
                    return {"id": row["id"], "deduplicated": True}
                raise ActionError(f"a release for {project} (v{p.get('version')}) is already queued")

        payload = {
            "version": norm_ver,
            "checkpoint_sha": checkpoint_sha,
            "item_numbers": [it.number for it in draft.items],
            "notes": notes,
        }
        action_id = led.queue_action("cut_release", project, None, payload, delay_seconds=0)
        led.event("console_release_queued", project, None, {
            "id": action_id, "version": norm_ver, "checkpoint_sha": checkpoint_sha
        })
        return {"id": action_id}


def chat_binding(cfg, body):
    project = body.get("project")
    projects = {p["name"]: p for p in config.enabled_projects(cfg)}
    if not isinstance(project, str) or project not in projects:
        raise ActionError("project must be enabled")
    policy = config.project_policy(cfg, project)
    accounts = config.accounts_of(policy)
    if len(accounts) != 1:
        raise ActionError("Discussion requires one funding account")
    return dict(project=project, repo=policy["repo"], account=accounts[0],
                engine="claude" if accounts[0] == config.DEFAULT_ACCOUNT else "agent-sdk")


def chat(cfg, led, body):
    """Enqueue operator turns only. The supervised worker owns execution."""
    from .state import chat_status
    binding = chat_binding(cfg, body)
    op = body.get("op")
    sid = body.get("session_id")
    number = body.get("number")
    request = body.get("request_id")
    if not isinstance(request, str) or not request.strip() or len(request) > 200:
        raise ActionError("invalid client request ID")
    if number is not None and (type(number) is not int or not led.item(binding['project'], number)):
        raise ActionError("unknown discussion item")
    try:
        with led._tx():
            if op == "start":
                # Persist the start identity so a lost HTTP response cannot create another session.
                import hashlib
                key = "chat-start:" + hashlib.sha256((binding['project'] + "\n" + request).encode()).hexdigest()
                sid = led.get_kv(key)
                if not sid:
                    sid = led.create_chat_session(**binding)['id']
                    led.set_kv(key, sid)
                    led.set_kv("chat-item:" + sid, json.dumps(number))
                led.chat_session(sid, **binding)
            elif op not in ("send", "retry"):
                raise ActionError("unknown chat operation")
            if not isinstance(sid, str) or len(sid) != 32:
                raise ActionError("unknown discussion session")
            led.chat_session(sid, **binding)
            if led.get_kv("chat-item:" + sid) != json.dumps(number):
                raise ActionError("discussion item binding mismatch")
            if op == "start":
                return {"session_id": sid, "account": binding['account']}
            text = body.get("text")
            retry = None
            if op == "retry":
                retry = body.get("retry_of")
                old = led.chat_turn(retry) if type(retry) is int else None
                if not old or old['session_id'] != sid or old['status'] != 'error':
                    raise ActionError("retry must refer to a failed turn in this session")
                result = json.loads(old['result'])
                if not result['error']['retryable']:
                    raise ActionError("Start a new discussion")
                text = old['user_text']
            turn = led.submit_chat_turn(sid, request, text, retry_of=retry, **binding)
            return {"session_id": sid, "turn_id": turn['id'], **chat_status(cfg, led, body)}
    except ValueError as exc:
        raise ActionError(str(exc)) from exc


def resume_post_merge(cfg, led, body):
    from .. import post_merge, scheduler
    project = _enabled_project(cfg, body)
    settled = post_merge.resume(scheduler.Ctx(cfg, led, dry_run=False), project, source="console")
    return {"project": project, "settled": settled}


ACTIONS = {f.__name__: f for f in (chat, pause, resume, end_session, peak_override, peak_restore,
                                   clear_backoff, unhold, digest_seen, brief_seen, answer, answer_undo, attention, attention_undo, stop_run, atlas_state, atlas_state_undo, atlas_issue, atlas_issue_undo,
                                   capture, revert, uat_fail, attach, cut_release,
                                   save_settings, client_log, set_max_parallel,
                                   pause_project, resume_project, resume_post_merge, queue_move,
                                   priority_boost_start, priority_boost_extend,
                                   priority_boost_stop)}


def run(cfg, led, name, body):
    """Apply one action. Raises KeyError for an unknown name, ActionError for
    input it can't act on."""
    if not isinstance(body, dict):
        raise ActionError("the body must be a JSON object")
    return ACTIONS[name](cfg, led, body)
