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
# The rest recognise a check of shipped work, however it is worded (mahler#2397, #2452).
# A step is optional only when every clause is positively recognised as looking at
# something or describing what to expect. Anything else stays required: a step kept by
# mistake costs one tick, and one hidden by mistake is never seen. To accept a new
# wording, add to what is recognised; never guess at a list of what isn't.
_MERGE_OBJECT = r"(?!\s+(?:the|this|that|it|an?|my|your|both|pr|prs|pull|branch|conflicts?)\b)(?!\s*#)"
_AFTER_MERGE = re.compile(          # when to look, not an instruction to merge
    r"\b(?:after|once)\s+(?:(?:the\s+)?(?:merge|merging|merged)|"
    r"(?:it|(?:this|the)(?:\s+(?:pr|pull\s+request|change|branch))?)\s+"
    r"(?:merges|(?:(?:is|has\s+been)\s+)?merged))\b" + _MERGE_OBJECT +
    r"(?:\s+(?:in)?to\s+(?:`main`|main\b))?", re.I)
_QUOTED = re.compile(r"`[^`]*`|\"[^\"]*\"|\u201c[^\u201d]*\u201d|\u2018[^\u2019]*\u2019|"
                     r"(?<!\w)'[^']*'(?!\w)")
_CHECK_WORD = re.compile(
    r"\b(?:confirm|check|verify|make\s+sure|see\s+(?:whether|if|that))\b", re.I)
_SHOULD = re.compile(r"\bshould\b", re.I)
_PLAY = re.compile(r"play\b(?!\s+(?:store|console)\b)", re.I)       # not Google Play
_END = r"(?=\s*(?:$|[,.;:!?)]|(?:and|then|or|but|to|in|on|from|at|after)\b))"
# Only a check may be repeated; "repeat the migration" is work.
_REPEATS = (r"repeat(?:\s+(?:on|in|at|from|with|for|using|across)\b|\s+(?:it|this|that)" + _END +
            r"|\s+(?:the\s+)?(?:same\s+|last\s+)?(?:check|test|thing)s?\b|" + _END + r")")
_REPEAT = re.compile(_REPEATS, re.I)
_OPEN = re.compile(r"open\b", re.I)
# What is rerun: everything up to the next clause or preposition, commands kept whole.
_RERUN = re.compile(
    r"re-?run\s+((?:`[^`]*`|[^`])*?)"
    r"(?=\s+(?:and|then|or|to|on|in|from|with|against|for|after|until)\b|[,.;:](?:\s|$)|$)",
    re.I)
_TEST_RUN = re.compile(             # `npm test`, "the smoke run"; not `launcher/install.sh`
    r"(?:^|\s)(?:the\s+)?`(?:(?:npm|pnpm|yarn)\s+(?:run\s+)?test[\w:]*|(?:python3?\s+-m\s+)?"
    r"(?:pytest|unittest)|python3?\s+tests/)[^`&;|]*`(?:\s+(?:command|run|suite))?$|"
    r"^(?:the\s+|all\s+(?:the\s+)?)?(?:(?:unit|smoke|full|whole|test)\s+)*"
    r"(?:tests?|suite|smoke|(?:test|suite|smoke)\s+runs?)$", re.I)

_DET = (r"(?:the|an?|this|that|these|those|each|every|all|both|any|its|their|your|my|"
        r"QUOTED|BACKTICKED|#?\d+)")
# Names of things: in a list, or on a menu path. Alone at the start of a clause they are
# recognised only where nothing follows for them to act on ("phone Sam", "title the page").
_THING = (
    r"(?:player|city|venue|title|subtitle|artist|album|song|playlist|library|settings|colou?r|"
    r"icon|button|row|column|header|footer|caption|heart|menu|tab|window|artwork|video|audio|"
    r"loudness|playback|loud|quiet|dark|left|right|top|bottom|phone|iphone|"
    r"ipad|android|ios|ipados|mac|macos|windows|web|desktop|tablet|browser|chrome|safari|"
    r"firefox|app|shows|tracks)s?")
_NAMED = (r"(?:" + _THING + r"(?=\s*(?:$|[,.;:!?)/]|(?:and|or|on|in|is|are|should|still)\b))|"
          r"(?:player|loud|dark|row)\s+(?!" + _DET + r"\b)\w+)")
# A place: where to look from. Every word must be a known one or a capitalised name.
_PLACE = re.compile(
    r"^(?i:on|in|from|with|using)\s+(?:(?:(?i:the|an?|your|either|both|new|latest|same|main|real|"
    r"physical|watch|page|screen|and|or|of|on|in|with|mode|beta|build|version|device|simulator|emulator|site|"
    r"console|home|turned|enabled|" + _THING + r")|(?:[A-Z][\w+&-]*|\d[\w.]*|QUOTED))(?=[\s,])\s*){1,10},\s*")
