"""Handoff board sync (mahler#1878): one forward-moving Trello card per root ask.

GitHub stays authoritative; the ledger (`trello_cards` plus one KV row per root) is the
synchronisation memory. Only cards whose ID is mapped in the ledger are ever read as
Mahler state or edited; adoption of an uncertain create requires Mahler's exact issue
marker. Every failure is contained here and reported without credentials.
"""
import datetime
import json
import re
from datetime import timedelta

from . import config, redact, trello
from .ledger import iso, parse

ORDER = ("In flight", "Stuck", "Your move", "Done")
FINISHED = ("shipped", "done")
IN_FLIGHT = ("inbox", "ready", "working", "verifying", "waiting", "parent")
STUCK_STATES = ("needs_you", "failed")
OWNER_WAIT_CAUSES = ("review_nonconvergent",)
PING_LISTS = ("Stuck", "Your move")
CHECKLIST = "Your steps"
RECENT = timedelta(hours=48)
MAX_FAILURES = 3


def _key(project, n):
    return f"handoff:{project}#{n}"


def _load(led, project, n):
    try:
        rec = json.loads(led.get_kv(_key(project, n)) or "null")
    except ValueError:
        rec = None
    return rec if isinstance(rec, dict) else {}


def _save(led, project, n, rec):
    led.set_kv(_key(project, n), json.dumps(rec))


def marker(url):
    return f"Mahler issue: {url}"


def _descendants(items, root):
    kids = {}
    for it in items:
        if it["parent"] is not None:
            kids.setdefault(it["parent"], []).append(it)
    out, seen, todo = [], {root}, [root]
    while todo:
        for kid in kids.get(todo.pop(), []):
            if kid["number"] not in seen:
                seen.add(kid["number"])
                out.append(kid)
                todo.append(kid["number"])
    return sorted(out, key=lambda it: it["number"])


OPTIONAL_TAG = "(optional)"
_OPTIONAL = re.compile(
    r"(?:\(optional\)|\[optional\]|\**optional(?:\s+(?:uat|check|test))?\**\s*:\**|\**optional\**\s+[-\u2013\u2014])\s*", re.I)
_REQUIRED = re.compile(
    r"(?:\(required\)|\[required\]|\**required\**\s*:\**|\**required\**\s+[-\u2013\u2014])\s*", re.I)
UNREADABLE_STEP = ("The builder's manual steps could not be parsed; "
                   "see the run log if you want them")
# D10 retired manual UAT: a step that only verifies shipped work is optional (mahler#2099).
_VERIFY_START = re.compile(
    r"(?:check|confirm|verify|play-?test|try|test|run\s+tests?|read\s+the\s+diagnostics\s+line|"
    r"post\s+before/after\s+timings|look\s+at|observe)\b", re.I)
_KEEP_REQUIRED = re.compile(
    r"credential|secret|token|password|api[\s_-]?key|\b2fa\b|payment|\bpay\b|billing|deploy|"
    r"release|publish|push|permission|full disk access|\bgrant|approv|decid|decision|"
    r"sign[\s-]?in|log[\s-]?in|\.env\b|\bdns\b|upload|merge", re.I)
# The rest recognise a check worded another way (mahler#2397). They only ever read a
# stripped copy of the step; anything they don't recognise stays required.
_AFTER_MERGE = re.compile(          # when to look, not an instruction to merge
    r"\b(?:after|once)\s+(?:(?:it|(?:this|the)(?:\s+(?:pr|pull\s+request|change|branch))?)\s+)?"
    r"(?:(?:is|has\s+been)\s+)?(?:merge[sd]?|merging)\b(?!\s+conflict)"
    r"(?:\s+(?:in)?to\s+(?:`main`|main\b))?", re.I)
_PLACE = re.compile(r"^(?=[^,]{1,80},)(?:on|in|from|with|using)\s[^,.;:]+,\s*", re.I)
_QUOTED = re.compile(r"`[^`]*`|\"[^\"]*\"|\u201c[^\u201d]*\u201d|\u2018[^\u2019]*\u2019|"
                     r"(?<!\w)'[^']*'(?!\w)")
