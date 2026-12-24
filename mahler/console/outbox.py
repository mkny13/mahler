"""Console writes applied by the tick, including while paused (D27)."""

import json

from .. import config, redact, watchdog
from ..gh import parse_command
from ..ledger import iso

INTERRUPTED = "interrupted, check GitHub"


def capture_title(text, limit=80):
    """The new issue's title: the capture's first line, cut at a word
    boundary to at most `limit` characters."""
    line = text.split("\n", 1)[0].strip()
    if len(line) <= limit:
        return line
    cut = line[:limit]
    sp = cut.rfind(" ")
    return cut[:sp] if sp > 0 else cut


def shipment_bug_title(item_id, title):
    """Return the shared title shape for a shipment-failure bug."""
    return f"Shipment failure: {title} ({item_id})"


def shipment_bug_body(item_id, title, area, source, note):
    """Return the shared body shape for a shipment-failure bug."""
    lines = [f"**Shipment:** `{item_id}` — {title}",
             f"**Area:** {area or 'none'}",
             f"**Source:** {source or 'none'}"]
    if note:
        lines += ["", note]
    lines += ["", "---",
              "Filed from an optional console failure report. "
              "No manual pass verdict is required."]
    return "\n".join(lines)


def format_attachment(cfg, payload):
    filename = payload.get("attachment")
    if not filename:
        return ""
    public_url = cfg.get("serve", {}).get("public_url", "")
    local_path = f"~/.mahler/attachments/{filename}"
    if public_url:
        return f"\n\nAttachment: [{filename}]({public_url.rstrip('/')}/attachments/{filename}) (`{local_path}`)"
    return f"\n\nAttachment: `{local_path}`"


def capture(ctx, row, payload):
    project = row["project"]
    if project not in {p["name"] for p in config.enabled_projects(ctx.cfg)}:
        return "skipped", "the project is disabled"
    pol = config.project_policy(ctx.cfg, project)
    text = payload["text"]
    labels = ["type:feature", "p2", "mahler:inbox"]
    if pol.get("scope") == "label":
        labels.append(pol["scope_label"])
    
    body = f"{text}\n\n— captured from the Mahler console"
    att = format_attachment(ctx.cfg, payload)
    if att:
        body += att

    url = ctx.gh(project).create_issue(capture_title(text), body, labels)
    try:
        number = int(url.rstrip("/").rsplit("/", 1)[-1])
    except ValueError:
        raise ValueError(f"gh issue create: no issue number in {url[:200]!r}")
    ctx.led.event("captured", project, number, {"via": "console"})
    return "done", str(number)


def answer(ctx, row, payload):
    project, number = row['project'], row['number']
    if project not in {p['name'] for p in config.enabled_projects(ctx.cfg)}:
        return 'skipped', 'the project is disabled'
    item = ctx.led.item(project, number)
    if item is None or (item['state'] not in ('needs_you', 'failed')
                        and not (item['state'] == 'waiting' and payload['text'] == '/mahler go')):
        return 'skipped', 'the item moved on'
    ctx.gh(project).comment(number, payload['text'], agent=False)
    resumes = item['state'] == 'failed' and parse_command(payload['text']) is None
    if resumes:
        from ..sync import resume_item
        with ctx.led._tx():
            # The post can be slow: a sync or claim may have moved the item on
            # meanwhile, and resetting it now would undo that.
            now = ctx.led.item(project, number)
            resumes = ((now['state'], now['state_changed_at'])
                       == (item['state'], item['state_changed_at']))
            if resumes:
                resume_item(ctx.led, project, number)
    if resumes:
        result = 'answer posted — resuming'
    else:
        result = 'answer posted'
    ctx.led.event('answered', project, number, {'via': 'console',
                                                'resuming': resumes})
    return 'done', result


def attention(ctx, row, payload):
    """Apply a queued retry / accept / drop through the existing operations."""
    project, number = row["project"], row["number"]
    if project not in {p["name"] for p in config.enabled_projects(ctx.cfg)}:
        return "skipped", "the project is disabled"
    op = payload.get("op")
    with ctx.led._tx():     # check and apply together: a claim can't land in between
        item = ctx.led.item(project, number)
        if (item is None or item["state"] != payload.get("expect")
                or item["state_changed_at"] != payload.get("since")):
            return "skipped", "the item moved on"
        if op == "retry":
            from ..sync import resume_item
            resume_item(ctx.led, project, number)
        elif op == "accept":
            ctx.led.set_kv(f"attention_ack:{project}#{number}", item["state_changed_at"] or "")
        elif op == "park":
            from ..sync import _apply_instruction
            _apply_instruction(ctx, project, item, "park", "", is_owner=True)
        elif op != "drop":
            return "skipped", "unknown action"
    if op == "drop":        # GitHub, so outside the transaction
        ctx.gh(project).close_issue(
            number, "Dropped from the Mahler console; reopen the issue to bring it back.")
    ctx.led.event("attention_applied", project, number,
                  {"id": row["id"], "op": op, "via": "console"})
    return "done", op