_LOOK = (
    r"(?:open|reopen|play|replay|scroll|swipe|zoom|hover|browse|go\s+(?:to|back|into)|navigate|"
    r"view|inspect|look|watch|listen|observe|read|note|compare|see|confirm|check|verify|"
    r"make\s+sure|test|wait|(?:go|step)\s+through\s+(?:a\s+few|some|several)|" + _REPEATS + r"|"
    r"(?:pause|resume)(?:\s+(?:it|playback|(?:the|a|any|that|this)\s+(?:show|track|song|video))\b|" +
    _END + r"))")
_LOOKING = (
    r"(?:opening|reopening|playing|replaying|scrolling|swiping|zooming|"
    r"browsing|going|navigating|viewing|looking|watching|listening|checking|waiting)")
# Tapping counts as looking only for something that shows more, never a button's name.
_TAP = (
    r"(?:long-press\s+(?:it|them|one)\b|(?:tap|click|press|long-press)\s+(?:on\s+)?(?:"
    r"(?:(?:the|an?|any|first|second|next|previous|same|now|playing)\s+)*"
    r"(?:play|heart|tab|row|card|show|track|song|album|artist|title|artwork|image|header)s?" + _END +
    r"))")
_EXPECTED = (       # after "should": what the app does, not the owner
    r"(?:survive|(?:appear|disappear|stay|remain|persist|match|work|succeed|return|play|pause|"
    r"resume|render)(?!\s+" + _DET + r"\b))")
_DESCRIBES = (
    r"(?:(?:it|they|there|he|she|nothing|none|no|not|whether|which|who|so\s+that|"
    r"with\s+(?:no|the|its|their)|without\s+(?:an?|any)|is|are|was|were|has|can|will|does|"
    r"doesn't|isn't|aren't|should|" + _DET + r")\b(?!\s*$)|"
    r"(?!(?:\w*(?:seed|embed|ceed|feed|need|speed|weed|heed|breed|bleed)|shed|shred|wed|bed|led)\b)"
    r"\w{2,}ed\b|"
    # "grows and changes": an instruction almost never ends in a single s
    r"(?!(?:\w*(?:ss|us|ways|wards|times)|perhaps|yes|besides)\b)\w{2,}s\b)")
_CLAUSE = re.compile(
    r"(?P<sep>[,:;(]\s*|\s+[-\u2013\u2014+&/|]\s+|\s*(?:\u2192|->|>)\s*|"
    r"\b(?:and|or|then|but|so(?!\s+that)|plus|afterwards)\b,?\s*)"
    r"(?=(?P<rest>\S.*))", re.I)
_ACTS = re.compile(                 # an instruction no clause boundary gives away
    r"\b(?:must|needs?|needed|have\s+to|has\s+to|having\s+to|remember|forget|ensure|requires?|"
    r"required|please|otherwise|unless|if\s+(?:not|so|it|they|that|this|there)|let|ask|tell)\b(?!\s+when)|"
    r"\b(?:once|after|when|until|before|while|as|and)\s+you\b|"
    r"\byou(?!r|(?:\s+can|'ll|\s+will)?\s+(?:also\s+|still\s+)?(?:see|tell|hear|notice|feel|like)\b|"
    r"(?:'ve|\s+have|\s+had)?\s+(?:also\s+)?(?!need)\w+ed\b)|"
    r"\b(?:by|before|after|without|while|upon|try|via)\s+(?!" + _LOOKING + r"\b)\w+ing\b|"
    r"\bto\s+(?!" + _LOOK + r"\b|" + _DET + r"\b|" + _THING + r"\b|normal\b|be\b|(?-i:[A-Z])|\d)\w|"
    # Said without the comma that would mark it: "Open Settings turn on ...".
    r"\b(?:turn|(?:un|re)?install|enable|disable|delete|remove|paste|enter)\b|"
    r"\b(?:open|reopen|go\s+to|visit)\s+(?:\w+\s+){0,3}?(?:account|ticket|issue|pr|pull\s+request|port|case)\b|"
    r"\bcheck\s+(?:in|out|off|with)\b|\bcheck\b[^,.;:]*?\b(?:box|checkbox)\b|"
    r"\b(?:confirm|verify)\s+your\b|\bgo\s+(?:ahead|and)\b|\bplay\s+(?:store|console)\b|"
    r"\b(?:QUOTED|BACKTICKED)\s+(?:the|an?|your|it)\b|"
    r"\btop(?:ping)?\s+up\b|\b(?:left|right|double|middle)[\s-]+click|\balways\b|"
    r"\bthrough\b[^,.;:]*?\b(?:set-?up|wizard|installer|onboarding)\b|"
    r"\bopen\s+up\b|\b(?:re)?open\s+(?:[^\s,.;:]+\s+){0,4}?(?:installer|updater|set-?up|wizard)\b|"
    # "Open the beta to all testers", but "Open the app to the Library".
    r"\bopen\b(?:(?!\b(?:and|then)\b)[^,.;:])*?\sto\s+(?!" + _LOOK + r"\b|"
    r"(?:(?:the|an?|its|your)\s+)?(?:\w+\s+)?(?:" + _THING + r"|page|screen|view|section|item|"
    r"QUOTED|BACKTICKED)\b)|"
    r"\bopen\b(?:(?!\b(?:and|then)\b)[^,.;:])*?\sfor\s+(?:(?-i:[A-Z]\w+(?=\s*(?:$|[,.;:]|and\b)))|"
    r"(?:\w+\s+){0,2}(?:testers?|users?|everyone|anyone|people|public|team|customers?|staff|"
    r"guests?|members?|reviewers?|friends?|family)\b)|"
    # "confirm the transfer" gives consent; "confirm the track plays" looks.
    r"\bconfirm(?:\s+(?!\w*(?:s|ed)\b)\w+){1,4}(?=\s*(?:$|[.;:!?)]|"
    r",(?!\s+[^.;:]*?\band\s+(?!(?:then|" + _LOOK + r")\b)[^,.;:]*\b(?:shows?|renders?|match)\b)|"
    r"(?:and|then|but)\b))", re.I)