_CHECK_WORD = re.compile(
    r"\b(?:confirm|check|verify|make\s+sure|see\s+(?:whether|if|that))\b", re.I)
_SHOULD = re.compile(r"\bshould\b", re.I)
_PLAY = re.compile(r"play\b(?!\s+(?:store|console)\b)", re.I)       # not Google Play
_REPEAT = re.compile(r"repeat\b", re.I)
_OPEN = re.compile(r"open\b", re.I)
_CHANGE_VERBS = (r"(?:enter|save|set|add|remove|delete|enable|disable|install|paste|copy|"
                 r"create|choose|pick|select|submit|change|update|replace|restart|"
                 r"toggle|type|fill|reset|rename|move|run|uninstall|upgrade|connect|disconnect|"
                 r"unlink|authori[sz]e|accept|invite|assign|configure|edit|write|import|export|"
                 r"download|reboot|rotate|send|post|reply|register|subscribe|cancel|clear|"
                 r"turn\s+(?:[^\s,.;:]+\s+){0,6}?(?:on|off))\b")
# An instruction starts a clause, perhaps after a place: "and in Settings enable ...".
_CHANGE = re.compile(
    r"(?:^|[.,;:!?()&\u2013\u2014\u2192>]|\s-\s|\b(?:and|then|or|to)\b)[\s*_]*"
    r"(?:(?:on|in|from|with|using|under|at)\s+(?:[^\s,.;:]+\s+){1,6}?)?"
    r"(?:(?:then|also|please|now|just|first|\w+ly)\s+)*[*_]*"
    r"(?:(?:tap|click|press|hit)\s+(?:on\s+)?(?:the\s+)?[*_]*)?" + _CHANGE_VERBS, re.I)
# The verb list can't be complete, so a clause must also open with a word known to be
# looking around or describing. Any other opening may be an owner action: stay required.
_CLAUSE = re.compile(
    r"(?P<sep>^(?:then,?\s+)?|[,:]\s+(?:and\s+)?(?:then,?\s+)?|\s+and\s+(?:then\s+)?|"
    r"\s+then\s+|\s+[-\u2013\u2014]\s+)[*_]*(?P<rest>\w.*)", re.I)
_HARMLESS = re.compile(
    r"(?:open|reopen|play|replay|repeat|re-?run|pause|resume|close|skip|seek|wait|scroll|swipe|"
    r"zoom|hover|browse|go|navigate|return|back|visit|view|inspect|step|look|watch|listen|"
    r"observe|read|note|compare|see|confirm|check|verify|make\s+sure|long-press|"
    r"(?:tap|click|press)(?!\s+(?:on\s+)?QUOTED)|"
    r"whether|if|that|when|while|the|an?|this|these|each|every|all|it|its|they|there|you|your|"
    r"QUOTED|\d+)\b", re.I)
_EXPECTS = re.compile(_CHECK_WORD.pattern + r"|\bshould\b", re.I)
_RELATIVE = re.compile(r"\b(?:that|which|who)\b", re.I)
# What is rerun: everything up to the next clause or preposition, commands kept whole.
_RERUN = re.compile(
    r"re-?run\s+((?:`[^`]*`|[^`])*?)"
    r"(?=\s+(?:and|then|or|to|on|in|from|with|against|for|after|until)\b|[,.;:](?:\s|$)|$)",
    re.I)
_TEST_RUN = re.compile(             # `npm test`, "the smoke run"; not `launcher/install.sh`
    r"(?<![\w.-])(?:unit|py)?tests?(?![\w-])[^`]*`(?:\s+(?:command|run|suite))?$|"
    r"(?<![\w.-])(?:suite|smoke)(?![\w-])[^`]*`(?:\s+(?:command|run|suite))?$|"
    r"\b(?:(?:unit)?tests?|suite|smoke|(?:test|suite|smoke)\s+runs?)[*_]*$", re.I)


