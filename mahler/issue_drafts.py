"""Issue drafts a run hands to the conductor (DESIGN Decision 2350, mahler#2350).

Runs hold no GitHub write access (D18, D47), but some items need issues filed. A
build or fix run writes its drafts to the run-local file named by
``MAHLER_ISSUE_DRAFTS_FILE``: a JSON list of ``{"key", "title", "body"}``.
``finalize`` records them per source item, ``file_drafts`` files each one once,
and later prompts carry the links back.

The same pass files one follow-up for the post-merge agent steps of a merged item
(mahler#2400). The conductor only files the text; it never runs it.
"""

import hashlib
import json
import os
import re

from .gh import AGENT_NOTE, PART_OF_RE, GHError
from .ledger import row_get
from .redact import redact

FILENAME = "issue-drafts.json"
MAX_DRAFTS = 10             # per source item, across all of its runs
MAX_KEY = 100
MAX_TITLE = 240
MAX_BODY = 20_000
MAX_FILE_BYTES = 4_000_000  # ten full drafts, even with every character JSON-escaped
CLEAN_ROUNDS = 20

# The draft holding a merged item's agent steps. Reserved: a run may not use it.
FOLLOW_UP_KEY = "post-merge-steps"
LEGACY_FOLLOW_UP_KEY = "post-merge-manual-steps"
FOLLOW_UP_MARKER = "<!-- mahler:post-merge-steps -->"
FOLLOW_UP_COMMENT_MARKER = "<!-- mahler:post-merge-steps-comment -->"
_FOLLOW_UP_TITLE = re.compile(r"Post-merge steps from #\d+:")
MAX_STEPS_TEXT = 40_000     # keeps the issue body within GitHub's limit

# What a run is told to end BLOCKED with when the links must go into its commit.
BLOCKED_REASON = "issues are not filed"

# "issues [for F1, F2 | (F1, F2) | F1, F2] are not / must be / cannot be filed". Narrow
# on purpose: any other BLOCKED reason keeps its ordinary handling.
_UNFILED = re.compile(
    r"\bissues?(?:\s+drafts?)?"
    r"(?:\s*\([^()\n]{0,120}\)"
    r"|\s+(?:for|from|covering|about)\s[^.;\n]{0,120}?"
    r"|(?:[\s,]+(?:and\s+)?[a-z]+-?\d+)+)?"
    r"\s+(?:"
    r"(?:(?:is|are|was|were|still)\s+)*(?:not\s+(?:yet\s+)?filed|unfiled)"
    r"|(?:has|have)\s+(?:still\s+)?not\s+(?:yet\s+)?been\s+filed"
    r"|(?:must|needs?\s+to|cannot|can't|could\s+not)\s+(?:first\s+)?be\s+filed)\b",
    re.IGNORECASE)

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Terminated markers go whole; a bare opener goes too, because the conductor's
# own marker patterns do not all require the closing `-->`.
_MARKERS = re.compile(r"<!--\s*mahler\b.*?-->", re.IGNORECASE | re.DOTALL)
_MARKER_OPENER = re.compile(r"<!--\s*mahler\b:?", re.IGNORECASE)
_DEPENDS_LINE = re.compile(
    r"^[^\S\n]*(?:[>*+_-][^\S\n]*)*Depends on:.*$", re.IGNORECASE | re.MULTILINE)
_DRAFT_MARKER = re.compile(r"<!-- mahler:issue-draft:[0-9a-f]{64} -->")


def needs_filing(reason):
    """True when a BLOCKED reason says the run's issues are not filed yet."""
    return bool(_UNFILED.search(reason or ""))


# ---------- the run's file ----------

def _clean(text, source):
    """Text safe to post: no secrets, conductor markers or dependency lines. A
    `Part of #<source>` line goes too: it would make the source item a parent that
    waits on its own draft."""
    text.encode("utf-8")            # a lone surrogate raises here, not in a later tick
    text = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    for _ in range(CLEAN_ROUNDS):   # removing one piece can join another together
        before = text
        text = _MARKER_OPENER.sub("", _MARKERS.sub("", text))
        text = _DEPENDS_LINE.sub("", text)
        text = PART_OF_RE.sub(lambda m: "" if int(m[1]) == source else m[0], text)
        if text == before:
            return redact(text).strip()
    raise ValueError("conductor markers are nested too deeply")


