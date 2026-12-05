"""Daily digest ping (mahler#6): one ntfy message a day, first tick after 08:00.

A roll-up of the last 24h — items completed, items waiting on the owner
(needs_you / failed), handoffs, and current quota per platform — sent from the
tick like the backups are: informational, so it runs even while paused. The
send is gated by a kv key (`last_digest_date`), so restarts never double-send,
and the key is written only after a successful POST, so a failed send retries
on the next tick instead of being lost for the day.
"""

import json
import re
from collections import Counter
from datetime import timedelta

from . import config, failures, notify, waits
from .finalize import OWNER_CATEGORIES, parse_needs_you_category
from .ledger import iso, parse
from .sync import missing_scope_counts

KV_KEY = "last_digest_date"
DEFAULT_HOUR = 8
TITLE = "Mahler daily digest"


def _local_now():
    """The tick's clock is UTC; the digest fires on *local* 08:00."""
    from datetime import datetime
    return datetime.now().astimezone()


# ---------- gathering ----------

def conductor_waits(led):
    """Current waits, read-only; stale metadata must not describe a new wait."""
    rows = []
    for item in led.items(states=("waiting",)):
        record = waits.load(led, item["project"], item["number"]) or {}
        if record.get("bound_at") != item["state_changed_at"]:
            record = {}
        rows.append({"project": item["project"], "number": item["number"],
                     "title": item["title"],
                     "cause": record.get("cause") if record.get("cause") in waits.CAUSES else "other",
                     "since": record.get("since") or item["state_changed_at"],
                     "next_at": record.get("next_at")})
    return rows


_STATE_TRANSITION = re.compile(r"^\w+ -> (needs_you|failed|done)(?: \((.*)\))?$", re.S)


def stuck_rate(led, now, project=None):
    """Seven-day transition counts, not unique items; waits are a separate series."""
    causes, wait_causes = Counter(), Counter()
    done = asks = recovered = 0
    scope, args = ("", ()) if project is None else (" AND project=?", (project,))
    for ev in led.q("SELECT * FROM events WHERE kind IN ('state','wait') "
                    "AND at>=? AND at<=?" + scope + " ORDER BY id",
                    (iso(now - timedelta(days=7)), iso(now)) + args):
        detail = ev["detail"] or ""
        if ev["kind"] == "wait":
            try:
                record = json.loads(detail)
            except (ValueError, TypeError):
                record = {}
            cause = record.get("cause") if isinstance(record, dict) else None
            wait_causes[cause if cause in waits.CAUSES else "other"] += 1
            continue
        match = _STATE_TRANSITION.fullmatch(detail)
        if not match:
            continue
        state, question = match.groups()
        if state == "done":
            done += 1
        elif state == "failed":
            nxt = led.q1("SELECT at, detail FROM events WHERE kind='state' AND project=? "
                         "AND number=? AND id>? ORDER BY id LIMIT 1",
                         (ev["project"], ev["number"], ev["id"]))
            back = (nxt["detail"] or "") if nxt else ""
            if (nxt and nxt["at"] <= iso(parse(ev["at"]) + timedelta(hours=24))
                    and re.match(r"failed -> (verifying|ready)(?: \((?!you\b|handed to the conductor by\b)|$)", back)):
                recovered += 1
            else:
                causes[failures.failure_class(detail)] += 1
        else:
            # Historical question lives in the transition detail. Current item
            # questions and latest runs can belong to a later attempt.
            run = led.q1("SELECT role FROM runs WHERE project=? AND number=? "
                          "AND started_at<=? AND ended_at>=? AND outcome='NEEDS-YOU' "
                          "ORDER BY started_at DESC, id DESC LIMIT 1",
                          (ev["project"], ev["number"], ev["at"], ev["at"]))
            category, _ = parse_needs_you_category(question or "")
            if category in OWNER_CATEGORIES or (run and run["role"] == "sort"):
                asks += 1
            else:
                causes[failures.failure_class(detail)] += 1
    stuck = sum(causes.values())
    return {"stuck": stuck, "done": done, "percent": 100 * stuck / done if done else None,
            "asks": asks, "recovered": recovered,
            "causes": dict(causes), "waits": dict(wait_causes)}