def _may_instruct(prose):
    """Whether a check, already free of quoted text, may also ask the owner to act."""
    if len(prose) > 2000 or _CHANGE.search(prose):   # nobody writes a check that long
        return True
    for sentence in re.split(r"(?<=[.;!?])\s+", re.sub(r"\b(?:e\.g|i\.e)\.", "", prose, flags=re.I)):
        at = 0
        while m := _CLAUSE.search(sentence, at):
            at = m.start("rest") + 1
            if _HARMLESS.match(m["rest"]):
                continue
            before, then = sentence[:m.start()], "then" in m["sep"].lower()
            # "confirm the cards and table render": what to expect, not what to do.
            if _EXPECTS.search(before) and not then:
                continue
            if _RELATIVE.search(before) and m["sep"].strip().lower() == "and":
                continue                        # "that mixes quiet and loud tracks"
            return True
    return False


def _matching_copy(text):
    """The step without merge timing or a leading place, or None if it must stay required."""
    text = _AFTER_MERGE.sub("", text)
    if _KEEP_REQUIRED.search(text):
        return None
    return _PLACE.sub("", text.lstrip(" ,"), count=1)


def _is_check(text):
    """Whether an untagged step only checks shipped work (D10, D57)."""
    text = _matching_copy(text)
    if text is None:
        return False
    if _VERIFY_START.match(text):
        return True
    prose = _QUOTED.sub("QUOTED", text)
    if _may_instruct(prose):
        return False
    checks = bool(_CHECK_WORD.search(prose))
    if _PLAY.match(text):
        return checks or bool(_SHOULD.search(prose))
    if not checks:
        return False
    if _REPEAT.match(text) or _OPEN.match(text):
        return True
    rerun = _RERUN.match(text)
    return bool(rerun and _TEST_RUN.search(rerun[1])
                and not re.search(r"\b(?!run\b)" + _CHANGE_VERBS, rerun[1], re.I))


def _follows_previous(text):
    """A bare "Repeat with ..." says nothing itself: it is whatever the step before it is."""
    if _OPTIONAL.match(text) or _REQUIRED.match(text):
        return False
    text = _matching_copy(text)
    if text is None or not _REPEAT.match(text):
        return False
    prose = _QUOTED.sub("QUOTED", text)
    return not _CHECK_WORD.search(prose) and not _may_instruct(prose)


def classify_step(text):
    """Return (optional, text) for one manual step (mahler#2065).

    A step is required unless tagged optional or it is verification-only (D10) with no
    keep-required marker: an untagged step may be a secret or a deploy. The text comes
    back in the builder's words, without its tag.
    """
    text = text.strip()
    m = _OPTIONAL.match(text)
    if m and text[m.end():].strip():
        return True, text[m.end():].strip()
    m = _REQUIRED.match(text)
    if m and text[m.end():].strip():
        return False, text[m.end():].strip()
    return _is_check(text), text


def normalize_step(text):
    """Classify and re-emit one step, preserving explicit required intent.

    Optional steps keep the `(optional)` prefix. A step that arrived with an
    explicit required tag (`(required)`, `[required]`, `**Required:**`) keeps
    a canonical `(required)` tag: handoff re-classifies every stored step, so
    stripping the tag here would let the verification-only detector demote a
    required owner action (mahler#2099). Untagged steps keep their bare text.
    """
    optional, body = classify_step(text)
    if optional:
        return f"{OPTIONAL_TAG} {body}"
    if _REQUIRED.match(text):
        return f"(required) {body}"
    return body


def _classified(item):
    text = item["manual_steps"] or ""
    steps = [m[1].strip() for line in text.splitlines()
             if (m := re.fullmatch(r"\d+\.\s+(\S.*)", line.strip()))]
    if not steps and text.strip().startswith("The builder's manual-steps section could not"):
        return [(True, UNREADABLE_STEP)]           # finalize.MANUAL_STEPS_UNREADABLE
    out = []
    for step in steps:
        optional, body = classify_step(step)
        if not optional and out and _follows_previous(step):
            optional = out[-1][0]
        out.append((optional, body))
    return out