def stop_run(ctx, row, payload):
    with ctx.led._tx():
        run = ctx.led.run(payload['run'])
        if run is None or run['status'] not in ('running', 'stopping'):
            return 'skipped', 'the run already ended'
        watchdog.request_stop(ctx, run, 'handoff')
    return 'done', 'stop requested'


def revert(ctx, row, payload):
    from .revert import revert as prepare
    if row["project"] not in {p["name"] for p in config.enabled_projects(ctx.cfg)}:
        return "skipped", "the project is disabled"
    return prepare(ctx, row["project"], row["number"], payload["pr"])


def shipment_report_target(ctx, project, number):
    """The shipment a failure report applies to, or the reason to skip."""
    if project not in {p["name"] for p in config.enabled_projects(ctx.cfg)}:
        return None, "the project is disabled"
    r = ctx.led.uat(project, number)
    if r is None or r["bug"] or r["verdict"] == "fail":
        return None, "the verdict is already recorded"
    return r, None


def uat_fail(ctx, row, payload):
    project, number = row["project"], row["number"]
    r, skip = shipment_report_target(ctx, project, number)
    if r is None:
        return "skipped", skip
    pol = config.project_policy(ctx.cfg, project)
    labels = ["type:bug", "p1"]
    if pol.get("scope") == "label":
        labels.append(pol["scope_label"])
    note = payload.get("note") or ""
    item_id = f"{project}#{number}"
    title = r["title"] or item_id
    source = (f"https://github.com/{pol['repo']}/pull/{r['pr']}"
              if r["pr"] else ctx.url(project, number))
    area = "none"
    item = ctx.led.item(project, number)
    if item and item["labels"]:
        for label in json.loads(item["labels"]):
            if isinstance(label, str) and label.startswith("area:"):
                area = label.split(":", 1)[1]
                break
    body = shipment_bug_body(item_id, title, area, source, note)
    att = format_attachment(ctx.cfg, payload)
    if att:
        body = body.replace("\n\n---", f"{att}\n\n---", 1)
    marker = f"<!-- mahler:shipment-defect:{project}:{number}:{r['sha']}:{r['shipped_at']} -->"
    body += f"\n\n**Merge SHA:** `{r['sha']}`\nSource issue: {ctx.url(project, number)}\n{marker}"
    gh = ctx.gh(project)
    url = gh.issue_by_marker(marker)
    if not url:
        url = gh.create_issue(shipment_bug_title(item_id, title), body, labels)
    try:
        bug = int(url.rstrip("/").rsplit("/", 1)[-1])
    except ValueError:
        raise ValueError(f"gh issue create: no issue number in {url[:200]!r}")
    ctx.gh(project).comment(number, f"❌ **Shipment failure reported** — filed #{bug}.", agent=False)
    if not ctx.led.report_shipment_failure(project, number, bug=bug,
                                   note=note or None):
        return "skipped", "the verdict is already recorded"
    ctx.led.event("uat_verdict", project, number,
                  {"verdict": "fail", "bug": bug, "via": "console"})
    return "done", f"filed #{bug}"


def cut_release(ctx, row, payload):
    project = row["project"]
    if project not in {p["name"] for p in config.enabled_projects(ctx.cfg)}:
        return "skipped", "the project is disabled"
    version = payload["version"]
    checkpoint_sha = payload["checkpoint_sha"]
    notes = payload.get("notes")
    item_numbers = payload.get("item_numbers")

    from .. import releases
    res = releases.publish_release(
        led=ctx.led,
        gh=ctx.gh(project),
        project=project,
        version=version,
        checkpoint_sha=checkpoint_sha,
        notes=notes,
        item_numbers=item_numbers,
    )
    url = res.get("url", "")
    status = res.get("status", "published")
    ctx.led.event("release_published", project=project, detail={
        "version": version, "url": url, "status": status, "via": "console"
    })
    return "done", f"{status} {url}".strip()


def atlas_state(ctx, row, payload):
    """Park, archive or restore one Atlas record. Writes only the ledger KV
    document: never a folder, git or GitHub (mahler#1537)."""
    from .. import atlas
    key, verb = payload["key"], payload["state"]
    target = {"park": "parked", "archive": "archived", "restore": None}[verb]
    with ctx.led._tx():
        if not atlas.has_key(ctx.led, key):
            return "skipped", "the project is no longer in the latest scan"
        if not atlas.set_state(ctx.led, key, target, iso(ctx.led.now())):
            return "skipped", f"already {target or 'active'}"
        ctx.led.event("project_state", None, None, {"key": key, "state": target or "active",
                                                    "via": "console"})
    return "done", target or "active"