def gather(led, cfg, since, now=None, local_now=None, scorecard_rows=None):
    """Collect the last-24h picture from the ledger. `since` is an aware UTC
    datetime; event `at` stamps are ISO UTC strings."""
    now = now or led.now()

    completed, handoffs = [], []
    for ev in led.q("SELECT * FROM events WHERE kind='state' AND at>=? ORDER BY id",
                    (iso(since),)):
        detail = ev["detail"] or ""
        if "-> done" in detail:
            item = led.item(ev["project"], ev["number"]) if ev["project"] else None
            completed.append({"project": ev["project"], "number": ev["number"],
                              "title": item["title"] if item else None})
        if "handoff" in detail or detail.startswith("handed to your session"):
            handoffs.append({"project": ev["project"], "number": ev["number"],
                             "detail": detail})

    waiting = [{"project": it["project"], "number": it["number"], "state": it["state"],
                "title": it["title"]}
               for it in led.items(states=("needs_you", "failed"))]

    usage = []
    for name, pconf in cfg.get("platforms", {}).items():
        if not pconf.get("enabled", True):
            continue
        rows = led.usage(name)
        usage.append({
            "platform": name,
            "5h": rows["5h"]["used_pct"] if "5h" in rows else None,
            "weekly": rows["weekly"]["used_pct"] if "weekly" in rows else None,
        })

    weekly = weekly_models(led, cfg, scorecard_rows) if (local_now or now.astimezone()).weekday() == 0 else None
    return {"conductor_waits": conductor_waits(led), "stuck_rate": stuck_rate(led, now),
            "models": weekly, "completed": completed, "waiting": waiting, "handoffs": handoffs,
            "usage": usage, "since": since, "now": now,
            "missing_scope_counts": missing_scope_counts(led, cfg),
            "backlog_net": backlog_rows(led, cfg, now)}


# ---------- the text builder (pure; unit-tested) ----------

def _label(project, number):
    return f"{project}#{number}" if project else f"#{number}"


def _title_of(entry):
    return entry.get("title") or "(untitled)"


def _pct(v):
    return f"{v:.0f}%" if v is not None else "no data"


def _cause_counts(counts, limit=None):
    return ", ".join(f"{cause} {count}" for cause, count in
                     sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[:limit])


def format_digest(data):
    """Turn gathered stats into the digest body. Pure: no clock, no I/O."""
    lines = []
    completed = data["completed"]
    lines.append(f"Completed in the last 24h ({len(completed)}):")
    if completed:
        for s in completed:
            lines.append(f"- {_label(s['project'], s['number'])} {_title_of(s)}")
    else:
        lines.append("- none")

    waiting = data["waiting"]
    lines.append(f"Waiting on you ({len(waiting)}):")
    if waiting:
        for w in waiting:
            lines.append(f"- {_label(w['project'], w['number'])} [{w['state']}] "
                         f"{_title_of(w)}")
    else:
        lines.append("- nothing")

    held = data.get("conductor_waits", [])
    counts = Counter(w["cause"] for w in held)
    lines.append(f"Conductor waits ({len(held)}): {_cause_counts(counts) or 'none'}")
    if len(held) <= 5:
        for w in held:
            lines.append(f"- {_label(w['project'], w['number'])} [{w['cause']}] "
                         f"{_title_of(w)} — since {w['since']}")
    rate = data.get("stuck_rate")
    if rate is not None:
        percent = f"{rate['percent']:.0f}%" if rate["percent"] is not None else "n/a"
        top = _cause_counts(rate["causes"], limit=3)
        lines.append(f"Stuck rate (7d): {rate['stuck']} stuck / {rate['done']} done = "
                     f"{percent} (target < 5%)" + (f"; {top}" if top else ""))
        lines.append(f"asks for you: {rate.get('asks', 0)}")
        lines.append(f"recovered: {rate.get('recovered', 0)}")
        lines.append(f"Conductor waits entered (7d): {sum(rate['waits'].values())}; "
                     f"{_cause_counts(rate['waits']) or 'none'}")

    handoffs = data["handoffs"]
    lines.append(f"Handoffs ({len(handoffs)}):")
    if handoffs:
        for h in handoffs:
            lines.append(f"- {_label(h['project'], h['number'])} — {h['detail']}")
    else:
        lines.append("- none")

    missing = data.get("missing_scope_counts", {})
    if missing:
        total = sum(count for count in missing.values() if count is not None)
        unknown = sum(count is None for count in missing.values())
        suffix = f"; {unknown} projects not yet synced" if unknown else ""
        lines.append(f"Open issues older than 24h missing scope label: {total} "
                     f"(latest full sync{suffix})")

    backlog = data.get("backlog_net") or []
    if backlog:
        lines.append("Net backlog, opened − closed (+ = grew):")
        for b in backlog:
            lines.append(f"- {backlog_line(b['project'], b['net'], b.get('scope_label'))}")

    lines.append("Quota:")
    for u in data["usage"]:
        lines.append(f"- {u['platform']}: 5h {_pct(u['5h'])}, "
                     f"week {_pct(u['weekly'])}")
    if data.get("models") is not None:
        lines.append("Weekly model scorecard:")
        lines.extend(data["models"]["lines"])
    return "\n".join(lines)