def steps_of(item):
    """Required steps only: these, and only these, put a card in Your move."""
    return [s for optional, s in _classified(item) if not optional]


def optional_steps_of(item):
    return [s for optional, s in _classified(item) if optional]


def _gather(root, descendants, fn):
    out = []
    for it in sorted([root, *descendants], key=lambda i: i["number"]):
        if it["state"] in FINISHED:
            out += [f"#{it['number']}: {s}" for s in fn(it)]
    return out


def combined_steps(root, descendants):
    return _gather(root, descendants, steps_of)


def combined_optional(root, descendants):
    return _gather(root, descendants, optional_steps_of)


def _one_line(text, limit=200):
    return redact.redact(re.sub(r"\s+", " ", text or "").strip())[:limit]


def _owner_wait(led, item):
    try:
        rec = json.loads(led.get_kv(f"wait:{item['project']}#{item['number']}") or "null")
    except ValueError:
        rec = None
    return isinstance(rec, dict) and (rec.get("owner") or rec.get("cause") in OWNER_WAIT_CAUSES)


def _need(item):
    return _one_line(item["question"] or item["summary"] or item["title"]
                     or f"{item['project']}#{item['number']} needs you")


def desired(led, root, descendants):
    """Return (list_name, need_line_or_None, checklist_steps) for one root."""
    state = root["state"]
    if state in FINISHED:
        steps = combined_steps(root, descendants)
        return ("Your move" if steps else "Done"), None, steps
    if state in STUCK_STATES or (state == "waiting" and _owner_wait(led, root)):
        return "Stuck", _need(root), []
    if state == "parent":
        for kid in descendants:
            if kid["state"] in STUCK_STATES or (kid["state"] == "waiting" and _owner_wait(led, kid)):
                return "Stuck", f"#{kid['number']}: {_need(kid)}", []
    return "In flight", None, []


def render(ctx, root, descendants, need):
    url = ctx.url(root["project"], root["number"])
    lines = []
    if need:
        lines.append(f"Needs you: {need}")
    if descendants:
        done = sum(1 for d in descendants if d["state"] in FINISHED)
        lines.append(f"Progress: {done}/{len(descendants)}")
    if root["state"] in FINISHED:
        optional = combined_optional(root, descendants)
        if optional:
            lines.append("Optional checks (nothing waits on these):")
            lines += [f"- {_one_line(s, 300)}" for s in optional]
    lines.append(marker(url))
    name = _one_line(root["title"] or f"#{root['number']}", 150)
    return f"{name} ({root['project']}#{root['number']})", "\n".join(lines)


def _eligible(ctx, root, descendants, now):
    if root["state"] == "parked":
        return False
    if root["state"] not in FINISHED:
        return True
    if combined_steps(root, descendants) or combined_optional(root, descendants):
        return True
    changed = parse(root["state_changed_at"]) if root["state_changed_at"] else None
    return bool(changed and now - changed <= RECENT)


def _adopt_or_create(ctx, client, root, want, name, desc):
    led, project, n = ctx.led, root["project"], root["number"]
    pending = f"handoff_create:{project}#{n}"
    if led.get_kv(pending):
        found = None
        for list_name in ORDER:
            for card in client.list_cards(list_name):
                if marker(ctx.url(project, n)) in (card.get("desc") or "").splitlines():
                    found = found or card
        if found:
            led.set_kv(pending, "")
            return led.remember_trello_card(project, n, found["id"]), None
    led.set_kv(pending, iso(led.now()))
    card = client.create_card(want, name, desc)
    card_id = led.remember_trello_card(project, n, card["id"])
    led.set_kv(pending, "")
    return card_id, want