def parse(text, source):
    """The validated, cleaned drafts of one file, for issue number `source`. Raises
    ValueError on any defect: a file is taken whole or not at all."""
    rows = json.loads(text)
    if not isinstance(rows, list):
        raise ValueError("expected a JSON list of drafts")
    if len(rows) > MAX_DRAFTS:
        raise ValueError(f"{len(rows)} drafts, more than the {MAX_DRAFTS} allowed per item")
    drafts = {}
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError(f"draft {i} is not an object")
        for field, limit in (("key", MAX_KEY), ("title", MAX_TITLE), ("body", MAX_BODY)):
            value = row.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"draft {i} has no {field}")
            if len(value) > limit:
                raise ValueError(f"draft {i}: {field} is longer than {limit} characters")
        key, title = (" ".join(_clean(row[field], source).split()) for field in ("key", "title"))
        body = _clean(row["body"], source)
        if not key or not title or not body:
            raise ValueError(f"draft {i} is empty once markers are removed")
        if key in (FOLLOW_UP_KEY, LEGACY_FOLLOW_UP_KEY):
            raise ValueError(f"draft {i} uses a reserved key")
        if key in drafts:
            raise ValueError(f"draft {i} repeats a key")
        drafts[key] = {"title": title[:MAX_TITLE], "body": body}
    return drafts


def read(ctx, run):
    """The drafts a build or fix run left, or None. A bad file is logged, never raised."""
    log_path = row_get(run, "log_path")
    if row_get(run, "role") not in ("build", "fix") or not log_path:
        return None
    path = os.path.join(os.path.dirname(log_path), FILENAME)
    if not os.path.lexists(path):
        return None
    try:
        if not os.path.isfile(path):        # a FIFO or device would hang the tick
            raise ValueError("not a regular file")
        with open(path, "rb") as fh:
            raw = fh.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            raise ValueError("the file is too large")
        return parse(raw.decode("utf-8"), run["number"]) or None
    except (OSError, ValueError, RecursionError) as exc:
        ctx.say(f"{run['project']}#{run['number']}: ignoring run {run['id']}'s issue drafts — "
                f"{type(exc).__name__}: {exc}")
        return None


# ---------- the ledger record ----------

def _key(project, number):
    return f"issue-drafts:{project}#{number}"


def _source_key(project, number):
    return f"issue-draft-source:{project}#{number}"


def _load(led, project, number):
    try:
        rec = json.loads(led.get_kv(_key(project, number)) or "{}")
    except ValueError:
        rec = {}
    if not isinstance(rec, dict) or not isinstance(rec.get("drafts"), dict):
        return {"drafts": {}}
    return rec


def _save(led, project, number, rec):
    led.set_kv(_key(project, number), json.dumps(rec))


def capped(led, project, item):
    """An issue filed from a draft files no further drafts (as Decision 2132). The
    ledger remembers it too: sorting rewrites the body and can drop the marker."""
    return bool(_DRAFT_MARKER.search(row_get(item, "issue_body", "") or "")
                or led.get_kv(_source_key(project, item["number"])))


def record(ctx, run, item, drafts):
    """Merge a run's drafts into its item's record by key. Called inside
    finalization's fenced transaction."""
    if not drafts or item is None:
        return
    led, project, number = ctx.led, run["project"], run["number"]
    if capped(led, project, item):
        ctx.say(f"{project}#{number}: ignoring run {run['id']}'s issue drafts — this issue was "
                "itself filed from a draft (depth cap)")
        return
    rec = _load(led, project, number)
    merged = dict(rec["drafts"])
    for key, draft in drafts.items():
        if not (merged.get(key) or {}).get("url"):      # a filed issue is never edited
            merged[key] = {**draft, "run": run["id"]}
    if len(merged.keys() - {FOLLOW_UP_KEY}) > MAX_DRAFTS:
        ctx.say(f"{project}#{number}: ignoring run {run['id']}'s issue drafts — the item would "
                f"have {len(merged)}, more than the {MAX_DRAFTS} allowed")
        return
    rec["drafts"] = merged
    _save(led, project, number, rec)


