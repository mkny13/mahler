"""Handoff board sync (mahler#1878): one forward-moving Trello card per root ask.

GitHub stays authoritative; the ledger (`trello_cards` plus one KV row per root) is the
synchronisation memory. Only cards whose ID is mapped in the ledger are ever read as
Mahler state or edited; adoption of an uncertain create requires Mahler's exact issue
marker. Every failure is contained here and reported without credentials.
"""
import contextlib
import datetime
import json
import re
from datetime import timedelta

from . import config, issue_drafts, redact, trello
from .gh import dependency_target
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
LINK_RECHECK = timedelta(minutes=30)      # how long one answer about a linked issue is kept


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
_SIGNED_IN_ASIDE = re.compile(
    r"\(\s*signed\s+in\s+to\s+the\s+same\s+(?:Google\s+)?account"
    r"(?:\s+in\s+the\s+browser)?\s*\)", re.I)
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
    r"date|venue|text|card|result|screen|age|health|word|"
    r"loudness|playback|loud|quiet|dark|left|right|top|bottom|phone|iphone|"
    r"ipad|android|ios|ipados|mac|macos|windows|web|desktop|tablet|browser|chrome|safari|"
    r"firefox|app|show|track)s?")
_NAMED = (r"(?:" + _THING + r"(?=\s*(?:$|[,.;:!?)/]|(?:and|or|on|in|is|are|should|still|text|word|screens?)\b))|"
          r"(?:player|loud|dark|row)\s+(?!" + _DET + r"\b)\w+|"
          r"in\s+progress\s+artist\b|on\s+the\s+full\s+now\s+playing\s+screen\b)")
# A place: where to look from. Every word must be a known one or a capitalised name.
_PLACE = re.compile(
    r"^(?i:on|in|from|with|using)\s+(?:(?:(?i:the|an?|your|either|both|new|latest|same|main|real|"
    r"physical|watch|page|screen|and|or|of|on|in|with|mode|beta|build|version|device|simulator|emulator|site|"
    r"console|home|turned|enabled|" + _THING + r")|(?:[A-Z][\w+&-]*|\d[\w.]*|QUOTED))(?=[\s,])\s*){1,10},\s*")
_LOOK = (
    r"(?:open|reopen|play|replay|scroll|swipe|zoom|hover|browse|go\s+(?:to|back|into)|navigate|"
    r"view|inspect|look|watch|listen|observe|read|note|compare|see|confirm|check|verify|"
    r"make\s+sure|test|wait|load\s+(?:a|the)\s+(?:late\s+)?save|"
    r"(?:go|step)\s+through\s+(?:a\s+few|some|several)|" + _REPEATS + r"|"
    r"(?:pause|resume)(?:\s+(?:it|playback|(?:the|a|any|that|this)\s+(?:show|track|song|video))\b|" +
    _END + r"))")
_LOOKING = (
    r"(?:opening|reopening|playing|replaying|scrolling|swiping|zooming|"
    r"browsing|going|navigating|viewing|looking|watching|listening|checking|waiting)")