# A command given on its own is an instruction to run it.
_COMMAND = re.compile(
    r"BACKTICKED(?=\s*(?:$|[,.;:!?)&|]|(?:and|then|or|but|on|in|from|with|at|to|for|as|again|"
    r"twice|once)\b))")
_INSTALLS = re.compile(r"\b(?:re)?open\s+(?:the\s+)?[`\"\u201c]?[^`\"\u201d]*"
                       r"\.(?:dmg|pkg|msi|exe|apk|sh|command)\b", re.I)


def _prose(text):
    """The step with its quoted text replaced, keeping how each quotation ended."""
    def placeholder(m):
        name = "BACKTICKED" if m[0].startswith("`") else "QUOTED"
        return name + (m[0][-2] if m[0][-2:-1] in tuple(".!?") else "")
    return _QUOTED.sub(placeholder, text)


def _only_looks(prose):
    """Whether every clause of a step, free of quoted text, looks or describes."""
    prose = re.sub(r"\b(?:e\.g|i\.e)\.,?", "", prose, flags=re.I)
    prose = re.sub(r"\*+|(?<!\w)_+|_+(?!\w)", "", prose).replace("\u2019", "'")
    if len(prose) > 2000 or _ACTS.search(prose):       # nobody writes a check that long
        return False
    for index, sentence in enumerate(re.split(r"(?<=[.;!?])\)*\s+", prose.strip())):
        ordered = False
        # The caller recognised how the step itself opens; every later sentence must too.
        clauses = [("", 0, sentence)] if index else []
        clauses += [(m["sep"], m.start(), m["rest"]) for m in _CLAUSE.finditer(sentence)]
        for sep, start, rest in clauses:
            sep = sep.strip().lower()
            if sep != "(" and _COMMAND.match(rest):
                return False
            sep = sep.strip(" ,")
            if not re.match(r"\w|#", rest):
                continue                                # punctuation, or another separator
            ordered = ordered or sep in ("then", "afterwards")
            if _CLAUSE.match(rest):                     # "and then ...": judge what comes last
                continue
            known = [_LOOK, _TAP, _DESCRIBES]
            if not ordered:
                known.append(_NAMED)
                if _SHOULD.search(sentence[:start]):
                    known.append(_EXPECTED)
            if sep in ("\u2192", "->", ">"):
                known = [_THING]
            ordered = False
            if not re.match(r"(?:also\s+|still\s+)?(?:" + "|".join(known) + r")(?![\w-])", rest, re.I):
                return False
    return True


def _is_check(text):
    """Whether an untagged step only checks shipped work (D10, D57)."""
    text = _AFTER_MERGE.sub("", text)
    if _KEEP_REQUIRED.search(text) or _INSTALLS.search(text):
        return False
    text = _PLACE.sub("", _bare(text), count=1)
    prose = _prose(text)
    if not _only_looks(prose):
        return False
    if _VERIFY_START.match(text):
        return True
    checks = bool(_CHECK_WORD.search(prose))
    if _PLAY.match(text):
        return checks or bool(_SHOULD.search(prose))
    if not checks:
        return False
    if _REPEAT.match(text) or _OPEN.match(text):
        return True
    rerun = _RERUN.match(text)
    return bool(rerun and _TEST_RUN.search(rerun[1]))


def _bare(text):
    return text.lstrip(" ,")


def _repeats(text):
    return not _OPTIONAL.match(text) and bool(_REPEAT.match(_PLACE.sub("", _bare(text), count=1)))


def _follows_previous(text):
    """A bare "Repeat with ..." says nothing itself: it is whatever the step before it is."""
    if _OPTIONAL.match(text) or _REQUIRED.match(text) or _KEEP_REQUIRED.search(text):
        return False
    prose = _prose(_PLACE.sub("", _bare(text), count=1))
    return bool(_REPEAT.match(prose) and not _CHECK_WORD.search(prose) and _only_looks(prose)
                # "Repeat steps 1 and 2" points further back than one step.
                and not re.search(r"\b(?:steps?|above|all|both|everything|earlier)\b|\b\d+\b", prose, re.I))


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
        if _follows_previous(step) or (optional and _repeats(step)):
            # An earlier required step (an install, say) may need repeating too.
            optional = bool(out or optional) and all(earlier for earlier, _ in out)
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