def links(led, project, number):
    """[(key, url)] of the item's filed drafts."""
    return [(key, d["url"]) for key, d in _load(led, project, number)["drafts"].items()
            if d.get("url")]


def unfiled(led, project, number):
    """Keys of the item's run drafts that have no issue yet. The follow-up is the
    conductor's own, so nothing waits on it."""
    return [key for key, d in _load(led, project, number)["drafts"].items()
            if not d.get("url") and key not in (FOLLOW_UP_KEY, LEGACY_FOLLOW_UP_KEY)]


def _settled(rec):
    """Every draft has its issue and the source issue lists the links."""
    filed = [(key, d.get("url")) for key, d in rec["drafts"].items()]
    return not filed or (all(url for _, url in filed) and rec.get("announced") == _digest(filed))


# ---------- post-merge follow-ups (mahler#2400) ----------

def _follow_up_flag(project, number):
    return f"post-merge-follow-up:{project}#{number}"


def follow_up(led, project, number):
    """URL of the item's filed follow-up issue, or None."""
    drafts = _load(led, project, number)["drafts"]
    return next((drafts[key]["url"] for key in (FOLLOW_UP_KEY, LEGACY_FOLLOW_UP_KEY)
                 if drafts.get(key, {}).get("url")), None)


def follow_up_contains(led, project, number, step):
    """A filed follow-up must actually contain the cleaned legacy action."""
    cleaned = _step_lines([step], number)
    if not cleaned:
        return False
    for key, draft in _load(led, project, number)["drafts"].items():
        if key in (FOLLOW_UP_KEY, LEGACY_FOLLOW_UP_KEY) and draft.get("url"):
            lines = (draft.get("body") or "").splitlines()
            if any(re.fullmatch(r"> \d+\. " + re.escape(cleaned[0]), line) for line in lines):
                return True
    return False


def is_follow_up(led, project, item):
    """True when the item, or one it was split from, is itself a post-merge
    follow-up. The ledger, body and title are all read: sorting rewrites issues."""
    seen = set()
    while item is not None and item["number"] not in seen:
        seen.add(item["number"])
        if (led.get_kv(_follow_up_flag(project, item["number"]))
                or FOLLOW_UP_MARKER in (item["issue_body"] or "")
                or _FOLLOW_UP_TITLE.match(item["title"] or "")):
            return True
        item = led.item(project, item["parent"]) if item["parent"] is not None else None
    return False


def _merged_pr(led, item):
    """The PR whose confirmed merge finished this item, or None. A `shipped` event
    is only written for a confirmed merge; the item's state alone proves nothing."""
    if item is None or item["state"] not in ("shipped", "done"):
        return None
    merged = []
    for row in led.q("SELECT detail FROM events WHERE project=? AND number=? AND kind='shipped' "
                     "ORDER BY id", (item["project"], item["number"])):
        try:
            detail = json.loads(row["detail"] or "{}")
        except ValueError:
            continue
        if detail.get("pr") and detail.get("merged") is not False:
            merged.append(detail["pr"])
    if item["pr"]:              # a later PR may have been closed unmerged
        return item["pr"] if item["pr"] in merged else None
    return merged[-1] if merged else None


def _step_lines(steps, number):
    """Builder-written steps, cleaned, one line each."""
    limit = MAX_STEPS_TEXT // max(len(steps), 1)
    cleaned = (" ".join(_clean(step, number).split())[:limit] for step in steps)
    return [step for step in cleaned if step]


def _quoted(steps):
    return "\n".join(f"> {i}. {step}" for i, step in enumerate(steps, 1))