# Tapping counts as looking only for something that shows more, never a button's name.
_TAP = (
    r"(?:long-press\s+(?:it|them|one)\b|(?:tap|click|press|long-press)\s+(?:on\s+)?(?:"
    r"(?:(?:the|an?|any|first|second|next|previous|same|now|playing)\s+)*"
    r"(?:play|heart|tab|row|card|show|track|song|album|artist|date|venue|title|artwork|image|header)s?" + _END +
    r"|a\s+link\s+inside\s+(?:a|the)\s+"
    r"(?:[A-Z][\w-]*\s+){0,5}(?:row|card|result)\b" +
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
# These bounded journeys name actions whose objects make them tests, not deployment work.
_JOURNEY = re.compile(
    r"(?:run\s+`npm start`\s+from\s+the\s+main\s+checkout\s+and\s+make,\s*undo,"
    r"\s*and\s+repair\s+a\s+few\s+picks\s+against\s+`[\w.-]+\.js`"
    r"|reload\s+the\s+unpacked\s+Chrome\s+extension\s+from\s+the\s+main\s+checkout's\s+"
    r"`[\w./-]+/`\s+directory\s+and\s+run\s+a\s+practice\s+draft"
    r"(?:\s*\(jsdom\s+tests\s+do\s+not\s+prove\s+the\s+real\s+ESPN/Yahoo\s+draft\s+room\))?"
    r"|run\s+the\s+UI\s+tests\s+through\s+`mahler desktop run`\s+and\s+then\s+"
    r"`scripts/smoke/run-smoke\.sh`(?:\s+and\s+confirm\s+they\s+pass)?"
    r"|on\s+your\s+phone\s*,\s*open\s+a\s+collection,\s*tap\s+\*\*Add\s+from\s+Google\s+Photos\*\*,"
    r"\s*pick\s+a\s+few\s+photos,\s*and\s+verify\s+they\s+import\s+and\s+adjust\s+on\s+the\s+Frame)"
    r"\.?", re.I)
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
    r"\bconfirm(?!\s+they\s+open\b)(?:\s+(?!\w*(?:s|ed)\b)\w+){1,4}(?=\s*(?:$|[.;:!?)]|"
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
    text = _SIGNED_IN_ASIDE.sub("", text)
    if _KEEP_REQUIRED.search(text) or _INSTALLS.search(text):
        return False
    if _JOURNEY.fullmatch(_bare(text).strip()):
        return True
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
    if re.match(r"click\s+a\s+link\s+inside\b", text, re.I) and re.match(_TAP, text, re.I):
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
    if _PR_CHECK.fullmatch(text):
        return False, text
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


_LEGACY_AGENT = re.compile(
    r"pull\s+(?:the|this)\s+branch\s+on\s+the\s+Mac\s+mini\s+and\s+"
    r"restart\s+the\s+service\s+(?:once\s+merged|after\s+(?:the\s+)?merge)\.?", re.I)


def legacy_agent_step(text):
    """A narrowly identified post-merge agent action, not an optional check."""
    return bool(_LEGACY_AGENT.fullmatch(text.strip()))


def legacy_agent_steps(item):
    return [m[1].strip() for line in (item["manual_steps"] or "").splitlines()
            if (m := re.fullmatch(r"\s*\d+\.\s+(\S.*)", line))
            and legacy_agent_step(m[1])]


def _gather(root, descendants, fn):
    """(item, step, label) for every finished item; the label is the step as the card shows it."""
    return [(it, s, f"#{it['number']}: {s}")
            for it in sorted([root, *descendants], key=lambda i: i["number"])
            if it["state"] in FINISHED for s in fn(it)]


def combined_steps(root, descendants, settled=()):
    """Labels of the required steps still open: `settled` ones no longer wait on the owner."""
    return [label for _, _, label in _gather(root, descendants, steps_of) if label not in settled]


def combined_optional(root, descendants):
    return [label for _, _, label in _gather(root, descendants, optional_steps_of)]


# ---------- steps an issue settles (mahler#2399) ----------
#
# References are swapped for markers first, so their dots, slashes and hashes can't confuse
# the grammar below. Whatever the grammar doesn't recognise leaves the step in place.

_MARK, _OTHER_LINK = "\ue000", "\ue001"
_MARKUP = re.compile(f"[`*{_MARK}{_OTHER_LINK}]")
_MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\((https?://(?:www\.)?github\.com/[^\s)]+)\)", re.I)
_REFERENCE = re.compile(
    r"(?<![\w./-])(?:https?://)?(?:www\.)?github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/issues/"
    r"(?P<url_number>\d+)(?!\w)(?:/?[?#][\w=&%-]+)?|"
    r"https?://[^\s<>()\[\]]*[^\s<>()\[\].,;:!?'\"]|"                # any other URL, PRs included
    r"\b(?:PRs?|pull\s+requests?)\s*(?:[\w.-]+(?:/[\w.-]+)?)?#\d+|"
    r"(?<![\w./#-])(?P<repo>[\w.-]+(?:/[\w.-]+)?)#(?P<repo_number>\d+)(?!\w)|"
    r"(?<![\w#&])#(?P<number>\d+)(?!\w)", re.I)

_REF = rf"[<(\[]?{_MARK}\d+{_MARK}[>)\]]?"
_REFS = (rf"(?>{_REF}(?:(?:\s*[,/&\u2013\u2014-]\s*|\s+)(?:(?:or|and)\s+)?(?:(?:on|in|at)\s+)?"
         rf"(?:issues?\s+)?{_REF})*)")
# "on #16 or #22", "in issue #16"; not "in #16 into Settings", where the issue is the source.
_AT_ISSUE = re.compile(rf"(?<![\w-])(?P<prep>on|in|at)\s+(?:the\s+)?(?:(?:github|linked)\s+)?(?:issues?\s+)?"
                       rf"(?P<refs>{_REFS})(?!\s+(?:into|onto)\b)", re.I)
_ANSWER_WORDS = (r"(?:(?P<decide>decide|choose|answer)|comment|reply|post|paste|"
                 r"say\s+[\"'\u201c]?(?:yes|no)|(?:leave|add|write|give|record|put)\s+(?:an?|the|your)\s+"
                 r"(?:\w+\s+)?(?:comment|reply|answer|decision))\b")
# Only as an instruction: "the answer in #12" and "per the comment on #12" name a source.
_ANSWER = re.compile(r"(?:^|[,:]\s*|\s[-\u2013\u2014]\s+|"
                     r"\b(?:then|and|or|to|also|please|you|must|should)\s+)" + _ANSWER_WORDS, re.I)
_ANSWER_NEXT = re.compile(r"\s*[,:]?\s*(?:please\s+)?" + _ANSWER_WORDS, re.I)
# The word before "on #N" that makes the issue what the step is about, not where to answer.
_ABOUT = re.compile(
    r"\b(?:rel(?:y|ies|ying)|depend(?:s|ing)?|based|blocked|wait(?:s|ing)?|build(?:s|ing)?|"
    r"work(?:s|ing)?|described|proposed|mentioned|listed|used|documented|suggested|outlined|"
    r"linked|noted|recommended|discussed|agreed|specified|provided|posted|pasted|attached|"
    r"explained|requested|reported|introduced|added|tracked|defined|raised|shown|given|found|"
    r"written)\s+$", re.I)
_IN_ANSWER = re.compile(r"(?:\b(?:a|an|your)\s+(?:comment|reply|answer)|\bthe\s+question)\s*$",
                        re.I)
_QUESTION = re.compile(r"\b(?:whether|if|how|which|what|when|why)\b", re.I)
_DECISION = re.compile(r"(?:please\s+)?(?:decide|choose|pick|answer)\b", re.I)
_SENTENCE_END = re.compile(r"(?<!\be\.g\.)(?<!\bi\.e\.)(?<=[.!?;])\s+", re.I)
# Handling a secret is never done by closing an issue, whatever else the step says.
_SECRET_WORK = re.compile(
    r"(?:^|[.,:;]\s+|\b(?:then|and|also|please)\s+)(?:set|add|paste|post|enter|create|save|store|"
    r"rotate|revoke|copy|generate|put|provide|update|replace|export|upload|configure)\b[^.;]*?"
    r"(?:credential|secret|token|password|api[\s_-]?key)", re.I)


def _mark_references(text):
    """Return (refs, text with each issue reference as a numbered marker)."""
    refs = []

    def mark(m):
        number = m["number"] or m["repo_number"] or m["url_number"]
        if number is None:
            return _OTHER_LINK
        repo = m["repo"] or m["url_repo"]
        refs.append({"repo": repo, "number": int(number)} if repo else int(number))
        return f"{_MARK}{len(refs) - 1}{_MARK}"

    text = _MARKDOWN_LINK.sub(r"\1", _MARKUP.sub("", text))
    return refs, _REFERENCE.sub(mark, text).strip()


def _answer_places(text):
    """Marker numbers of the issues a marked step names as the place to answer."""
    out = []
    for sentence in _SENTENCE_END.split(text):
        asks = list(_ANSWER.finditer(sentence))
        for place in _AT_ISSUE.finditer(sentence):
            before = sentence[:place.start()]
            ask = next((a for a in reversed(asks) if a.end() <= place.start()), None)
            gap = before[ask.end():] if ask else ""
            # "Decide whether to keep the flag in #50" asks about #50; it isn't the place.
            answers = ask and (place["prep"].lower() != "in" or not gap.strip()
                               or _IN_ANSWER.search(gap)) and not _ABOUT.search(gap) and not (
                ask["decide"] and _QUESTION.search(gap))
            leads = (re.fullmatch(r"(?:.*\bthen\s+)?", before, re.I)
                     and _ANSWER_NEXT.match(sentence, place.end()))
            if answers or leads:
                out += [int(i) for i in re.findall(rf"{_MARK}(\d+){_MARK}", place["refs"])]
    return out


def linked_issues(text, project, number, projects):
    """The issues whose closing settles one required step of `project`#`number`.

    Returns (must_close_after_shipping, [(project, number), ...]), or None when no issue
    can settle the step. A step that names where to answer waits on those places. One that
    only starts with a decision verb waits on every issue it mentions, and each must close
    after the step's own issue shipped: "Decide X now that #50 is done" is still open. The
    step's own issue never counts, because shipping closes it.
    """
    refs, marked = _mark_references(text)
    if not refs or _SECRET_WORK.search(marked):
        return None
    places = _answer_places(marked)
    if not places and not _DECISION.match(marked):
        return None
    targets = []
    for ref in [refs[i] for i in places] or refs:
        target = dependency_target(ref, project, projects)
        if target is None:
            return None                    # not a managed repo: nobody can tell when it closes
        if target != (project, number) and target not in targets:
            targets.append(target)
    return (not places, targets) if targets else None


_PR_CHECK = re.compile(
    r"^(?:confirm|check|verify)\s+(?:(?:that|whether|if)\s+)?(?:PR|pull\s+request)\s+"
    r"(?:(?P<repo>[\w.-]+(?:/[\w.-]+)?)?#(?P<number>\d+)|"
    r"https://github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/pull/(?P<url_number>\d+))"
    r"\s+(?:is|was|has\s+been)\s+closed(?:\s*(?:/|\bor\b)\s*superseded)?"
    r"(?:\s+(?:after|once)\s+(?:this|the)\s+(?:issue's\s+)?(?:PR|pull\s+request)"
    r"\s+is\s+merged)?[.!]?$", re.I)


def linked_pr(text, project, projects):
    """Only a standalone confirmation of one PR's closure can be settled by it."""
    m = _PR_CHECK.fullmatch(text.strip())
    if not m:
        return None
    number = int(m["number"] or m["url_number"])
    repo = m["repo"] or m["url_repo"]
    ref = {"repo": repo, "number": number} if repo else number
    return dependency_target(ref, project, projects)


class _Links:
    """When linked issues closed, as seen by one pass.

    Every answer is kept for LINK_RECHECK, failures included, so an issue costs at most one
    request in that time however many steps and ticks ask about it.
    """

    def __init__(self, ctx):
        self.ctx, self.failures = ctx, 0

    def closed_at(self, project, number, kind="issue"):
        """The close time, or None while the issue is open or its state is unknown."""
        led = self.ctx.led
        key = f"handoff_link:{project}#{number}" if kind == "issue" else f"handoff_pr:{project}#{number}"
        now = led.now()
        try:
            rec = json.loads(led.get_kv(key) or "null")
            if timedelta(0) <= now - parse(rec["at"]) < LINK_RECHECK:
                return parse(rec["closed_at"])
        except (AttributeError, KeyError, TypeError, ValueError):
            pass                           # never asked, or unreadable: ask
        if self.failures >= MAX_FAILURES:
            return None                    # GitHub is down: don't spend the Trello pass on it
        closed_at = None
        try:
            gh = self.ctx.gh(project)
            state, when = (gh.issue_closure(number) if kind == "issue" else gh.pr_closure(number))
            closed_at = parse(when) if state in (("CLOSED",) if kind == "issue" else ("CLOSED", "MERGED")) else None
            self.failures = 0
        except Exception as err:
            self.failures += 1
            self.ctx.say(f"handoff: {project}#{number} not checked, its step stays — "
                         f"{_one_line(str(err))}")
        led.set_kv(key, json.dumps({"at": iso(now), "closed_at": iso(closed_at)}))
        return closed_at


def _shipped_at(led, item):
    row = led.q1("SELECT at FROM events WHERE project=? AND number=? AND kind='shipped' "
                 "ORDER BY id LIMIT 1", (item["project"], item["number"]))
    return parse(row["at"] if row else item["state_changed_at"])


def _settled(rec):
    """{step label: why it cleared} from a root's record."""
    settled = rec.get("settled")
    return settled if isinstance(settled, dict) else {}


def _settle(ctx, links, root, descendants, rec, ticked=()):
    """Clear the open steps whose linked issues have closed; return the root's record.

    Steps the owner already ticked are left alone. A cleared step is saved at once and
    never looked up again, even if its issue is reopened.
    """
    led, projects = ctx.led, config.enabled_projects(ctx.cfg)
    cleared = {}
    for item, step, label in _gather(root, descendants, steps_of):
        if label in _settled(rec) or label in ticked:
            continue
        if step in legacy_agent_steps(item) and issue_drafts.follow_up_contains(
                led, item["project"], item["number"], step):
            cleared[label] = "agent follow-up filed"
            continue
        pr = linked_pr(step, item["project"], projects)
        if pr:
            if links.closed_at(*pr, kind="pr"):
                cleared[label] = f"PR {pr[0]}#{pr[1]} is closed"
            continue
        link = linked_issues(step, item["project"], item["number"], projects)
        if link is None:
            continue
        after_shipping, targets = link
        shipped = _shipped_at(led, item) if after_shipping else None
        if after_shipping and shipped is None:
            continue
        if all((closed := links.closed_at(*target)) and (shipped is None or closed > shipped)
               for target in targets):
            cleared[label] = (" and ".join(f"{p}#{n}" for p, n in targets)
                              + (" is closed" if len(targets) == 1 else " are closed"))
    if not cleared:
        return rec
    with led._tx():                        # the board poller may have saved the record since
        rec = _load(led, root["project"], root["number"])
        rec["settled"] = {**_settled(rec), **cleared}
        _save(led, root["project"], root["number"], rec)
    for why in cleared.values():
        ctx.say(f"handoff: {root['project']}#{root['number']} step cleared — {why}")
    return rec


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


def desired(led, root, descendants, settled=()):
    """Return (list_name, need_line_or_None, checklist_steps) for one root."""
    state = root["state"]
    if state in FINISHED:
        steps = combined_steps(root, descendants, settled)
        return ("Your move" if steps else "Done"), None, steps
    if state in STUCK_STATES or (state == "waiting" and _owner_wait(led, root)):
        return "Stuck", _need(root), []
    if state == "parent":
        for kid in descendants:
            if kid["state"] in STUCK_STATES or (kid["state"] == "waiting" and _owner_wait(led, kid)):
                return "Stuck", f"#{kid['number']}: {_need(kid)}", []
    return "In flight", None, []


def render(ctx, root, descendants, need, settled=None):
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
        cleared = [s for s in combined_steps(root, descendants) if s in (settled or {})]
        if cleared:
            lines.append("Cleared (no longer needed):")
            lines += [f"- {_one_line(s, 300)} \u2014 {settled[s]}" for s in cleared]
    for item in [root, *descendants]:
        if item["state"] in FINISHED:
            follow_up = issue_drafts.follow_up(ctx.led, item["project"], item["number"])
            if follow_up:
                lines.append(f"Agent follow-up: {follow_up}")
    lines.append(marker(url))
    name = _one_line(root["title"] or f"#{root['number']}", 150)
    return f"{name} ({root['project']}#{root['number']})", "\n".join(lines)


def _eligible(ctx, root, descendants, now, settled=()):
    if root["state"] == "parked":
        return False
    if root["state"] not in FINISHED:
        return True
    if combined_steps(root, descendants, settled) or combined_optional(root, descendants):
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
                 tags="warning", console=True)
    else:
        ctx.ping(f"Your move — {project} #{n}", root["title"] or "", project, n,
                 tags="bell", console=True)


def _your_steps(checklists):
    return [c for c in checklists if c.get("name") == CHECKLIST]


def _ticked(checklists):
    return {i.get("name") for c in _your_steps(checklists) for i in c.get("checkItems") or []
            if i.get("state") == "complete"}


def _sync_checklist(client, card_id, steps, checklists=None):
    """Make `steps` the card's one Your steps list, or remove it when there are none.

    An unchanged step keeps the owner's tick. The new list is complete before the old one
    goes, so an interrupted rebuild never loses ticks: the next one reads both lists.
    """
    existing = _your_steps(client.get_checklists(card_id) if checklists is None else checklists)
    have = [[i.get("name") for i in c.get("checkItems") or []] for c in existing]
    if have == ([steps] if steps else []):
        return
    if steps:
        if existing and checklists is not None:      # the owner may have ticked one since
            existing = _your_steps(client.get_checklists(card_id))
        ticked = _ticked(existing)
        checklist = client.create_checklist(card_id, CHECKLIST)
        try:
            for step in steps:
                client.add_check_item(card_id, checklist["id"], step, checked=step in ticked)
        except Exception:
            with contextlib.suppress(Exception):     # don't pile up a partial list per tick
                client.delete_checklist(card_id, checklist["id"])
            raise
    for checklist in existing:
        client.delete_checklist(card_id, checklist["id"])


def _steps_all_checked(client, card_id, steps, checklists=None, settled=()):
    """True when the card's one Your steps checklist lists exactly these steps, all ticked.

    Settled steps the list still shows don't count."""
    existing = _your_steps(client.get_checklists(card_id) if checklists is None else checklists)
    if len(existing) != 1:
        return False
    items = [i for i in existing[0].get("checkItems") or [] if i.get("name") not in settled]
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


def reconcile_root(ctx, client, root, items, snapshot=None, links=None):
    led, project, n = ctx.led, root["project"], root["number"]
    links = links or _Links(ctx)
    descendants = _descendants(items, n)
    rec = _load(led, project, n)
    want, need, steps = desired(led, root, descendants, _settled(rec))
    card_id = led.trello_card(project, n)
    if card_id is None:
        if want == "Your move":
            rec = _settle(ctx, links, root, descendants, rec)
            want, need, steps = desired(led, root, descendants, _settled(rec))
        if not _eligible(ctx, root, descendants, led.now(), _settled(rec)):
            return
        name, desc = render(ctx, root, descendants, need, _settled(rec))
        card_id, created = _adopt_or_create(ctx, client, root, want, name, desc)
        kept = {"settled": _settled(rec)} if _settled(rec) else {}
        if created:
            rec = {**kept, "list": want}
            _save(led, project, n, rec)
            if want in PING_LISTS:
                _ping(ctx, root, want, need)
            if steps:
                _sync_checklist(client, card_id, steps)
            return
        rec = {**kept, "list": None, "expect": None}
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
            if current in PING_LISTS and root["parent"] is None:
                _save(led, project, n, rec)
                _ping(ctx, root, current, need)
        else:                                     # owner moved it
            if ORDER.index(current) < ORDER.index(last):
                _owner_moved_back(ctx, root, current)
            rec["list"], rec["pin"] = current, current
            rec.pop("expect", None)
            _save(led, project, n, rec)
            return
    if root["parent"] is not None:
        want = current if rec.get("pin") else "Done"
        if current == "Your move" and want == "Done":
            _sync_checklist(client, card_id, [], card.get("checklists"))
        if want != current:
            rec.update(list=last or current, expect=want)
            _save(led, project, n, rec)
            client.move_card(card_id, want)
            rec.update(list=want)
            rec.pop("expect", None)
            _save(led, project, n, rec)
        else:
            rec.update(list=current)
            _save(led, project, n, rec)
        return
    checklists = card.get("checklists")           # listed with Your move cards
    if current == "Your move" and checklists is None:
        checklists = client.get_checklists(card_id)

    def all_ticked():
        return current == "Your move" and _steps_all_checked(
            client, card_id, steps, checklists, _settled(rec))

    if want == "Your move" and current != "Done" and not all_ticked():
        rec = _settle(ctx, links, root, descendants, rec, _ticked(checklists or ()))
        if rec.get("pin") != pin:
            return
        want, need, steps = desired(led, root, descendants, _settled(rec))
    if want == "Your move" and all_ticked():
        want = "Done"                             # owner ticked every required step
    name, desc = render(ctx, root, descendants, need, _settled(rec))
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
        if current == "Your move" and want == "Done":
            _sync_checklist(client, card_id, steps, checklists)   # Done shows no unticked step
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
    failures, snapshot, listed, links = 0, None, False, _Links(ctx)
    for project in projects:
        name = project["name"]
        items = ctx.led.items(name)
        for root in items:
            if (root["parent"] is not None
                    and ctx.led.trello_card(name, root["number"]) is None):
                continue
            if not listed and ctx.led.trello_card(name, root["number"]) is not None:
                snapshot, listed = _snapshot(client), True
            try:
                reconcile_root(ctx, client, root, items, snapshot, links)
                failures = 0
            except Exception as err:
                failures += 1
                ctx.say(f"handoff: {name}#{root['number']} not synced — "
                        f"{_one_line(str(err))}")
                if failures >= MAX_FAILURES:
                    ctx.say("handoff: stopping this pass after repeated Trello failures")
                    return