def atlas_issue(ctx, row, payload):
    """File one Incubator issue through the target project's own client. Never
    touches a folder, git or repository creation (mahler#1538)."""
    from .. import atlas
    from .state import issue_target
    target = payload["target"]
    if target not in {p["name"] for p in config.enabled_projects(ctx.cfg)}:
        return "skipped", "the target project is disabled"
    rec = next((p for p in atlas.load(ctx.led) if p.get("key") == payload["key"]), None)
    if rec is None:
        return "skipped", "the project is no longer in the latest scan"
    if rec["phase"] != payload["phase"]:
        return "skipped", f"the project moved from {payload['phase']} to {rec['phase']}"
    if atlas.states(ctx.led).get(payload["key"]):
        return "skipped", "the project is parked or archived"
    now_target, reason = issue_target(ctx.cfg, rec, payload["kind"])
    if now_target != target:
        return "skipped", reason or "the target changed"
    pol = config.project_policy(ctx.cfg, target)
    labels = []
    if pol.get("scope") == "label":
        labels.append(pol["scope_label"])
    labels += ["type:feature", "p2", "mahler:inbox"]
    body = payload["body"]
    gh = ctx.gh(target)
    marker = f"<!-- mahler:atlas-issue:{payload.get('client_id') or row['id']} -->"
    url = gh.issue_by_marker(marker)
    if not url:
        url = gh.create_issue(payload["title"], f"{body}\n\n{marker}".strip(), labels)
    try:
        number = int(url.rstrip("/").rsplit("/", 1)[-1])
    except ValueError:
        raise ValueError(f"gh issue create: no issue number in {url[:200]!r}")
    ctx.led.event("atlas_issue", target, number,
                  {"via": "console", "key": payload["key"], "kind": payload["kind"], "url": url})
    return "done", f"{url} (#{number})"


HANDLERS = {'atlas_issue': atlas_issue, 'atlas_state': atlas_state, 'answer': answer, 'attention': attention, 'stop_run': stop_run, 'capture': capture, 'revert': revert,
            'uat_fail': uat_fail, 'cut_release': cut_release}


def _report(ctx, message):
    try:
        ctx.say(message)
    except Exception:
        pass


def _apply(ctx, row):
    """Run one claimed row's handler, outside any transaction."""
    try:
        handler = HANDLERS.get(row['kind'])
        if handler is None:
            raise ValueError(f"unknown action kind: {row['kind']}")
        status, result = handler(ctx, row, json.loads(row['payload']))
        return status, result
    except Exception as exc:
        return 'failed', redact.redact(str(exc))[:300]


def _record(ctx, row, status, result):
    with ctx.led._tx():
        ctx.led.finish_action(row['id'], status, result)
        if status == 'failed':
            ctx.led.event('console_action_failed', row['project'], row['number'],
                          {'id': row['id'], 'error': result})
    if status == 'failed':
        _report(ctx, f"console action {row['id']} failed: {result}")


def _unrecorded(ctx, row, exc):
    _report(ctx, f"console action {row['id']} could not be recorded: "
                 f"{redact.redact(str(exc))[:300]}")


def drain(ctx, *, kind=None):
    """Apply due rows: claim one, call its handler, record the outcome.

    The claim and the record are separate short transactions, so a slow GitHub
    call never holds the ledger's write lock. Claiming rechecks `pending`: a
    cancelled snapshot must never send, and Undo cannot report success during a
    send. One lock covers the whole drain, because the tick and the standalone
    Trello poller both drain. A row found in `sending` under that lock was left
    by a drain that died, and is failed rather than sent twice.
    """
    if ctx.dry_run:
        return
    from ..scheduler import take_outbox_lock
    try:
        lock = take_outbox_lock()
    except Exception as exc:
        _report(ctx, f'console outbox unavailable: {redact.redact(str(exc))[:300]}')
        return
    if lock is None:
        _report(ctx, 'console outbox: another drain is running; queued rows wait for the next one')
        return
    try:
        _drain(ctx, kind)
    finally:
        lock.close()


def _drain(ctx, kind):
    """Isolate every failure, including bookkeeping failures."""
    try:
        interrupted = ctx.led.sending_actions(kind)
        rows = (ctx.led.due_actions() if kind is None else
                ctx.led.q("SELECT * FROM console_actions WHERE status='pending' "
                          "AND due_at<=? AND kind=? ORDER BY due_at,id LIMIT 20",
                          (iso(ctx.led.now()), kind)))
    except Exception as exc:
        _report(ctx, f'console outbox unavailable: {redact.redact(str(exc))[:300]}')
        return
    for row in interrupted:
        try:
            _record(ctx, row, 'failed', INTERRUPTED)
        except Exception as exc:
            _unrecorded(ctx, row, exc)
    for row in rows:
        try:
            if not ctx.led.claim_action(row['id']):
                continue
            _record(ctx, row, *_apply(ctx, row))
        except Exception as exc:
            _unrecorded(ctx, row, exc)