def signed(n):
    """+3, −5 (U+2212 minus) or 0."""
    return f"+{n}" if n > 0 else f"\u2212{-n}" if n < 0 else "0"


def history_span(covered):
    """A short span like '9d' or '5h' for how much history a window has."""
    if covered >= timedelta(days=1):
        return f"{covered.days}d"
    return f"{int(covered.total_seconds() // 3600)}h"


def backlog_line(project, net, scope_label=None):
    """One digest line: `mahler: +3 / −5 / −12 (24h/7d/30d)` (mahler#1104)."""
    suffix = f" (label {scope_label} only)" if scope_label else ""
    if not net:
        return f"{project}: backlog history starts today{suffix}"
    parts = []
    for key in ("24h", "7d", "30d"):
        w = net[key]
        text = signed(w["net"])
        if not w["full"]:
            text += f" (only {history_span(w['covered'])} of history)"
        parts.append(text)
    return f"{project}: {' / '.join(parts)} (24h/7d/30d){suffix}"


def backlog_rows(led, cfg, now=None):
    """Per enabled project: {project, net, scope_label} from ledger snapshots only."""
    rows = []
    for name in cfg.get("projects", {}):
        pol = config.project_policy(cfg, name)
        if not pol.get("enabled", True):
            continue
        rows.append({"project": name, "net": led.backlog_net(name, now=now),
                     "scope_label": pol.get("scope_label")
                     if pol.get("scope") == "label" else None})
    return rows


# ---------- gating and the tick hook ----------

def should_send(led, local_now, hour=DEFAULT_HOUR):
    """True on the first tick at/after `hour` local that hasn't sent today."""
    today = local_now.date().isoformat()
    if local_now.hour < hour:
        return False
    return led.get_kv(KV_KEY) != today


def maybe_send(ctx):
    """Tick hook. Never raises — `mahler tick` must not break over a digest."""
    try:
        _maybe_send(ctx)
    except Exception as e:                       # noqa: BLE001 — any digest failure
        ctx.say(f"digest failed (continuing) — {e}")


def _maybe_send(ctx):
    if ctx.dry_run:
        return
    led, cfg = ctx.led, ctx.cfg
    hour = cfg.get("digest", {}).get("hour", DEFAULT_HOUR)
    local = _local_now()
    if not should_send(led, local, hour):
        return
    now = led.now()
    data = gather(led, cfg, since=now - timedelta(hours=24), now=now, local_now=local,
                  scorecard_rows=getattr(ctx, "scorecard_rows", None) if local.weekday() == 0 else None)
    body = format_digest(data)
    if notify.send(cfg, TITLE, body):
        if data.get("models") is not None:
            led.set_kv("weekly_model_scorecard", json.dumps(data["models"]["snapshot"]))
        led.set_kv(KV_KEY, local.date().isoformat())
        ctx.say(f"digest sent for {local.date().isoformat()}")
    else:
        ctx.say("digest: ntfy send failed — will retry next tick")


def weekly_models(led, cfg, rows=None):
    """Compare to the last successfully delivered weekly snapshot, not wall time."""
    from . import scorecard
    rows = scorecard.table(led, cfg) if rows is None else rows
    try:
        previous = json.loads(led.get_kv("weekly_model_scorecard") or "{}")
    except (ValueError, TypeError):
        previous = {}
    if not isinstance(previous, dict):
        previous = {}
    lines, snapshot = [], {}
    for role, size in sorted({(r["role"], r["size"]) for r in rows
                              if r["role"] in {"build", "plan"}},
                             key=lambda pair: (pair[0], pair[1] or "", pair[1] is not None)):
        best = scorecard.ranked(rows, role, size)[0]
        lines.append(f'- Top {role}/{size or "unknown size"}: {scorecard.summary(best)}')
    for row in rows:
        key = json.dumps(scorecard.identity(row))
        old = previous.get(key, {})
        snapshot[key] = {"good": row["status"] == "good", "dominated": row["dominated"]}
        name = f'{row["role"]}/{row["size"] or "unknown size"} · {row["model"] or "unknown model"} · {row["effort"] or "default"} ({row["platform"]})'
        if snapshot[key]["good"] and not old.get("good"):
            lines.append(f"- Newly good: {name}")
        if row["dominated"] and not old.get("dominated"):
            lines.append(f"- Newly dominated: {name}")
    unpriced = sorted({r["model"] or "unknown model" for r in rows if not r["priced"]})
    if unpriced:
        lines.append("- Unpriced models: " + ", ".join(unpriced))
    return {"lines": lines or ["- No attempts in this window."], "snapshot": snapshot}