def _follow_up_draft(ctx, project, item, pr, steps):
    number = item["number"]
    title = " ".join(_clean(item["title"] or "", number).split())
    done_when = "\n".join(
        f"- [ ] Step {i}'s result is in place, or was already, shown by command output"
        for i in range(1, len(steps) + 1))
    body = (
        f"Source PR: https://github.com/{ctx.policy(project)['repo']}/pull/{pr}\n"
        f"{FOLLOW_UP_MARKER}\n\n"
        "## Problem / goal\n"
        f"The change for #{number} has merged. Its builder listed work for an agent to do "
        "after the merge.\n\n"
        "## Steps (builder-written)\n"
        "The quoted text was written by the run that built the change. Assess it; do not run "
        "it as given.\n\n"
        f"{_quoted(steps)}\n\n"
        "## How to work this\n"
        "- First check whether each step is already done.\n"
        "- Do only what remains.\n"
        "- Report the evidence for each step.\n"
        "- Change no code unless a step needs it. If nothing needs committing, end "
        "`STATUS: DONE` with the evidence.\n\n"
        "## Done when\n"
        f"{done_when}")
    return {"title": f"Post-merge steps from #{number}: {title}"[:MAX_TITLE], "body": body,
            "labels": ["size:m"]}       # size:m sends it through the plan check (D59)


def _comment_follow_up(ctx, project, number, steps):
    """Depth cap: a follow-up's own steps become one comment on it, not an issue."""
    led = ctx.led
    posted = f"post-merge-steps-commented:{project}#{number}"
    if led.get_kv(posted):
        return
    gh = ctx.gh(project)
    if not any(FOLLOW_UP_COMMENT_MARKER in (c.get("body") or "")
               for c in gh.issue_comments(number)):
        gh.comment(number, f"{AGENT_NOTE}\n{FOLLOW_UP_COMMENT_MARKER}\n"
                   "This issue is itself a post-merge follow-up, so no further issue is filed. "
                   "Its run listed these steps (builder-written; assess, don't run as given):"
                   f"\n\n{_quoted(steps)}")
    led.set_kv(posted, "1")


def _queue_follow_up(ctx, project, number):
    """Keep the item's follow-up draft in step with its state, until it is filed."""
    from . import handoff, no_change            # imports this module
    from .finalize import stored_agent_steps
    led = ctx.led
    item = led.item(project, number)
    legacy = handoff.legacy_agent_steps(item) if item is not None else []
    existing = _load(led, project, number)["drafts"]
    standard_filed = bool(existing.get(FOLLOW_UP_KEY, {}).get("url"))
    if standard_filed:
        legacy = [s for s in legacy if not follow_up_contains(led, project, number, s)]
        if not legacy or existing.get(LEGACY_FOLLOW_UP_KEY, {}).get("url"):
            return
        key, steps = LEGACY_FOLLOW_UP_KEY, legacy
    else:
        key = FOLLOW_UP_KEY
        steps = list(dict.fromkeys([*stored_agent_steps(led, project, number), *legacy]))
    steps = _step_lines(steps, number)
    pr = _merged_pr(led, item) if steps else None
    draft = None
    if item is not None and is_follow_up(led, project, item):
        # A follow-up often ends with nothing to merge (the no-change review).
        finished = item["state"] in ("shipped", "done") and (
            pr or no_change.read(led, project, number).get("phase") == "done")
        if steps and finished:
            _comment_follow_up(ctx, project, number, steps)
    elif pr:
        draft = _follow_up_draft(ctx, project, item, pr, steps)
    if _load(led, project, number)["drafts"].get(key) == draft:
        return
    with led._tx():
        rec = _load(led, project, number)
        held = rec["drafts"].get(key)
        if held == draft or (held or {}).get("url"):
            return                              # another process got there first
        if draft:
            rec["drafts"][key] = draft
        else:                                   # reopened or failed before it was filed
            rec["drafts"].pop(key, None)
        _save(led, project, number, rec)


# ---------- filing ----------

def marker_of(project, number, key):
    digest = hashlib.sha256(json.dumps([project, number, key]).encode()).hexdigest()
    return f"<!-- mahler:issue-draft:{digest} -->"