def _ping(ctx, root, want, need):
    project, n = root["project"], root["number"]
    if want == "Stuck":
        ctx.ping(f"Stuck — {project} #{n}", need or root["title"] or "", project, n,
                 priority="high", tags="warning", console=True)
    else:
        ctx.ping(f"Your move — {project} #{n}", root["title"] or "", project, n,
                 priority="high", tags="bell", console=True)


def _sync_checklist(client, card_id, steps, checklists=None):
    if checklists is None:
        checklists = client.get_checklists(card_id)
    existing = [c for c in checklists if c.get("name") == CHECKLIST]
    have = [[i.get("name") for i in c.get("checkItems") or []] for c in existing]
    if len(existing) == 1 and have[0] == steps:
        return
    for checklist in existing:
        client.delete_checklist(card_id, checklist["id"])
    checklist = client.create_checklist(card_id, CHECKLIST)
    for step in steps:
        client.add_check_item(card_id, checklist["id"], step)


def _steps_all_checked(client, card_id, steps, checklists=None):
    """True when the card's one Your steps checklist lists exactly these steps, all ticked."""
    if checklists is None:
        checklists = client.get_checklists(card_id)
    existing = [c for c in checklists if c.get("name") == CHECKLIST]
    if len(existing) != 1:
        return False
    items = existing[0].get("checkItems") or []
    return ([i.get("name") for i in items] == steps
            and all(i.get("state") == "complete" for i in items))


def _owner_moved_back(ctx, root, current):
    """A backward card move is the owner saying something is wrong: raise it as needs-you."""
    if root["state"] == "needs_you":
        return
    question = (f"The Handoff card was moved back to {current} by hand. "
                "What is wrong, and what should happen next?")
    ctx.led.set_state(root["project"], root["number"], "needs_you",
                      "owner moved the Handoff card backward",
                      question=question, options="[]")


SNAPSHOT_LIMIT = 1000        # Trello's page cap: a full page may be truncated


def _snapshot(client):
    """Every open card on the four lists, by ID, or None to read cards one by one.

    A few list reads replace one read per mapped card, which grew with history
    (mahler#2333). A mapped card that is absent is archived, deleted or off these
    lists: there is nothing to do for it.
    """
    cards = {}
    try:
        for list_name in ORDER:
            page = client.list_cards(list_name)
            if len(page) >= SNAPSHOT_LIMIT:
                return None
            cards.update({card["id"]: dict(card) for card in page})
    except Exception:
        return None
    return cards


def reconcile_root(ctx, client, root, items, snapshot=None):
    led, project, n = ctx.led, root["project"], root["number"]
    descendants = _descendants(items, n)
    want, need, steps = desired(led, root, descendants)
    name, desc = render(ctx, root, descendants, need)
    card_id = led.trello_card(project, n)
    rec = _load(led, project, n)
    if card_id is None:
        if not _eligible(ctx, root, descendants, led.now()):
            return
        card_id, created = _adopt_or_create(ctx, client, root, want, name, desc)
        if created:
            rec = {"list": want}
            _save(led, project, n, rec)
            if want in PING_LISTS:
                _ping(ctx, root, want, need)
            if steps:
                _sync_checklist(client, card_id, steps)
            return
        rec = {"list": None, "expect": None}
    if snapshot is None or rec.get("list") is None:
        card = client.get_card(card_id)          # no snapshot, or newer than it
    else:
        card = snapshot.get(card_id)
        if card is None:
            return
    if card.get("closed"):
        return                                   # archived: leave it alone
    names = {v: k for k, v in client.lists.items()}
    current = names.get(card.get("idList"))
    if current is None:
        return
    last, pin = rec.get("list"), rec.get("pin")
    if last is not None and current != last:
        if current == rec.get("expect"):
            rec["list"] = last = current          # our own move whose bookkeeping was lost
            if current in PING_LISTS:
                _save(led, project, n, rec)
                _ping(ctx, root, current, need)
        else:                                     # owner moved it
            if ORDER.index(current) < ORDER.index(last):
                _owner_moved_back(ctx, root, current)
            rec["list"], rec["pin"] = current, current
            rec.pop("expect", None)
            _save(led, project, n, rec)
            return
    checklists = card.get("checklists")           # listed with Your move cards
    if want == "Your move" and current == "Your move" and steps:
        if _steps_all_checked(client, card_id, steps, checklists):
            want = "Done"                         # owner ticked every required step
    pin = rec.get("pin")
    if pin and ORDER.index(want) <= ORDER.index(pin):
        want = current                            # stay where the owner put it
    elif pin:
        rec.pop("pin", None)
    if ORDER.index(want) < ORDER.index(current):
        want = current                            # Mahler never moves a card backward
    if card.get("name") != name or card.get("desc") != desc:
        client.update_card(card_id, name=name, desc=desc)
    if want != current:
        rec.update(list=last or current, expect=want)
        _save(led, project, n, rec)
        client.move_card(card_id, want)
        rec.update(list=want)
        rec.pop("expect", None)
        _save(led, project, n, rec)
        if want in PING_LISTS:
            _ping(ctx, root, want, need)
    else:
        rec.update(list=current)
        _save(led, project, n, rec)
    if want == "Your move" and steps:
        _sync_checklist(client, card_id, steps, checklists)


ARCHIVE_KEY = "handoff_done_archived_month"
ARCHIVE_ROUNDS = 5          # list-then-archive rounds per tick
ARCHIVE_BATCH = 50          # cards archived per round


def _today():
    return datetime.date.today()      # local calendar; tests patch this


def archive_done(ctx, client):
    """Monthly Done clearing (#1879): the only operation that touches non-Mahler cards.

    Runs on the first tick seen in each local month. The month is recorded only after
    the Done list enumerates empty, so a failure or a bounded partial sweep retries.
    """
    month = _today().strftime("%Y-%m")
    if ctx.led.get_kv(ARCHIVE_KEY) == month:
        return
    client.resolve()
    skipped = set()
    for _ in range(ARCHIVE_ROUNDS):
        cards = client.list_cards("Done")
        if not cards:
            ctx.led.set_kv(ARCHIVE_KEY, month)
            return
        pending = [card for card in cards if card["id"] not in skipped]
        if not pending:
            ctx.say("handoff: Done archival continues next tick")
            return
        for card in pending[:ARCHIVE_BATCH]:
            try:
                client.archive_card(card["id"])
            except trello.TrelloError as err:
                if "HTTP 404" not in str(err):     # already gone: nothing to archive
                    skipped.add(card["id"])
                    message = str(err)
                    ctx.say(f"handoff: Done card {card['id']} archival failed — "
                            f"{_one_line(message)}")
    ctx.say("handoff: Done archival continues next tick")


def reconcile(ctx, projects):
    """Tick pass: never raises, never touches an unmapped card."""
    if ctx.dry_run:
        return
    try:
        policy = config.trello_policy(ctx.cfg)
        if policy is None:
            return
        client = getattr(ctx, "trello_client", None) or trello.Client(
            policy, write_recorder=ctx.led.record_trello_write)
        client.resolve()
    except Exception as err:
        ctx.say(f"handoff: Trello unavailable — {_one_line(str(err))}")
        return
    try:
        archive_done(ctx, client)
    except Exception as err:
        ctx.say(f"handoff: Done archival will retry — {_one_line(str(err))}")
    failures, snapshot, listed = 0, None, False
    for project in projects:
        name = project["name"]
        items = ctx.led.items(name)
        for root in items:
            if root["parent"] is not None:
                continue
            if not listed and ctx.led.trello_card(name, root["number"]) is not None:
                snapshot, listed = _snapshot(client), True
            try:
                reconcile_root(ctx, client, root, items, snapshot)
                failures = 0
            except Exception as err:
                failures += 1
                ctx.say(f"handoff: {name}#{root['number']} not synced — "
                        f"{_one_line(str(err))}")
                if failures >= MAX_FAILURES:
                    ctx.say("handoff: stopping this pass after repeated Trello failures")
                    return