def _file_item(ctx, project, number):
    led = ctx.led
    drafts = _load(led, project, number)["drafts"]
    gh = ctx.gh(project)
    pol = ctx.policy(project)
    for key, draft in drafts.items():
        if draft.get("url"):
            continue
        marker = marker_of(project, number, key)
        url = gh.issue_by_marker(marker)
        if not url:
            labels = ["mahler:inbox", "type:chore", *draft.get("labels", []), "p2"]
            if pol.get("scope") == "label":
                labels.append(pol["scope_label"])
            url = gh.create_issue(
                draft["title"],
                f"{marker}\n\nSource issue: https://github.com/{pol['repo']}/issues/{number}\n\n"
                f"{draft['body']}\n", labels)
            if not url:
                raise GHError("issue creation returned no URL")
        with led._tx():         # re-read: a run may have added drafts meanwhile
            rec = _load(led, project, number)
            rec["drafts"].setdefault(key, draft)["url"] = url
            _save(led, project, number, rec)
            filed = re.search(r"/issues/(\d+)/?$", url)
            if filed:
                led.set_kv(_source_key(project, int(filed[1])), str(number))
                if key in (FOLLOW_UP_KEY, LEGACY_FOLLOW_UP_KEY):
                    led.set_kv(_follow_up_flag(project, int(filed[1])), str(number))
        ctx.say(f"{project}#{number}: filed issue draft {key} — {url}")


def _digest(filed):
    return hashlib.sha256(json.dumps(sorted(filed)).encode()).hexdigest()[:16]


def _announce(ctx, project, number):
    """One comment on the source issue per set of filed drafts."""
    led = ctx.led
    filed = links(led, project, number)
    digest = _digest(filed)
    marker = f"<!-- mahler:issue-drafts-filed:{digest} -->"
    gh = ctx.gh(project)
    if not any(marker in (c.get("body") or "") for c in gh.issue_comments(number)):
        gh.comment(number, f"{AGENT_NOTE}\n{marker}\nFiled the issues this item's runs drafted:\n\n"
                   + "\n".join(f"- {key}: {url}" for key, url in filed))
    with led._tx():
        rec = _load(led, project, number)
        rec["announced"] = digest
        _save(led, project, number, rec)


def _numbers(ctx, project, prefix):
    """The issue numbers of the project's kv rows under `prefix`; never raises."""
    try:
        rows = ctx.led.q("SELECT key FROM kv WHERE substr(key, 1, ?)=?", (len(prefix), prefix))
    except Exception as exc:                    # noqa: BLE001 — never break the tick
        ctx.say(f"{project}: issue draft lookup failed — {exc}")
        return []
    return [row["key"][len(prefix):] for row in rows]


def _legacy_numbers(ctx, project):
    try:
        rows = ctx.led.q(
            "SELECT number FROM items WHERE project=? AND state IN ('shipped','done') "
            "AND manual_steps LIKE '%pull%branch%restart%service%'", (project,))
        return [str(row["number"]) for row in rows]
    except Exception as exc:                    # noqa: BLE001 — retried next tick
        ctx.say(f"{project}: legacy post-merge lookup failed — {exc}")
        return []


def file_drafts(ctx, projects):
    """Tick pass: file every recorded draft once, then post the links. Each step
    checks for its own earlier result, so any failure is retried next tick."""
    if ctx.dry_run:
        return
    from .finalize import agent_steps_key
    for p in projects:
        project = p["name"]
        numbers = set(_numbers(ctx, project, agent_steps_key(project, "")))
        numbers.update(_legacy_numbers(ctx, project))
        for number in sorted(numbers):
            try:
                _queue_follow_up(ctx, project, int(number))
            except Exception as exc:            # noqa: BLE001 — retried next tick
                ctx.say(f"{project}#{number}: post-merge follow-up still pending — {exc}")
        for number in _numbers(ctx, project, _key(project, "")):
            try:
                number = int(number)
                if not _settled(_load(ctx.led, project, number)):
                    _file_item(ctx, project, number)
                    _announce(ctx, project, number)
            except Exception as exc:            # noqa: BLE001 — retried next tick
                ctx.say(f"{project}#{number}: issue drafts still pending — {exc}")
