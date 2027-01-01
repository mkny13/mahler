"""Every exit is a handoff (DESIGN D9).

A run that ended — cleanly, out of quota, timed out or killed — passes
through here exactly once: its log is read for usage and a STATUS line, its
work is snapshotted to a pushed ref, the issue gets a handoff comment, and
the item moves to whatever state its outcome implies.
"""

import json
import os
import re
import time
import tomllib
from datetime import datetime, timedelta, timezone

from . import ci_blockers, cline_free, config, desktop, failures, handoff, issue_drafts, no_change, plan_check, platforms, prompt, review, router, runner, waits
from .redact import redact
from .gh import GHError, checks_state, close_words, merge_pr_body
from .ledger import CONDUCTOR, iso, parse, row_get
from .usage import quota_peers, record_claude_usage

CAPACITY_STOPS = ("quota", "no_credit", "model_unavailable", "auth_denied")

NO_ATTEMPT = ("quota", "no_credit", "preempted", "closed", "parked", "lost-lease", "silent", "zero_turns", "handoff",
              "model_unavailable", "resume_rejected", "auth_denied")

# How long a platform whose login a project's runs can't use stays off that
# project (mahler#1211). A refused login doesn't clear by itself, so this is a
# retry promise, not an estimate.
AUTH_DENIED_HOLD_MINUTES = 6 * 60

MAX_OPTIONS = 3
MAX_OPTION_LEN = 40
MAX_PR_BODY_CONTENT = 16_000
MAX_BLOCKER_REPLANS = 2
BUILD_STATUSES = frozenset(("DONE", "NEEDS-YOU", "BLOCKED", "YIELDED", "WAITING"))
WRONG_STATUS_RETRIES = 2


def _wrong_status(e):
    return (e.run["role"] in ("build", "fix") and e.verb is not None
            and e.verb not in BUILD_STATUSES and e.reason in (None, "timeout"))


def _wrong_status_key(project, number):
    return f"wrong-status:{project}#{number}"


def _log_status_line(log):
    """STATUS verb/rest from final, else terminal_report, else last_text (the 1,500-char
    tail can start mid-line and lose a long STATUS line's prefix)."""
    for key in ("final", "terminal_report", "last_text"):
        verb, rest = platforms.status_line(log.get(key))
        if verb is not None:
            return verb, rest
    return None, None


def _read_pr_body_content(ctx, run):
    """Read the optional run-local Markdown section for the conductor's PR body."""
    log_path = row_get(run, "log_path")
    if row_get(run, "role") not in ("build", "fix") or not log_path:
        return None
    path = os.path.join(os.path.dirname(log_path), "pr-body.md")
    try:
        with open(path, encoding="utf-8") as fh:
            content = fh.read(MAX_PR_BODY_CONTENT + 1).strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        ctx.say(f"{run['project']}#{run['number']}: couldn't read run PR-body content — {exc}")
        return None
    if len(content.encode("utf-8")) > MAX_PR_BODY_CONTENT:
        ctx.say(f"{run['project']}#{run['number']}: run PR-body content exceeds "
                f"{MAX_PR_BODY_CONTENT} bytes; ignoring it")
        return None
    return redact(content) or None


MANUAL_STEPS_HEADING = "## Manual steps for the owner"
AGENT_STEPS_HEADING = "## Post-merge steps for an agent"
MANUAL_STEPS_UNREADABLE = ("The builder's manual-steps section could not be read "
                           "\u2014 see the run log.")
_TIME_ESTIMATE = re.compile(
    r"\b(?:\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"fifteen|twenty|thirty|sixty|a|an|half|couple|few|several)[\s-]*"
    r"(?:[-\u2013]\s*\d+\s*)?(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|weeks?)\b"
    r"|\b(?:ETA|time estimate|estimated time)\b", re.I)
_HEADER, _AGENT_HEADER = (
    re.compile(r"^\s*(?:#{1,6}\s+)?(\*\*)?" + title + r"(:)?(?:\*\*)?(:)?\s*(.*)$", re.I)
    for title in ("manual steps for the owner", r"post-merge steps for an agent"))
_NONE_SENTINEL = re.compile(r"(?:[-*+]\s+)?\**(?:none|n/a)\.?\**", re.I)
_CLOSING_REFERENCE = (
    r"(?:#[0-9]+|[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/"
    r"[A-Za-z0-9_.-]+#[0-9]+|https?://(?:www\.)?github\.com/"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/[A-Za-z0-9_.-]+/issues/[0-9]+)"
)
_CLOSING_PHRASE = re.compile(
    r"\b(?:close|closes|closed|fix|fixes|fixed|resolve|resolves|resolved)\b"
    r"(?:[ \t]*:[ \t]*|[ \t]+)" + _CLOSING_REFERENCE + r"(?![\w])",
    re.I,
)


def _has_time_estimate(text):
    for m in _TIME_ESTIMATE.finditer(text):
        # A hyphenated singular compound modifying a noun ("the 15-minute
        # timer") states a fact; it is not an estimate for the owner.
        compound = re.fullmatch(r"(?:\d+(?:\.\d+)?|[A-Za-z]+)-(?:second|sec|minute|min|hour|hr|day|week)", m[0], re.I)
        if compound and re.match(r"\s+[A-Za-z]", text[m.end():]):
            continue
        return True
    return False


def _sections(lines, header):
    found = []
    for i, line in enumerate(lines):
        m = header.match(line)
        if m and (not m[4] or m[2] or m[3]):
            found.append((i, m[4].strip()))
    return found


def _section_steps(lines, heading, name):
    """The numbered steps under one report section; [] for `None`. Raises ValueError.

    No interpretation or execution of directions. Fenced examples are not handoffs.
    """
    start, inline = heading
    fence = None
    for line in lines[:start]:
        marker = re.match(r"^\s*(`{3,}|~{3,})", line)
        if marker:
            char = marker[1][0]
            fence = None if fence == char else char
    if fence:
        raise ValueError(f"{name} must not be fenced")
    content = [inline] if inline else []
    blank_before = False
    for line in lines[start + 1:]:
        if re.match(r"^#{1,6}\s|^STATUS:", line) or any(
                _sections([line], header) for header in (_HEADER, _AGENT_HEADER)):
            break
        if line.strip():
            first = next((c for c in content if c.strip()), None)
            step = re.match(r"\d+\.\s", line)
            indented = line.startswith(("  ", "\t"))
            if first is not None and not step and not indented:
                if _NONE_SENTINEL.fullmatch(first.strip()):
                    break
                if blank_before or re.match(r"[A-Z][A-Z0-9_-]*:|END-[A-Z0-9_-]+", line):
                    break
        blank_before = not line.strip()
        content.append(line.rstrip())
    text = "\n".join(content).strip()
    if _NONE_SENTINEL.fullmatch(text):
        return []
    if not text:
        raise ValueError(f"{name} must be None or a numbered list")
    steps = []
    for line in content:
        if not line.strip():
            continue
        match = re.fullmatch(r"(\d+)\.\s+(\S.*)", line.strip() if not steps else line)
        if match:
            if int(match[1]) != len(steps) + 1:
                raise ValueError(f"{name} must be consecutively numbered from 1")
            steps.append(match[2].strip())
        elif steps and line.startswith(("  ", "\t")) and not re.match(
                r"\s*(?:[-*+] |\d+[.)]|[#`~])", line):
            steps[-1] += " " + line.strip()
        else:
            raise ValueError(f"{name} contain a malformed numbered action")
    return steps


def parse_manual_steps(report):
    """Validate the one builder-authored section; return normalized Markdown.

    No issue-body fallback.
    """
    lines = report.splitlines()
    headings = _sections(lines, _HEADER)
    if len(headings) != 1:
        raise ValueError("expected exactly one " + MANUAL_STEPS_HEADING)
    steps = _section_steps(lines, headings[0], "manual steps")
    if any(_has_time_estimate(step) for step in steps):
        raise ValueError("manual steps must be None or a numbered list with no time estimates")
    if not steps:
        return "None"
    return "\n".join(f"{i}. {handoff.normalize_step(step)}" for i, step in enumerate(steps, 1))


def _read_agent_steps(report):
    """The agent section's steps, or None when the report has no such section."""
    lines = report.splitlines()
    headings = _sections(lines, _AGENT_HEADER)
    if not headings:
        return None
    if len(headings) > 1:
        raise ValueError("expected at most one " + AGENT_STEPS_HEADING)
    return _section_steps(lines, headings[0], "agent steps")


def parse_agent_steps(report, say=lambda line: None):
    """Steps an agent must do after the merge (mahler#2398), as a list.

    The section is optional and never worth an attempt: anything unreadable is
    logged through `say` and read as no steps.
    """
    try:
        return _read_agent_steps(report) or []
    except ValueError as exc:
        say(f"post-merge agent steps ignored \u2014 {exc}")
        return []


def agent_steps_key(project, n):
    return f"agent_steps:{project}#{n}"


def stored_agent_steps(led, project, n):
    try:
        steps = json.loads(led.get_kv(agent_steps_key(project, n)) or "[]")
    except ValueError:
        return []
    return [s for s in steps if isinstance(s, str)] if isinstance(steps, list) else []


def _neutralize_closing_phrases(text):
    protected = [False] * len(text)

    def protect(start, end):
        protected[start:end] = [True] * (end - start)

    comment_start = 0
    while True:
        start = text.find("<!--", comment_start)
        if start == -1:
            break
        end = text.find("-->", start + 4)
        end = len(text) if end == -1 else end + 3
        protect(start, end)
        comment_start = end

    offset = 0
    fence = None
    for line in text.splitlines(keepends=True):
        marker = re.match(r"^\s*(?:\d+\.\s+)?(`{3,}|~{3,})", line)
        if fence:
            protect(offset, offset + len(line))
            if (marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
                    and not line[marker.end():].strip()):
                fence = None
        elif marker:
            fence = marker[1]
            protect(offset, offset + len(line))
        elif re.match(r"^\s*(?:\d+\.\s*)?>", line):
            protect(offset, offset + len(line))
        offset += len(line)

    i = 0
    while i < len(text):
        if protected[i] or text[i] != "`":
            i += 1
            continue
        run_end = i + 1
        while run_end < len(text) and text[run_end] == "`":
            run_end += 1
        run_length = run_end - i
        search = run_end
        closed = False
        while search < len(text):
            close = text.find("`", search)
            if close == -1:
                break
            close_end = close + 1
            while close_end < len(text) and text[close_end] == "`":
                close_end += 1
            if (close_end - close == run_length
                    and not any(protected[close:close_end])):
                protect(i, close_end)
                i = close_end
                closed = True
                break
            search = close_end
        if not closed:
            i = run_end

    replacements = []
    for match in _CLOSING_PHRASE.finditer(text):
        if not any(protected[match.start():match.end()]):
            replacements.append((match.start(), match.end(), f"`{match[0]}`"))
    for start, end, replacement in reversed(replacements):
        text = text[:start] + replacement + text[end:]
    return text


def _record_agent_steps(e, report):
    """Keep the agent steps apart from the owner's, and put them on the PR."""
    before = stored_agent_steps(e.led, e.project, e.number)
    unreadable = []
    steps = parse_agent_steps(report, unreadable.append)
    for line in unreadable:
        e.ctx.say(f"{e.project}#{e.number}: {line}")
    if (unreadable or not _sections(report.splitlines(), _AGENT_HEADER)) and e.run["role"] == "fix":
        steps = before                          # a fix continues the earlier work
    else:
        steps = [redact(step) for step in steps]
        e.led.set_kv(agent_steps_key(e.project, e.number), json.dumps(steps) if steps else None)
    if not steps and not before:
        return
    # The independent reviewer reads the PR body. Merge, so that an earlier run's
    # stored text survives and a replaced list doesn't linger.
    section = _neutralize_closing_phrases(
        "\n".join(f"{i}. {step}" for i, step in enumerate(steps, 1)) or "None")
    key = f"pr-body:{e.project}#{e.number}"
    e.led.set_kv(key, merge_pr_body(e.led.get_kv(key) or "", f"{AGENT_STEPS_HEADING}\n{section}"))


def _manual_steps_recorded(e):
    report = e.log.get("terminal_report", e.log.get("final") or "")
    # Both sources belong to this run. Never reuse an earlier run's PR-body KV.
    report += "\n\n" + (e.pr_body or "")
    try:
        steps = parse_manual_steps(report)
    except ValueError as exc:
        # The code is finished and verified; an unreadable handoff must not
        # cost an attempt or escalate (mahler#1920). Ship with a sentinel.
        e.ctx.say(f"{e.project}#{e.number}: manual owner handoff unreadable \u2014 {exc}")
        steps = MANUAL_STEPS_UNREADABLE
    e.led.upsert_item(e.project, e.number, manual_steps=steps)
    _record_agent_steps(e, report)
    return True


def split_needs_you(rest):
    """A NEEDS-YOU line's rest, split on its last ` OPTIONS:` (case-insensitive,
    mahler#248) -> (question, options). Options are the `|`-separated choices
    after it: stripped, blanks dropped, capped at 3, each cut to 40 characters.
    With no `OPTIONS:`, the question is the whole rest and options are empty."""
    if not rest:
        return rest, []
    idx = rest.lower().rfind(" options:")
    if idx == -1:
        return rest, []
    question = rest[:idx].rstrip()
    choices = rest[idx + len(" options:"):].split("|")
    options = [c.strip()[:MAX_OPTION_LEN] for c in choices if c.strip()]
    return question, options[:MAX_OPTIONS]


OWNER_CATEGORIES = ("product", "money", "credentials", "data-policy", "irreversible")

_CATEGORY_TAG = re.compile(r"^\s*\[([A-Za-z-]+)\]\s*")


def parse_needs_you_category(rest):
    """A NEEDS-YOU rest -> (category|None, rest_without_tag). The category is
    the lowercased leading `[tag]`; an unknown tag is still reported (and
    stripped) so the caller can refuse it, and no tag gives None (D52)."""
    if not rest:
        return None, rest
    m = _CATEGORY_TAG.match(rest)
    if not m:
        return None, rest
    return m.group(1).lower(), rest[m.end():]


def _resolve_ended_at(led, run):
    """Derive a completed run's end time from the status/exit file modification
    time when it is between started_at and the current ledger time. Falls back
    to the current ledger time when missing, unreadable, before the start, or in
    the future."""
    now = led.now()
    status_path = row_get(run, "status_path")
    started_at = row_get(run, "started_at")
    if not status_path or not started_at:
        return now
    try:
        started = parse(started_at)
        if not started:
            return now
        started_utc = started.astimezone(timezone.utc) if started.tzinfo else started.replace(tzinfo=timezone.utc)
        now_utc = now.astimezone(timezone.utc) if getattr(now, "tzinfo", None) is not None else now.replace(tzinfo=timezone.utc)
        mtime = os.stat(status_path).st_mtime
        exit_dt = datetime.fromtimestamp(mtime, tz=timezone.utc)
        if started_utc <= exit_dt <= now_utc:
            return exit_dt
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        pass
    return now


class Ending:
    """One run's ending, as the outcome handlers below need it.

    Built once by `finalize` after the log has been read, then passed to the
    one handler whose rule matches. `saved`, `keep_worktree` and `closed` are
    filled in by `_save_work` before the dispatch.
    """

    def __init__(self, ctx, run, item, pol, log, kind, verb, rest, reason, outcome):
        self.ctx, self.led, self.run, self.item, self.pol = ctx, ctx.led, run, item, pol
        self.log, self.kind = log, kind
        self.verb, self.rest, self.reason, self.outcome = verb, rest, reason, outcome
        self.project, self.number = run["project"], run["number"]
        self.saved, self.keep_worktree, self.closed = None, False, False
        self.close = (None, [])     # sync.read_close of a closed issue
        self.no_work_base = None
        self.push_failed = False    # snapshot push failed: the work is only in the kept worktree
        self.stale = False          # lease revoked or replaced: leave the item alone
        self.after_commit = []
        self.pr_body = _read_pr_body_content(ctx, run)
        self.verify_green = False
        self.verify_wait = False
        self.blocked_external = False   # prepared before the write lock
        self.blocked_check = (None, "")
        self.plan_check = None
        self.ended_at = _resolve_ended_at(self.led, run)
        self.duration_mins = None
        started_at = row_get(run, "started_at")
        if started_at:
            try:
                started = parse(started_at)
                if started:
                    started_utc = started.astimezone(timezone.utc) if started.tzinfo else started.replace(tzinfo=timezone.utc)
                    ended_utc = self.ended_at.astimezone(timezone.utc) if getattr(self.ended_at, "tzinfo", None) is not None else self.ended_at.replace(tzinfo=timezone.utc)
                    self.duration_mins = (ended_utc - started_utc).total_seconds() / 60.0
            except Exception:                   # noqa: BLE001 — an unreadable timestamp
                pass                            #   must not cost us the finalize

    def set_state(self, state, why, **cols):
        self.led.set_state(self.project, self.number, state, why, **cols)

    def ping(self, title, message, **kw):
        self.defer(self.ctx.ping, title, message, self.project, self.number, **kw)

    def defer(self, call, *args, **kwargs):
        self.after_commit.append(lambda: call(*args, **kwargs))

    def notify(self):
        for call in self.after_commit:
            call()


# ---------- what each ending means ----------

def _shippable(saved):
    """Whether a snapshot pushed commits to ship. One that holds only staged changes,
    or whose index could not be read, may have none (mahler#2361)."""
    return bool(saved and saved.get("ref") and saved.get("ahead") != 0)


def _record_handoff_index(led, project, number, saved):
    """Point the next build or fix run at this snapshot's staged version, or at none.

    A snapshot that could not read the index says nothing about what was staged, so
    it leaves the last known version alone. runner.prepare never clears this; it only
    adds `replayed_sha`, the same work on a newer base."""
    if saved.get("index_failed"):
        return
    ref = saved.get("index_ref")
    led.set_kv(runner.handoff_index_key(project, number),
               json.dumps({"ref": ref, "work_sha": saved["head_sha"]}) if ref else None)


def _verify_wait_key(project, number):
    return f"verify-wait-count:{project}#{number}"


def _fallback_verify_timeout(ctx, run, pol):
    """config.toml projects.<name>.verify_timeout > worktree .mahler/project.toml
    [verify].timeout > policy default (mahler#1976)."""
    cfg = ctx.cfg if isinstance(ctx.cfg, dict) else {}
    explicit = (cfg.get("projects") or {}).get(run["project"], {}).get("verify_timeout")
    if isinstance(explicit, (int, float)) and not isinstance(explicit, bool) and explicit > 0:
        return explicit
    wt = dict(run).get("worktree")
    if wt:
        try:
            with open(os.path.join(wt, ".mahler", "project.toml"), "rb") as f:
                t = tomllib.load(f).get("verify", {}).get("timeout")
            if isinstance(t, (int, float)) and not isinstance(t, bool) and t > 0:
                return t
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return pol.get("verify_timeout", 300)


def _retry(e):
    """No usable outcome: another attempt, or `failed` once they run out."""
    e.led.set_kv(_verify_wait_key(e.project, e.number), None)
    if e.run["role"] == "fix" and e.verb == "BLOCKED" and row_get(e.item, "pr"):
        from .ci_failures import unrelated_advisory_blocked
        if (unrelated_advisory_blocked(e.outcome)
                and e.led.get_kv(f"ci-fix:{e.run['id']}")):
            e.set_state("verifying", "rechecking CI after unrelated advisory report")
            return True
    if _repeated_build_blocker(e):
        key = f"blocker-replan:{e.project}#{e.number}"
        record = json.loads(e.led.get_kv(key) or "{}")
        if record.get("count", 0) < MAX_BLOCKER_REPLANS:
            previous = e.led.last_run(e.project, e.number, roles=("build", "fix", "sort"),
                                      exclude_run_id=e.run["id"])
            record.update(count=record.get("count", 0) + 1,
                          reasons=[previous["outcome"], e.outcome], pending=True)
            e.led.set_kv(key, json.dumps(record))
            e.set_state("inbox", "repeated build blocker — re-sort the plan", sorted_at=None)
            return True
    if (e.run["role"] == "build" and e.verb in ("BLOCKED", "YIELDED")
            and e.rest and e.reason not in NO_ATTEMPT
            and not row_get(e.run, "explore", 0)):
        e.led.set_kv(f"build-block-retry:{e.project}#{e.number}", str(e.run["id"]))
    retry_or_fail(e.ctx, e.project, e.number, e.item, e.reason, e.outcome,
                  platform=e.run["platform"], duration_mins=e.duration_mins,
                  explore=bool(row_get(e.run, "explore", 0)), run=e.run, defer=e.defer)
    return True


def _decide_key(project, number):
    return f"decide-yourself:{project}#{number}"


def _needs_you(e):
    """The agent asked a question only the owner can answer (DESIGN D13). A
    sort/build/fix/review question must declare an owner-only category; without one it
    goes back to the agent once per attempt cycle, to decide itself (D52)."""
    category, rest = parse_needs_you_category(e.rest)
    if e.run["role"] in ("sort", "build", "fix", "review"):
        if category in OWNER_CATEGORIES:
            e.rest = rest
            e.owner_category = category
        else:
            question, _ = split_needs_you(rest)
            key = _decide_key(e.project, e.number)
            cycle = e.led.get_kv(f"attempt_cycle:{e.project}#{e.number}") or ""
            try:
                prior = json.loads(e.led.get_kv(key) or "{}")
            except ValueError:
                prior = {}
            if prior.get("cycle") != cycle:
                e.led.set_kv(key, json.dumps({"question": question, "cycle": cycle}))
                resume = "verifying" if e.run["role"] == "review" else (
                    "ready" if e.item["sorted_at"] else "inbox")
                e.set_state(resume,
                            "agent asked a non-owner question — deciding it (D52)")
                return True
            e.rest = rest
    else:
        e.rest = rest
        if category in OWNER_CATEGORIES:
            e.owner_category = category
    return _park_needs_you(e)


def _park_needs_you(e):
    e.led.set_kv(_verify_wait_key(e.project, e.number), None)
    question, options = split_needs_you(e.rest)
    category = getattr(e, "owner_category", None)
    # The tag rides on the transition detail only; items.question and pings stay clean.
    why = f"[{category}] {question}" if category in OWNER_CATEGORIES else question
    e.set_state("needs_you", why, question=question, options=json.dumps(options))
    e.ping(f"Mahler needs you — {e.project} #{e.number}", question or e.item["title"],
           priority="high", tags="question", console=True, card=True)
    return True


# Deliberately full-match a small request grammar. A GitHub mention alone must
# never swallow an unrelated credential request or a mixed owner decision.
_GITHUB_WRITE_OPERATION = (
    r"(?:push (?:the |my )?branch|"
    r"(?:record|post) (?:parent |issue )evidence|"
    r"(?:comment on|edit|update) (?:the )?(?:parent|issue|parent issue)|"
    r"create (?:the )?(?:linked )?(?:P1 )?follow-up)")
_GITHUB_WRITE_REQUEST = re.compile(
    r"(?:please\s+)?(?:grant|restore|provide|enable|permit|allow|authorize)\s+"
    r"(?:the run['’]s\s+)?(?:authorized\s+)?"
    r"(?:github(?:\s+identity|\s+cli)?\s+(?:write|push|comment|issue[- ](?:write|edit))\s+access|"
    r"github\s+cli\s+access|(?:a\s+)?push\s+path)"
    r"(?:\s+for this run)?"
    r"(?:\s+so (?:I can " + _GITHUB_WRITE_OPERATION +
    r"(?: and " + _GITHUB_WRITE_OPERATION + r")*|git push stops returning 403))?"
    r"[.?!]?", re.IGNORECASE)

_PR_BODY_WRITE_ASK = re.compile(
    r"(?:"
    r"(?:gh pr edit|PR body edit) (?:returned|failed(?: with)?|got) (?:HTTP )?403"
    r"(?:[: (]+Resource not accessible by integration\)?)?"
    r"(?:[;:. ]+the repo owner must add it via GitHub)?"
    r"|the repo owner must add (?:it|the PR body section) via GitHub"
    r"|(?:please )?accept PR #\d+ as[- ]is or update its body"
    r")[.?!]?", re.IGNORECASE)
_PR_BODY_OPTIONS_SUFFIX = re.compile(
    r"\s+(?:\[options:[^\[\]\r\n]*\]|options:[^\r\n]*)\s*$", re.IGNORECASE)


def _is_pr_body_write_ask(rest):
    question = _PR_BODY_OPTIONS_SUFFIX.sub("", (rest or "").strip())
    return bool(_PR_BODY_WRITE_ASK.fullmatch(question))


def _asks_github_write_access(e):
    if e.verb != "NEEDS-YOU" or e.run["role"] not in ("build", "fix"):
        return False
    category, rest = parse_needs_you_category(e.rest)
    if category in (None, "credentials", "product") and _is_pr_body_write_ask(rest):
        return True
    if category not in (None, "credentials"):
        return False
    # Include OPTIONS in the match: unknown alternatives may be owner decisions.
    return bool(_GITHUB_WRITE_REQUEST.fullmatch((rest or "").strip()))


_RUN_GH_AUTH = re.compile(
    r"\bGH_TOKEN\b|\bgh auth (?:status|token|login)\b|"
    r"\bgh (?:cli )?(?:has |is |with )?(?:invalid|expired|unauthorized|bad|missing)\b",
    re.IGNORECASE)


def _run_gh_auth_failure(e):
    """The run's injected gh identity is infrastructure, not an owner decision."""
    if e.run["role"] not in ("sort", "build", "fix"):
        return False
    if e.verb not in (None, "NEEDS-YOU"):
        return False
    text = e.rest or "\n".join(
        (e.log.get(key) or "")[-4000:] for key in ("last_text", "last_error"))
    if e.verb == "NEEDS-YOU":
        return bool(_RUN_GH_AUTH.search(text))
    return any(_RUN_GH_AUTH.search(line) and re.search(
        r"\b(?:invalid|expired|unauthorized|bad|missing|failed|failing|failure|"
        r"denied|not logged in)\b", line, re.IGNORECASE)
        for line in text.splitlines())


def _ended_run_gh_auth(e):
    e.led.set_kv(_decide_key(e.project, e.number), None)
    resume = ("verifying" if e.run["role"] == "fix" and e.item["pr"] else
              "ready" if e.item["sorted_at"] else "inbox")
    e.set_state(resume, "run GitHub auth failed — retry with a fresh run identity",
                **_fix_charge_refund(e))
    return True


def ensure_needs_you_comments(ctx, projects):
    """Reconcile owner questions after any setter, including interrupted delivery."""
    if ctx.dry_run:
        return
    from .redact import redact
    for project in projects:
        name = project["name"]
        if project.get("enabled") is False:
            continue
        for item in ctx.led.items(name, states=("needs_you",)):
            number = item["number"]
            try:
                run = ctx.led.last_run(name, number)
                marker = f"<!-- mahler:needs-you run={run['id'] if run else 0} -->"
                question = redact(item["question"] or "Retry now or park?")
                options = json.loads(item["options"] or "[]")
                body = f"<!-- mahler:agent -->\n{marker}\n\n{question}"
                if options:
                    body += "\n\nOptions:\n" + "\n".join(f"- {redact(option)}" for option in options)
                gh = ctx.gh(name)
                comments = gh.issue_comments(number)
                if not any(marker in (comment.get("body") or "")
                           and question in (comment.get("body") or "")
                           for comment in comments):
                    gh.comment(number, body)
            except Exception as err:  # One failed delivery must not break the tick.
                ctx.say(f"{name}#{number}: needs-you backfill failed — {err}")


def _ended_write_access_ask(e):
    """Saved work already went through the conductor's push path in _save_work."""
    category, rest = parse_needs_you_category(e.rest)
    pr_body_ask = _is_pr_body_write_ask(rest)
    if pr_body_ask:
        cycle = e.led.get_kv(f"attempt_cycle:{e.project}#{e.number}") or ""
        question = ("PR body update needed: write the required sections to "
                    "MAHLER_PR_BODY_FILE for the conductor; for parent verification, "
                    "include evidence in the required evidence block. " + rest)
        e.led.set_kv(_decide_key(e.project, e.number),
                     json.dumps({"question": question, "cycle": cycle}))
    else:
        e.led.set_kv(_decide_key(e.project, e.number), None)
    if _shippable(e.saved) or e.item["branch"] or (pr_body_ask and e.run["role"] == "fix"):
        e.set_state("verifying", "GitHub writes belong to the conductor — shipping saved work",
                    summary=e.item["summary"] or e.item["title"])
    else:
        e.set_state("ready", "GitHub writes belong to the conductor — retry with local commits")
    return True


# Match unavailable access phrases, never bare words such as token or protection.
_ACCESS_BLOCKER = re.compile(
    r"\bdeployment[ -]protection\b|"
    r"\b(?:login|log[ -]in|sign[ -]in)\s+(?:is\s+)?required\b|"
    r"\b(?:missing|unavailable|needs?|requires?)\s+(?:a\s+|an\s+)?"
    r"(?:(?:database|api|access|auth|authentication|bypass)\s+)?"
    r"(?:credentials?|tokens?|passwords?)\b|"
    r"\b(?:credentials?|tokens?|passwords?)\s+(?:is\s+|are\s+)?"
    r"(?:missing|unavailable|required)\b|"
    r"\baccess\s+(?:is\s+)?(?:denied|required)\b", re.IGNORECASE)

_AUTOMATION_QUESTION = (
    "On the Mac mini, allow mahler-run to control System Events under "
    "Automation: System Events.")
_LOCKED_DESKTOP = re.compile(
    r"\b(?:locked[- ]screen|screen (?:is |was |stayed )?locked|"
    r"lock(?:ed)? shield|shield (?:has )?returned|screen was shielded)\b", re.I)
_PENDING_PERMISSION = re.compile(
    r"\b(?:pending.{0,60}(?:permission|dialog|prompt)|"
    r"(?:permission|dialog|prompt).{0,60}pending)\b", re.I)


def _automation_permission(reason):
    text = reason or ""
    if _LOCKED_DESKTOP.search(text):
        return False
    if re.search(rf"\b{desktop.DENIED_MARKER}\s+{desktop.AUTOMATION_REASON}\b", text):
        return True
    if not re.search(r"\bSystem Events\b", text, re.I):
        return False
    pending = _PENDING_PERMISSION.search(text)
    if re.search(r"\bAutomation\b", text, re.I) and pending:
        return True
    unlocked = re.search(r"\bIOConsoleLocked\s*=\s*(?:No|false)\b", text, re.I)
    trusted = re.search(r"\bAXIsProcessTrusted\s*=\s*true\b", text, re.I)
    return bool("-1712" in text and (pending or (unlocked and trusted)))


def _is_automation_blocked(e):
    return (e.verb == "BLOCKED" and e.run["role"] in ("build", "fix")
            and _automation_permission(e.rest))


def _access_blocked(e):
    # Do not copy arbitrary agent text into a new question: it could contain
    # secrets unknown to the normal redactor. The preserved handoff identifies
    # the operation; its existing redaction boundary remains unchanged.
    question = (
        f"Who will provide authorized access for the blocked operation in "
        f"{e.project} #{e.number} (run {e.run['id']}'s handoff), and how will it be "
        "supplied outside GitHub through a named secret file or environment variable "
        "to the runtime that needs it? Share only the provider, channel name and "
        "authorized scope, never secret values.")
    if e.item["state"] == "needs_you" and e.item["question"] == question:
        return True
    e.rest = question
    return _park_needs_you(e)


def _automation_blocked(e):
    key = f"blocked:{e.project}#{e.number}"
    if e.item["state"] == "needs_you" and e.item["question"] == _AUTOMATION_QUESTION:
        return True
    refund = _fix_charge_refund(e)
    if refund:
        e.led.upsert_item(e.project, e.number, **refund)
    e.rest = _AUTOMATION_QUESTION
    _park_needs_you(e)
    current = e.led.item(e.project, e.number)
    e.led.set_kv(key, json.dumps({
        "reason": f"{desktop.DENIED_MARKER} {desktop.AUTOMATION_REASON}",
        "since": iso(e.led.now()), "gui": True, "permission": desktop.AUTOMATION_REASON,
        "resume": "verifying" if e.run["role"] == "fix" and e.item["pr"] else "ready",
        "bound_at": current["state_changed_at"],
    }))
    return True


# ---------- BLOCKED on an external precondition ----------

_OUTAGE_HOST = re.compile(
    r"(?<![\w@.-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"[a-z](?:[a-z0-9-]*[a-z0-9])?(?![\w-]|\.[a-z0-9])", re.I)
_OUTAGE_SIGNAL = re.compile(
    r"\b(?:http(?:/\d(?:\.\d)?)?\s*[:=]?\s*(?:429|502|503|504)"
    r"|rate[- ]limit(?:ed|ing)?|too many requests|service unavailable|outage"
    r"|service (?:is )?down)\b", re.I)
_RETRY_AFTER = re.compile(r"\bretry[- ]after\s*[:=]?\s*(\d{1,12})\s*([smh])?\b", re.I)
_MAX_OUTAGE_RETRY_SECONDS = 6 * 60 * 60


def _external_service_outage(reason):
    if not reason or not _OUTAGE_SIGNAL.search(reason):
        return None
    host = next((match.group().lower() for match in _OUTAGE_HOST.finditer(reason)
                 if not match.group().lower().endswith((".localhost", ".local"))), None)
    if not host:
        return None
    retry = _RETRY_AFTER.search(reason)
    delay = None
    if retry:
        multiplier = {"s": 1, "m": 60, "h": 3600, "": 1}[retry.group(2).lower() if retry.group(2) else ""]
        delay = min(max(int(retry.group(1)) * multiplier, 1), _MAX_OUTAGE_RETRY_SECONDS)
    return host, delay


def _outage_key(project, number):
    return f"external-outage:{project}#{number}"


def _is_external_service_outage(e):
    return (e.run["role"] in ("build", "fix") and e.verb == "BLOCKED"
            and _external_service_outage(e.rest) is not None)


def _ended_external_service_outage(e):
    host, delay = _external_service_outage(e.rest)
    key = _outage_key(e.project, e.number)
    previous = json.loads(e.led.get_kv(key) or "{}")
    same = previous.get("host") == host
    since = previous["since"] if same else iso(e.led.now())
    checks = previous["checks"] + 1 if same else 0
    e.led.set_kv(key, json.dumps({"host": host, "since": since, "checks": checks}))
    refund = _fix_charge_refund(e)
    if refund:
        e.led.upsert_item(e.project, e.number, **refund)
    waits.hold(e.led, e.project, e.number, "external_service", e.rest,
               resume="verifying" if e.run["role"] == "fix" and e.item["pr"] else "ready",
               wake={"host": host, "retry_after": delay}, since=since, checks=checks)
    return True


def _norm(text):
    return " ".join((text or "").lower().split())


def _repeated_build_blocker(e):
    if (e.run["role"] != "build" or e.verb not in ("BLOCKED", "YIELDED")
            or not e.rest or e.reason in NO_ATTEMPT or row_get(e.run, "explore", 0)
            or (e.verb == "YIELDED" and _yield_was_delivered(e))):
        return False
    prev = e.led.last_run(e.project, e.number, roles=("build", "fix", "sort"),
                          exclude_run_id=e.run["id"])
    if not prev or e.led.get_kv(f"build-block-retry:{e.project}#{e.number}") != str(prev["id"]):
        return False
    match = re.match(r"^(?:BLOCKED|YIELDED)\s+(.+)$", row_get(prev, "outcome") or "", re.S)
    if not match:
        return False
    normalize = lambda text: _norm(re.sub(r"#\d+", "#", text))
    return bool(normalize(e.rest)) and normalize(match[1]) == normalize(e.rest)


_CONDUCTOR_CHECK = re.compile(r"conductor-check:|console[- ]walkthrough|walkthrough", re.I)


def _is_verify_conductor_check_blocker(e):
    """A parent-verify build run that ended BLOCKED because a conductor-owned /
    manual check (the console walkthrough) was not run (mahler#2296)."""
    from . import sync
    return bool(e.run["role"] == "build" and e.verb == "BLOCKED" and e.item is not None
                and _CONDUCTOR_CHECK.search(e.rest or "")
                and sync.parent_verify_parent(e.item) is not None)


def _ended_verify_blocked_check(e):
    """Park on the check (D52) without charging an attempt, so it never fails."""
    waits.hold(e.led, e.project, e.number, "conductor_check", e.rest, resume="ready")
    return True


def _blocked_dependencies(e):
    return ci_blockers.references(e.led, e.project, e.number, e.rest, e.pol['repo'])


def _ended_blocked_dependency(e):
    deps = ci_blockers.record(e, _blocked_dependencies(e))
    e.set_state("verifying" if e.item["pr"] else "ready", e.rest,
                depends=json.dumps(deps), **_fix_charge_refund(e))
    return True


def _blocked_is_external(e):
    """A build/fix BLOCKED that names a gate outside the code: its reason is
    the stop-gate text the issue itself prescribes, or repeats the previous
    build/fix run's BLOCKED reason on the same base (mahler#1080)."""
    reason = _norm(e.rest)
    if not reason:
        return False
    if reason in _norm(e.item["issue_body"] if e.item is not None else ""):
        return True
    prev = e.led.last_run(e.project, e.number, roles=("build", "fix"),
                          exclude_run_id=e.run["id"])
    return bool(prev and _norm(row_get(prev, "outcome")) == _norm(e.outcome)
                and (row_get(prev, "base_ref") or None) == (row_get(e.run, "base_ref") or None))


_PR_REF = re.compile(r"(?:\bPRs?\s*)?#(\d+)")
_BRANCH_REF = re.compile(r"\bbranch\s+[`'\"]?([\w][\w./-]*)", re.IGNORECASE)
_TAG_REF = re.compile(r"\btag\s+[`'\"]?([\w][\w./-]*)", re.IGNORECASE)
_RELEASE_WORD = re.compile(r"\b(?:release|beta)\b", re.IGNORECASE)
_STATED_TIME = re.compile(
    r"(?<![\w-])\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}"
    r"(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})(?![\w:+-])")


def _stated_time(reason):
    times = []
    for match in _STATED_TIME.finditer(reason or ""):
        try:
            times.append(datetime.fromisoformat(match.group().replace("Z", "+00:00"))
                         .astimezone(timezone.utc))
        except (ValueError, OverflowError):
            continue
    return max(times, default=None)


def _check_blocked_condition(ctx, project, number, reason):
    """-> (met, detail). met is None when the reason names nothing checkable,
    True/False when every named condition holds / one does not (or the check
    could not be made)."""
    reason = reason or ""
    prs = [int(n) for n in _PR_REF.findall(reason) if int(n) != number]
    branches = [b for b in _BRANCH_REF.findall(reason) if b.lower() not in ("exists", "must")]
    tags = [t for t in _TAG_REF.findall(reason)
            if t.lower() not in ("exists", "must", "is", "has", "needs", "should")]
    # A tag name can itself contain "release" or "beta". Only prose outside
    # the named tag can request a separate GitHub Release.
    want_release = bool(_RELEASE_WORD.search(_TAG_REF.sub("", reason)))
    if not (prs or branches or tags or want_release):
        return None, "no checkable condition"
    gh = ctx.gh(project)
    try:
        merged_at = None
        for pr in prs:
            view = gh.pr_view(pr)
            if view.get("state") != "MERGED":
                return False, f"PR #{pr} is not merged"
            merged_at = max(merged_at or "", view.get("mergedAt") or "") or None
        for branch in branches:
            gh.branch_sha(branch)
        for tag in tags:
            if not gh.get_tag_sha(tag):
                return False, f"tag {tag} does not exist yet"
        if want_release:
            rel = gh.latest_release()
            if not rel:
                return False, "no release or tag exists yet"
            if merged_at and (rel.get("publishedAt") or "") <= merged_at:
                return False, "no release newer than the merged PR yet"
    except (GHError, ValueError, KeyError) as exc:
        return False, f"condition not confirmable: {exc}"
    return True, "named condition is met"


def _ended_blocked_external(e):
    """Park without charging an attempt or escalating tiers. A condition that
    is already met means the block is stale: back to ready."""
    met, detail = e.blocked_check
    key = f"blocked:{e.project}#{e.number}"
    if met:
        e.led.set_kv(key, None)
        e.set_state("ready", f"blocked condition met ({detail})")
        return True
    previous = json.loads(e.led.get_kv(key) or "{}")
    record = {"reason": e.rest, "since": previous.get("since") or iso(e.led.now()),
              "checkable": met is not None}
    stated = _stated_time(e.rest)
    now = e.led.now()
    if stated and now < stated <= now + timedelta(days=waits.STATED_TIME_MAX_DAYS):
        refund = _fix_charge_refund(e)
        if refund:
            e.led.upsert_item(e.project, e.number, **refund)
        e.led.set_kv(key, json.dumps(record))
        waits.hold(e.led, e.project, e.number, "stated_time", e.rest,
                   resume="verifying" if e.item["pr"] else "ready",
                   wake={"until": iso(stated)})
        return True
    repeated_stale = (stated and stated <= now and previous.get("stale_resumed")
                      and _norm(previous.get("reason")) == _norm(e.rest))
    if stated and stated <= now and not repeated_stale:
        record["stale_resumed"] = True
        e.led.set_kv(key, json.dumps(record))
        e.set_state("ready", "stated blocked time already passed", **_fix_charge_refund(e))
        return True
    if repeated_stale:
        # Keep the loop guard: a later identical stale BLOCKED parks again
        # rather than earning another free retry. Ping only the first time.
        record.update(stale_resumed=True, stale_parked=True)
    e.led.set_kv(key, json.dumps(record))
    e.set_state("parked", f"blocked on an external precondition: {e.rest}")
    if ((repeated_stale and not previous.get("stale_parked"))
            or previous.get("reason") != e.rest):
        e.ping(f"Blocked — {e.project} #{e.number}",
               f"{e.rest} (waiting; /mahler go resumes)", priority="low", card=True)
    return True


# ---------- BLOCKED on the desktop gate (mahler#1172) ----------

# A GUI step the task cannot finish without (a smoke run) found the gate closed.
# Only the gate's own denial marker counts, so a GUI child that itself exited 75
# (or prose about a locked screen) keeps the ordinary BLOCKED handling. Waiting
# says nothing about the work, so it parks without an attempt until the gate
# would open again. A command stopped mid-run (mahler#2579) also waits a floor, so
# a console that just shielded it is not retried on the next tick.
_GUI_DEFERRED = re.compile(rf"\b{desktop.DENIED_MARKER}\b")
_GUI_INTERRUPTED = re.compile(rf"\b{desktop.DENIED_MARKER} {desktop.RUNNING_PHASE}\b")
GUI_RETRY_FLOOR = timedelta(minutes=15)


def _fix_charge_refund(e):
    """Counters to restore when a PR fix run (charged at launch by ship.py)
    never got to work; {} when nothing was charged or it was already moved on."""
    counters = ("attempts", "esc_tier", "esc_fails")
    charge = json.loads(e.led.get_kv(f"fix-charge:{e.run['id']}") or "{}")
    before, after = charge.get("before") or {}, charge.get("after") or {}
    if (e.run["role"] != "fix" or set(before) != set(counters) or set(after) != set(counters)
            or any(e.item[k] != after[k] for k in counters)):
        return {}
    e.led.set_kv(f"fix-charge:{e.run['id']}", None)
    e.led.set_kv(f"{charge['cycle']}:charged", None)   # the relaunch charges once
    return before


def _ended_gui_deferred(e):
    key = f"blocked:{e.project}#{e.number}"
    previous = json.loads(e.led.get_kv(key) or "{}")
    # A PR's fix run resumes its verify cycle (ship.py), not a fresh build.
    resume = "verifying" if e.run["role"] == "fix" and e.item["pr"] else "ready"
    record = {"reason": e.rest, "since": previous.get("since") or iso(e.led.now()),
              "checkable": False, "gui": True, "resume": resume}
    if _GUI_INTERRUPTED.search(e.rest):
        record["not_before"] = iso(e.led.now() + GUI_RETRY_FLOOR)
    e.led.set_kv(key, json.dumps(record))
    e.set_state("parked", f"GUI step deferred until the desktop gate opens: {e.rest}",
                **_fix_charge_refund(e))
    if not previous.get("gui"):
        e.ping(f"GUI run deferred — {e.project} #{e.number}",
               f"{e.rest} (retries when the mini is idle, unlocked, inside gui_window "
               "and any required Automation permission is available; manual resume "
               "still requires the desktop gate)", priority="low", card=True)
    return True


# ---------- BLOCKED on issues the run cannot file (Decision 2350) ----------

def _hands_over_drafts(e):
    """Does this ending keep the run's issue drafts? A finished run's do, also when D18
    accepts it without a STATUS line. So do those of a run a capacity stop cut short:
    the next run gets a new run directory and never sees them."""
    return e.verb in ("DONE", "BLOCKED") or (
        e.verb is None and (e.verify_green or e.reason in CAPACITY_STOPS))


def _blocked_on_unfiled_issues(e):
    return (e.verb == "BLOCKED" and e.run["role"] in ("build", "fix")
            and issue_drafts.needs_filing(e.rest))


def _ended_unfiled_issues(e):
    """The conductor files a run's drafts, so waiting for that charges no attempt.
    With nothing to file, the item parks. Once every draft has its issue, the same
    reason is an ordinary, charged BLOCKED: it must not loop for free."""
    pending = issue_drafts.unfiled(e.led, e.project, e.number)
    if not pending and issue_drafts.links(e.led, e.project, e.number):
        return _retry(e)
    refund = _fix_charge_refund(e)
    if refund:
        e.led.upsert_item(e.project, e.number, **refund)
    if not pending:
        return _ended_blocked_external(e)
    waits.hold(e.led, e.project, e.number, "issue_drafts", e.rest,
               resume="verifying" if e.run["role"] == "fix" and e.item["pr"] else "ready")
    return True


def _gui_gate_open(ctx, project):
    """-> (open, detail): the D40 gate as a --scheduled run would see it now."""
    try:
        pol = ctx.policy(project)
        window = config.parse_gui_window(pol["gui_window"])
        cfg = getattr(ctx, "cfg", None) or config.load()
        return True, desktop.run_check(pol["gui_idle_minutes"], window, scheduled=True,
                                             cfg=cfg, led=ctx.led)
    except desktop.Deferred as exc:
        return False, str(exc)
    except (KeyError, ValueError) as exc:
        return False, f"gate settings unreadable: {exc}"


def recheck_blocked(ctx, projects):
    """Tick pass: move parked items back to ready once the checkable
    condition in their BLOCKED reason is met, or, for a deferred GUI step,
    once the desktop gate would open."""
    if ctx.dry_run:
        return
    led = ctx.led
    for pol in projects:
        project = pol["name"]
        for item in led.items(project, ["parked", "needs_you"]):
            n = item["number"]
            key = f"blocked:{project}#{n}"
            try:
                raw_record = led.get_kv(key)
                record = json.loads(raw_record or "null")
                permission_hold = (item["state"] == "needs_you" and record
                                   and record.get("permission") == desktop.AUTOMATION_REASON
                                   and record.get("gui")
                                   and record.get("bound_at") == item["state_changed_at"]
                                   and item["question"] == _AUTOMATION_QUESTION)
                if item["state"] == "needs_you" and not permission_hold:
                    continue
                if record and record.get("gui"):
                    if record.get("not_before") and led.now() < parse(record["not_before"]):
                        continue
                    met, detail = _gui_gate_open(ctx, project)
                    if met and re.search(rf"\b{desktop.DENIED_MARKER} "
                                         rf"{desktop.AUTOMATION_REASON}\b",
                                         record.get("reason", "")):
                        try:
                            desktop.probe_automation()
                        except desktop.Deferred:
                            continue
                elif not record or not record.get("checkable"):
                    continue
                else:
                    met, detail = _check_blocked_condition(ctx, project, n, record["reason"])
                if met:
                    with led._tx():
                        cur = led.item(project, n)
                        valid_hold = (permission_hold and cur["state"] == "needs_you"
                                      and cur["question"] == _AUTOMATION_QUESTION
                                      and cur["state_changed_at"] == record["bound_at"])
                        if ((cur["state"] == "parked" and not permission_hold)
                                or valid_hold) and led.get_kv(key) == raw_record:
                            led.set_kv(key, None)
                            back = (record.get("resume") or "ready") if cur["pr"] else "ready"
                            extra = {"question": None, "options": "[]"} if valid_hold else {}
                            led.set_state(project, n, back,
                                          f"blocked condition met ({detail})", **extra)
            except Exception as exc:            # noqa: BLE001 — never break the tick
                ctx.say(f"{project}#{n}: blocked recheck failed: {type(exc).__name__}")


def _sorted_ready(e):
    from . import sync
    key = f"blocker-replan:{e.project}#{e.number}"
    record = json.loads(e.led.get_kv(key) or "{}")
    body, deps, note = e.plan_check or (None, [], "")
    e.led.set_kv(f"plan-note:{e.project}#{e.number}", note)
    e.led.set_kv(f"etag:{e.project}", None)
    if body is not None:
        for dep in json.loads(e.item["depends"] or "[]"):
            if dep not in deps:
                deps.append(dep)
        e.led.upsert_item(e.project, e.number, issue_body=body, depends=json.dumps(deps))
    rej_key = f"plan-policy-rejects:{e.project}#{e.number}"
    # Any identical "Rewrite the plan..." bounce (policy or dependency) three
    # times running parks the item instead of re-sorting forever (mahler#2055).
    if note and note.startswith("Rewrite the plan"):
        rej = json.loads(e.led.get_kv(rej_key) or "{}")
        count = rej.get("count", 0) + 1 if rej.get("note") == note else 1
        e.led.set_kv(rej_key, json.dumps({"note": note, "count": count}))
        if count >= 3:
            e.led.set_kv(rej_key, None)
            e.rest = note
            return _park_needs_you(e)
    else:
        e.led.set_kv(rej_key, None)
    if note:
        e.set_state("inbox", note, sorted_at=None)
    elif record.get("pending"):
        record["pending"] = False
        e.led.set_kv(key, json.dumps(record))
        state = plan_check.sorted_state(e.ctx, e.project, e.number,
                                        e.led.get_kv(f"launch_head:{e.run['id']}"))
        e.set_state(state, "re-sorted after repeated build blocker", sorted_at=iso(e.led.now()),
                    attempts=0, esc_tier=0, esc_fails=0)
    elif (e.led.open_children(e.project, e.number)
          and not re.search(r"<!-- mahler:parent-verify(?:-followup)?:\d+:",
                            (e.led.item(e.project, e.number)["issue_body"] or ""))):
        # A goal with unfinished sub-issues is never built (mahler#1970).
        e.set_state("parent", "has open sub-issues", sorted_at=None)
    else:
        state = plan_check.sorted_state(e.ctx, e.project, e.number,
                                        e.led.get_kv(f"launch_head:{e.run['id']}"))
        reason = "plan check requested" if state == "plan-check" else "sorted"
        e.set_state(state, reason, sorted_at=iso(e.led.now()))
    return True


def _sorted_split(e):
    e.set_state("parent", "split into sub-issues")
    # Children fetched during planning need reconsidering before scheduling,
    # even when their GitHub content has not changed (D21, mahler#236).
    e.led.set_kv(f"etag:{e.project}", None)
    return True


def _ended_waiting(e):
    """The agent ended with STATUS: waiting (DESIGN D52, mahler#1548).

    Hold the item in a waiting state with the agent's reason instead of
    spending an attempt budget or failing the item.
    """
    from . import waits
    resume = "ready" if e.item["sorted_at"] else "inbox"
    if e.run["role"] in ("build", "fix"):
        resume = "verifying" if e.run["role"] == "fix" and e.item["pr"] else "ready"
    elif e.run["role"] == "review":
        resume = "verifying"
    reason = e.rest or "agent waiting"
    refund = _fix_charge_refund(e)
    if refund:
        e.led.upsert_item(e.project, e.number, **refund)
    prev = waits.load(e.led, e.project, e.number) or {}
    since = prev.get("since") if prev.get("cause") == "other" else None
    checks = (int(prev.get("checks") or 0) + 1) if prev.get("cause") == "other" else 0
    waits.hold(e.led, e.project, e.number, "other", reason, resume=resume,
               since=since, checks=checks)
    return True


SORT_OUTCOMES = {"READY": _sorted_ready, "SPLIT": _sorted_split, "NEEDS-YOU": _needs_you, "WAITING": _ended_waiting}


# ---------- plan-only design outcomes ----------

def _design_record_key(project, number, pr, sha):
    return f"design:{project}#{number}:{pr}:{sha}"


def _design_payload(rest):
    """Validate the finite plan or followups emitted by recipes/design.md."""
    try:
        data = json.loads(rest)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("head"), str):
        return None
    disposition = data.get("disposition")
    if disposition not in ("fix", "followups"):
        return None
        
    if disposition == "fix":
        if set(data) != {"head", "disposition", "plan"}:
            return None
        plan = data["plan"]
        if not isinstance(plan, dict) or set(plan) != {"summary", "files", "steps", "tests"}:
            return None
        if (not isinstance(plan["summary"], str) or not plan["summary"].strip()
                or not isinstance(plan["tests"], str) or not plan["tests"].strip()):
            return None
        for key in ("files", "steps"):
            values = plan[key]
            if (not isinstance(values, list) or not values or len(values) > 40
                    or any(not isinstance(value, str) or not value.strip() for value in values)):
                return None
        return data

    if disposition == "followups":
        if set(data) != {"head", "disposition", "justification", "findings"}:
            return None
        justification = data["justification"]
        if not isinstance(justification, str) or not justification.strip():
            return None
        findings = data["findings"]
        if not isinstance(findings, list) or not findings:
            return None
            
        text_to_check = justification.lower()
        for finding in findings:
            if not isinstance(finding, dict) or set(finding) != {"severity", "category", "location", "scenario", "consequence"}:
                return None
            if any(not isinstance(v, str) or not v.strip() for v in finding.values()):
                return None
            text_to_check += " " + " ".join(str(v).lower() for v in finding.values())
        normalized = re.sub(r"[\s_-]+", " ", text_to_check)
        if (re.search(r'\bsecurity\b', normalized)
                or re.search(r'\bdone when\b', normalized)
                or re.search(r'\bdata loss\b', normalized)
                or re.search(r'\b(credentials?|secrets?|passwords?|api keys?|tokens?)\b', normalized)):
            return None
        return data
        
    return None


def _prepare_design(e):
    """Accept only a result for the checkout and the current live PR head."""
    try:
        data = _design_payload(e.rest)
        if data is None or not e.item["pr"]:
            return None
        input_key = prompt.design_input_key(e.project, e.number, e.item["pr"], e.run["id"])
        source = json.loads(e.led.get_kv(input_key) or "{}")
        expected = source.get("head")
        evidence = source.get("evidence")
        checkout_head = runner.git(e.run["worktree"], "rev-parse", "HEAD")
        # Design is read-only: any uncommitted change rejects the result.
        if runner.git(e.run["worktree"], "status", "--porcelain").strip():
            return None
        view = e.ctx.gh(e.project).pr_view(e.item["pr"])
        current = view.get("headRefOid")
        if not isinstance(evidence, str) or not evidence.strip():
            return None
        if (view.get("state") != "OPEN" or not isinstance(expected, str)
                or data["head"] != expected or checkout_head != expected or current != expected):
            return None
        return {"data": data, "head": expected, "evidence": evidence}
    except (GHError, runner.GitError, OSError, TypeError, ValueError, AttributeError):
        return None


def _design_result(e, prepared):
    if prepared is None:
        e.set_state("verifying", "design run produced no usable current-head result — retrying")
        return True
    data = prepared["data"]
    result = {
        "pr": e.item["pr"], "head": prepared["head"], "run_id": e.run["id"],
        "source_review_evidence": prepared["evidence"],
        "disposition": data["disposition"],
    }
    if data["disposition"] == "fix":
        result["plan"] = data["plan"]
    elif data["disposition"] == "followups":
        result["justification"] = data["justification"]
        result["findings"] = data["findings"]
        
    e.led.set_kv(_design_record_key(e.project, e.number, e.item["pr"], prepared["head"]),
                 json.dumps(result, sort_keys=True))
    e.set_state("verifying", "design result recorded — conductor can consume it")
    return True


# ---------- review outcomes (DESIGN D11) ----------
#
# A review run never touches the worktree (recipes/review.md is read-only),
# so it skips _save_work/_dispatch entirely, the same way sort does — there
# is nothing to snapshot and no handoff comment to post. Its own comment goes
# straight to the PR (D18: the conductor posts it, in code, so a run that
# times out mid-review still leaves its verdict where the human can see it).
# The item's ledger state stays "verifying" throughout: ship.py's merge gate
# reads the kv verdict below to decide whether to merge or start a fix round.

def _review_kv_key(project, number):
    return f"review:{project}#{number}"


def _update_review_kv(e, **fields):
    key = _review_kv_key(e.project, e.number)
    cur = json.loads(e.led.get_kv(key) or "{}")
    cur.update(fields)
    e.led.set_kv(key, json.dumps(cur))
    if fields.get("verdict") in {"pass", "fail"}:
        e.led.event("review_verdict", e.project, e.number, {
            "verdict": fields["verdict"], "review_run": e.run["id"],
            "reviewed_sha": cur.get("sha")})


def _post_review_comment(e, passed, findings=""):
    pr = e.item["pr"]
    if not pr:
        return
    if passed:
        # Non-blocking notes ride along on a pass (recipes/review.md rule 4).
        notes = [n.strip() for n in (findings or "").split("|") if n.strip()]
        if notes and notes != ["no findings"]:
            lines = [f"**Review** — {e.run['platform']} found no blocking issues. "
                     "Notes (not required for merge):", ""]
            body = "\n".join(lines + [f"- {n}" for n in notes])
        else:
            body = f"**Review** — {e.run['platform']} found no blocking issues."
    else:
        lines = [f"**Review** — {e.run['platform']} found blocking issues; "
                 "the conductor will assess the next fix round:", ""]
        lines += [f"- {f.strip()}" for f in (findings or "").split("|") if f.strip()]
        body = "\n".join(lines)
    try:
        e.ctx.gh(e.project).comment(pr, body)
    except GHError as err:
        e.ctx.say(f"{e.project}#{e.number}: couldn't post the review comment — {err}")


def _prepare_review(e, verdict):
    """Fetch acceptance criteria and parse the verdict before taking the lock."""
    try:
        body = e.ctx.gh(e.project).issue_body(e.number) if (e.rest or "").lstrip().startswith("{") else ""
        return True, review.parse(verdict, e.rest, body)
    except GHError:
        return False, None
    except ValueError as err:
        e.review_error = str(err)
        e.led.event("review_rejected", e.project, e.number,
                    f"review verdict rejected by validation: {err}")
        return False, None


def _classified_review(e, verdict, prepared, defer):
    info = json.loads(e.led.get_kv(_review_kv_key(e.project, e.number)) or "{}")
    if (info.get("run_id") not in (None, e.run["id"])
            or info.get("pr", e.item["pr"]) != e.item["pr"]):
        return False  # A late finalization must not overwrite a newer review.
    valid, findings = prepared if prepared is not None else _prepare_review(e, verdict)
    if not valid:
        _review_inconclusive(e)   # Malformed verdicts must also exhaust the retry budget.
        return False
    review.remember(e, info, findings)
    _update_review_kv(e, run_id=e.run["id"], classified=findings)
    if findings is not None:
        defer(_post_review_comment, e, passed=verdict == "pass", findings=review.render(findings))
        e.review_blockers = review.render([f for f in findings if f["severity"] == "blocking"])
    return True


def _review_passed(e, prepared=None, defer=None):
    defer = defer or (lambda call, *args, **kwargs: call(*args, **kwargs))
    if not _classified_review(e, "pass", prepared, defer):
        return True
    if json.loads(e.led.get_kv(_review_kv_key(e.project, e.number)) or "{}").get("classified") is None:
        defer(_post_review_comment, e, passed=True, findings=e.rest)
    _update_review_kv(e, verdict="pass")
    history = json.loads(e.led.get_kv(f"reviewfindings:{e.project}#{e.number}") or "[]")
    e.led.set_kv(f"reviewconvergence:{e.project}#{e.number}", str(len(history)))
    e.set_state("verifying", "review passed — the conductor ships it")
    return True


def _review_failed(e, prepared=None, defer=None):
    defer = defer or (lambda call, *args, **kwargs: call(*args, **kwargs))
    if not _classified_review(e, "fail", prepared, defer):
        return True
    blockers = getattr(e, "review_blockers", e.rest)
    key = f"reviewfindings:{e.project}#{e.number}"
    history = json.loads(e.led.get_kv(key) or "[]")
    # Finalization can be retried after a partial tick. A run is one review
    # round even if its outcome handler executes more than once.
    if not any(round_["run_id"] == e.run["id"] for round_ in history):
        review = json.loads(e.led.get_kv(_review_kv_key(e.project, e.number)) or "{}")
        history.append({"sha": review.get("sha"), "findings": blockers or "",
                        "at": iso(e.led.now()), "run_id": e.run["id"],
                        "platform": e.run["platform"]})
        if review.get("classified") is not None:
            history[-1]["classified"] = review["classified"]
        history[-1]["pr"] = e.item["pr"]
        e.led.set_kv(key, json.dumps(history))
    if json.loads(e.led.get_kv(_review_kv_key(e.project, e.number)) or "{}").get("classified") is None:
        defer(_post_review_comment, e, passed=False, findings=e.rest)
    _update_review_kv(e, verdict="fail", findings=blockers or "")
    e.set_state("verifying", "review found blocking issues — the conductor starts a fix")
    return True


REVIEW_INCONCLUSIVE_CAP = 3


def _inconclusive_wait(e, reason, sha):
    """Reviews keep ending without a verdict: wait (D52), never an owner ping. The
    wake resets the count and prefers a reviewer outside the inconclusive set."""
    waits.hold(e.led, e.project, e.number, "review_inconclusive", reason,
               resume="verifying", wake={"sha": sha})


def _review_inconclusive(e):
    """No usable verdict (crash, timeout, quota, an unmatched STATUS verb):
    clear any stale kv record so ship.py's gate starts a fresh review run
    next tick, instead of either merging on a verdict never reached or
    waiting forever on one that will never arrive."""
    # DESIGN D18: a missing STATUS line is never turned into a verdict by
    # parsing findings; the reviewer did not commit to pass/fail.
    info = json.loads(e.led.get_kv(_review_kv_key(e.project, e.number)) or "{}")
    if info.get("run_id") not in (None, e.run["id"]):
        return True
    # Finalization can replay after the review record is cleared; a run that
    # already hit the cap keeps its question instead of reverting to verifying.
    capped_key = f"reviewinconclusive_capped:{e.project}#{e.number}"
    try:
        capped = json.loads(e.led.get_kv(capped_key) or "{}")
    except ValueError:
        capped = {}
    if capped.get("run_id") == e.run["id"]:
        _inconclusive_wait(e, capped["question"], capped.get("sha"))
        return True
    sha = info.get("sha")
    seen = []
    if sha:
        key = f"reviewinconclusive:{e.project}#{e.number}:{sha}"
        try:
            seen = json.loads(e.led.get_kv(key) or "[]")
        except ValueError:
            seen = []
        if e.run["id"] not in [r.get("run_id") for r in seen]:
            if getattr(e, "reason", None) not in (*CAPACITY_STOPS, "silent", "zero_turns"):
                # The raw payload lets a later parser fix recover it (waits, #2327).
                entry = {"run_id": e.run["id"], "platform": e.run["platform"], "sha": sha,
                         "verb": getattr(e, "verb", None), "text": getattr(e, "rest", None) or ""}
                if getattr(e, "review_error", None):
                    entry["error"] = e.review_error
                seen.append(entry)
                e.led.set_kv(key, json.dumps(seen))
    e.led.set_kv(_review_kv_key(e.project, e.number), None)
    if getattr(e, "reason", None) in (*CAPACITY_STOPS, "silent", "zero_turns"):
        # Launch/credit/quota failures say nothing about the PR head;
        # they must not push it toward the cap.
        e.set_state("verifying", f"review run ended without a verdict ({e.outcome}) — retrying")
        return True
    if len(seen) == REVIEW_INCONCLUSIVE_CAP and sha:
        # Try a stronger reviewer once before parking (ship._review_preference).
        e.led.set_kv(f"reviewescalate:{e.project}#{e.number}:{sha}", "1")
        e.set_state("verifying", "reviews ended without a verdict — retrying with a stronger reviewer")
        return True
    if len(seen) > REVIEW_INCONCLUSIVE_CAP or (len(seen) >= REVIEW_INCONCLUSIVE_CAP and not sha):
        names = ", ".join(sorted({r["platform"] for r in seen if r.get("platform")}))
        reason = (f"{len(seen)} reviews of this PR head ended without a verdict "
                  f"(platforms: {names}); retrying later with another reviewer")
        e.led.set_kv(capped_key, json.dumps({"run_id": e.run["id"], "question": reason,
                                             "sha": sha}))
        _inconclusive_wait(e, reason, sha)
        return True
    e.set_state("verifying", f"review run ended without a verdict ({e.outcome}) — retrying")
    return True


REVIEW_OUTCOMES = {"REVIEW-PASS": _review_passed, "REVIEW-FAIL": _review_failed,
                   "NEEDS-YOU": _needs_you}


def _no_work_key(e):
    return f"no_work_done:{e.project}#{e.number}"


def _repeated_no_work(e):
    if e.run["role"] != "build" or not e.no_work_base:
        return False
    from . import sync
    if (sync.parent_verify_parent(e.item) is not None
            and no_change.read(e.led, e.project, e.number).get("phase") == "rejected"):
        return False
    key = _no_work_key(e)
    signature = [e.no_work_base, " ".join((e.rest or "").split())]
    record = json.loads(e.led.get_kv(key) or "{}")
    if record.get("signature") != signature:
        record = {"signature": signature, "runs": [], "surfaced": False}
    if e.run["id"] not in record["runs"]:
        record["runs"].append(e.run["id"])
    repeated = len(record["runs"]) >= 2
    if repeated:
        reason = ("Repeated no-work DONE: two distinct builds left clean worktrees "
                  "with zero commits ahead of the same base and the same explanation. "
                  "Automatic retries paused pending independent verification.")
        e.set_state("parked", reason)
        if not record["surfaced"]:
            e.defer(_surface_no_work, e, key, record, reason)
    e.led.set_kv(key, json.dumps(record))
    return repeated


def _surface_no_work(e, key, record, reason):
    """A failed delivery leaves finalization pending; retry only unsent steps."""
    if not record.get("commented"):
        gh = e.ctx.gh(e.project)
        marker = f"<!-- mahler:no-work-done run={record['runs'][1]} -->"
        # A failed response may still have submitted the comment. Recover its
        # receipt before posting again, including after a daemon restart.
        if not any(marker in comment["body"] for comment in gh.issue_comments(e.number)):
            gh.comment(e.number,
                       "<!-- mahler:agent -->\n" + marker
                       + "\n**Repeated no-work DONE — parked**\n\n"
                       + reason + f"\n\nBase: `{record['signature'][0]}`. "
                       + f"Runs: {', '.join(map(str, record['runs']))}."
                       + f"\n\nExplanation: {record['signature'][1]}")
        record["commented"] = True
        e.led.set_kv(key, json.dumps(record))
    e.ctx.ping(f"No-work builds paused — {e.project} #{e.number}", reason,
               e.project, e.number, priority="low")
    record["surfaced"] = True
    e.led.set_kv(key, json.dumps(record))


def _parent_evidence_recorded(e):
    """A parent-verify build's DONE must carry the evidence block (mahler#1267).

    The conductor, not the run, writes to GitHub: record the parsed block for
    `sync.post_parent_evidence`, once per run. -> False (with the outcome set)
    when the block is missing or malformed, so the item retries instead of
    closing silently. Other items pass through untouched.
    """
    from . import sync
    if row_get(e.run, "role") != "build" or e.item is None:
        return True
    parent = sync.parent_verify_parent(e.item)
    if parent is None:
        return True
    text = (e.log.get("final") or e.log.get("terminal_report")
            or e.log.get("last_text") or "")
    try:
        entries = sync.parse_parent_evidence(text)
    except ValueError as exc:
        if str(exc) != "evidence block missing":
            e.outcome = f"parent-verify evidence for #{parent} unusable: {exc}"
            return False

        def contradicts(text):
            return any(verb is not None and verb != "DONE"
                       for verb, _ in (platforms.status_line(line) for line in text.splitlines()))

        entries = None
        if not contradicts(text):
            for result in reversed(e.log.get("results", [])):
                try:
                    candidate = sync.parse_parent_evidence(result)
                except ValueError:
                    if contradicts(result):
                        break
                    continue
                if not contradicts(result.rsplit(sync.EVIDENCE_END, 1)[-1]):
                    entries = candidate
                break
        if entries is None:
            e.outcome = f"parent-verify evidence for #{parent} unusable: {exc}"
            return False
    key = sync.evidence_key(e.project, e.number, e.run["id"])
    if not e.led.get_kv(key):
        e.led.set_kv(key, json.dumps({"parent": parent, "verify": e.number, "run": e.run["id"],
                                      "entries": entries, "done": False,
                                      "claim_review_required": bool(
                                          getattr(e, "no_work_base", None))}))
    return True


MAX_NO_CHANGE_REFUSALS = no_change.MAX_NO_CHANGE_REFUSALS


def _refuse_repeat_no_change(e):
    """A no-change claim was already rejected: refuse another, charging no attempt."""
    record = no_change.read(e.led, e.project, e.number)
    if record.get("phase") != "rejected":
        return False
    from . import sync
    if sync.parent_verify_parent(e.item) is not None:
        return False
    refusals = record.setdefault("refusals", [])
    if e.run["id"] not in [r.get("run") for r in refusals]:
        refusals.append({"run": e.run["id"], "platform": e.run["platform"]})
    no_change.save(e.led, e.project, e.number, record)
    if len(refusals) >= MAX_NO_CHANGE_REFUSALS:
        e.set_state("parked", "repeated no-change DONE after a rejected claim: builds must "
                              "change code or end BLOCKED/NEEDS-YOU")
    else:
        e.set_state("ready", "no-change DONE refused: the earlier claim was rejected; "
                             "next build must change code")
    return True


def _ended_done(e):
    """D18: the run's own job is finished. The conductor (code, not another
    agent) ships it from here: push, PR, CI, merge. A DONE build is a success,
    not a failed attempt — no attempt is counted, and the item leaves the ready
    queue into `verifying`."""
    if not _manual_steps_recorded(e):
        return _retry(e)
    if e.push_failed and e.run["role"] in ("build", "fix"):
        # The finished commits exist only in the kept worktree (mahler#2323):
        # never ship the old branch or report a push that did not happen.
        return _push_failed_done(e)
    e.led.set_kv(_verify_wait_key(e.project, e.number), None)
    e.led.set_kv(_decide_key(e.project, e.number), None)
    if e.run["role"] == "fix":
        # A fix's DONE goes back to verifying on the same PR: the new SHA
        # re-triggers CI. The summary stays the build's.
        e.set_state("verifying", "fix pushed — CI re-runs on the new SHA")
        e.ping(f"Fix pushed — {e.project} #{e.number}",
               f"{e.run['platform']} ended DONE; CI re-runs on the PR", priority="low", card=True)
        return True
    if not _parent_evidence_recorded(e):
        return _retry(e)                        # parent-verify DONE without usable evidence
    if _repeated_no_work(e):
        return True
    stale_closed_pr = False
    if e.no_work_base and e.item["pr"]:
        try:
            view = e.ctx.gh(e.project).pr_view(e.item["pr"])
            stale_closed_pr = (view.get("state") == "CLOSED" and not view.get("mergedAt"))
        except (GHError, ValueError) as exc:
            e.ctx.say(f"{e.project}#{e.number}: couldn't confirm whether PR "
                      f"#{e.item['pr']} is closed — preserving the regular ship path: {exc}")
    if e.no_work_base and (not e.item["pr"] or stale_closed_pr):
        if stale_closed_pr:
            e.led.upsert_item(e.project, e.number, pr=None, branch=None)
            e.led.set_kv(f"ship_snapshot:{e.project}#{e.number}", None)
        if e.run["role"] == "build" and not e.item["pr"] and _refuse_repeat_no_change(e):
            return True
        no_change.begin(e)
        return True
    if not (_shippable(e.saved) or e.item["branch"]):
        return _retry(e)                        # DONE, but nothing (or nothing committed) to ship
    e.led.set_kv(f"push_failures:{e.project}#{e.number}", None)
    e.set_state("verifying", "build done — the conductor ships it",
                summary=e.rest or e.item["title"])
    e.ping(f"Build finished — {e.project} #{e.number}",
           f"{e.run['platform']} ended DONE; the conductor opens the PR next",
           priority="low", card=True)
    return True


def _ended_parked(e):
    e.set_state("parked", "parked while running")
    return True


def _ended_preempted(e):
    cur = e.led.lease(e.project, e.number)
    if cur and cur["kind"] == "interactive":
        e.set_state("working", "handed to your session")
    else:
        e.set_state("ready", "handoff (preempted)")
    saved = e.saved or {}
    where = (saved.get("ref") or saved.get("index_ref")
             or (e.run["worktree"] if e.keep_worktree else "nothing new to save"))
    e.ping(f"Handoff to you — {e.project} #{e.number}",
           f"{e.run['platform']} stepped aside; its work is on {where}", priority="low", card=True)
    return True


def _yield_was_delivered(e):
    return bool(row_get(e.run, "yield_at")) or e.reason == "preempted"


def _matches_unsolicited_yield(e):
    if e.verb != "YIELDED" or _yield_was_delivered(e):
        return False
    e.reason = "unsolicited_yield"
    return True


def _ended_out_of_reach(e):
    """Quota or a lost lease: the item goes back in the queue for whichever
    platform can afford it next (D9)."""
    state = ("verifying" if e.reason in CAPACITY_STOPS
             and e.run["role"] == "fix" and e.item["pr"] else "ready")
    e.set_state(state, f"handoff ({e.reason})")
    # Credit exhaustion is deliberately quiet until it lasts a day. The
    # platform-level alert is emitted by _record_credit_failure, not once per
    # item that happened to be leased when the outage was discovered.
    if e.reason not in ("no_credit", "model_unavailable", "auth_denied"):
        e.ping(f"Handoff — {e.project} #{e.number}",
               f"{e.run['platform']} stopped ({e.reason}); next platform picks it up",
               priority="low", card=True)
    return True


def _ended_unconfirmed(e):
    """D18 fallback: no STATUS line (or a timeout after DONE), but the branch
    may still be done — both when the run exited cleanly without STATUS and
    when it timed out with green tests on committed or uncommitted work
    (mahler#145). A Cline run gets one resume before we give up (mahler#17).
    -> False when that nudge restarted it, so finalize leaves it alone."""
    if e.verify_green:
        if not _manual_steps_recorded(e):
            return _retry(e)
        _apply_verify_fallback(e)
        return True                             # handled — state set to verifying
    if (not e.ctx.led.get_kv(f"verify_failed:{e.run['id']}") and e.reason is None
            and _try_cline_nudge(e.ctx, e.run, e.kind, e.log, e.pol)):
        return False                            # alive again — finalized when it ends
    if e.verify_wait:
        # One wait per streak: waits.recheck drops wait:<item> on wake, so the
        # streak lives in its own key. A second consecutive wait counts an
        # attempt instead of looping forever (mahler#1976).
        key = _verify_wait_key(e.project, e.number)
        if int(e.ctx.led.get_kv(key) or 0) < 1:
            e.ctx.led.set_kv(key, "1")
            e.rest = "verification interrupted without STATUS; saved work retained for retry"
            return _ended_waiting(e)
        e.reason = ("verify_failed" if e.ctx.led.get_kv(f"verify_failed:{e.run['id']}")
                    else "verify_wait_exhausted")
        return _retry(e)
    if e.ctx.led.get_kv(f"verify_failed:{e.run['id']}"):
        e.reason = "verify_failed"
    return _retry(e)


def _wrong_status_retry(e):
    key = _wrong_status_key(e.project, e.number)
    record = json.loads(e.led.get_kv(key) or "{}")
    count = record.get("count", 0) + (record.get("run") != e.run["id"])
    e.led.set_kv(key, json.dumps({"count": count, "verb": e.verb, "run": e.run["id"]}))
    state = ("parked" if count > WRONG_STATUS_RETRIES else
             "verifying" if e.run["role"] == "fix" and e.item["pr"] else "ready")
    e.set_state(state, f"invalid build/fix STATUS {e.verb}; "
                      + ("retry limit reached" if state == "parked" else "retry with allowed statuses"),
                **_fix_charge_refund(e))
    return True


def _wrong_status_evidence(e):
    from . import sync
    if (e.run["role"] != "build" or not e.no_work_base or e.item["pr"]
            or sync.parent_verify_parent(e.item) is None):
        return False
    text = e.log.get("final") or e.log.get("terminal_report") or e.log.get("last_text") or ""
    try:
        sync.parse_parent_evidence(text)
    except ValueError:
        return False
    return True


# Tried in order: the first rule that matches decides the ending. The order is
# the contract — a NEEDS-YOU question outranks the reason the run stopped, and
# a confirmed yield outranks watchdog stop reasons. The verify-green fallback
# is the last word before an attempt is counted.
ENDINGS = (
    (_asks_github_write_access, _ended_write_access_ask),
    (_run_gh_auth_failure, _ended_run_gh_auth),
    (lambda e: e.verb == "NEEDS-YOU", _needs_you),
    (lambda e: e.verb == "DONE" and e.reason in (None, "quota"), _ended_done),
    (lambda e: e.verb == "YIELDED" and _yield_was_delivered(e), _ended_preempted),
    (_matches_unsolicited_yield, _retry),
    (lambda e: e.verb == "WAITING", _ended_waiting),
    (lambda e: e.reason == "parked", _ended_parked),
    (lambda e: e.reason == "preempted", _ended_preempted),
    (lambda e: e.reason in (*CAPACITY_STOPS, "lost-lease", "handoff"), _ended_out_of_reach),
    (_blocked_on_unfiled_issues, _ended_unfiled_issues),
    (_is_automation_blocked, _automation_blocked),
    (lambda e: e.verb == "BLOCKED" and e.run["role"] in ("build", "fix")
     and _GUI_DEFERRED.search(e.rest or ""), _ended_gui_deferred),
    (lambda e: e.verb == "BLOCKED" and e.run["role"] in ("build", "fix")
     and _ACCESS_BLOCKER.search(e.rest or ""), _access_blocked),
    (_is_external_service_outage, _ended_external_service_outage),
    (lambda e: e.verb == "BLOCKED" and e.run["role"] in ("build", "fix")
     and _blocked_dependencies(e), _ended_blocked_dependency),
    (_is_verify_conductor_check_blocker, _ended_verify_blocked_check),
    (_repeated_build_blocker, _retry),
    (lambda e: e.verb == "BLOCKED" and e.run["role"] in ("build", "fix")
     and e.blocked_external, _ended_blocked_external),
    (lambda e: e.verb == "BLOCKED", _retry),
    (lambda e: _wrong_status(e) and getattr(e, "wrong_status_work", False), _ended_unconfirmed),
    (lambda e: _wrong_status(e) and _wrong_status_evidence(e), _ended_done),
    (_wrong_status, _wrong_status_retry),
    (lambda e: e.verb is None and e.reason == "hung"
     and e.run["role"] in ("build", "fix")
     and _verification_in_progress(e.log, reason=e.reason), _ended_unconfirmed),
    (lambda e: (e.verb is None or e.verb == "DONE") and e.reason in (None, "timeout"),
     _ended_unconfirmed),
)


def _dispatch(e):
    """-> False when the run is alive again and must not be closed out."""
    for matches, handle in ENDINGS:
        if matches(e):
            if e.run["role"] in ("build", "fix") and handle is not _ended_external_service_outage:
                e.led.set_kv(_outage_key(e.project, e.number), None)
            return handle(e)
    if e.run["role"] in ("build", "fix"):
        e.led.set_kv(_outage_key(e.project, e.number), None)
    return _retry(e)


# ---------- finalize ----------

def _credit_state(led, platform):
    try:
        state = json.loads(led.get_kv(f"credit_state:{platform}") or "{}")
    except (TypeError, ValueError):
        state = {}
    return state if isinstance(state, dict) else {}


def _backoff_until(ctx, run, log):
    """When a quota error named its own reset time, honour it (mahler#124);
    otherwise wait the platform's flat backoff. None when quota wasn't hit."""
    if not log["quota_hit"]:
        return None
    pconf = ctx.cfg["platforms"][run["platform"]]
    if log.get("credit_exhausted"):
        # The first retry is in one hour, then 2h, 4h ... capped at a day.
        # A reset time named by the provider wins, as it does for daily caps.
        state = _credit_state(ctx.led, run["platform"])
        failures = int(state.get("failures") or 0) + 1
        minutes = log["retry_after"] if log["retry_after"] is not None else min(24 * 60, 60 * (2 ** (failures - 1)))
    else:
        minutes = log["retry_after"] if log["retry_after"] is not None \
            else pconf.get("backoff_minutes", 60)
    return iso(ctx.led.now() + timedelta(minutes=minutes))


def _record_credit_failure(ctx, run, log):
    """Persist the platform's credit outage without spending item attempts."""
    led, platform, now = ctx.led, run["platform"], ctx.led.now()
    state = _credit_state(led, platform)
    if not state.get("since"):
        state["since"] = iso(now)
    state["failures"] = int(state.get("failures") or 0) + 1
    raw = (log.get("last_error") or log.get("last_text") or "").strip()
    match = re.search(r"balance(?:\s+is)?\s+(\$-\d+(?:\.\d+)?)", raw, re.IGNORECASE)
    state["balance"] = match.group(1) if match else raw[-240:]
    state.setdefault("alerted", False)
    since = parse(state["since"])
    if since and not state["alerted"] and now - since >= timedelta(hours=24):
        detail = (f"{platform} has been out of credits since {state['since']} "
                  f"(balance {state['balance'] or 'unavailable'}); still retrying every 24h")
        led.event("credit_exhausted", detail=detail)
        ctx.ping(f"Mahler: {platform} is out of credits", detail, priority="high", tags="warning")
        state["alerted"] = True
    led.set_kv(f"credit_state:{platform}", json.dumps(state))


def _record_credit_recovery(ctx, platform):
    """Clear an outage after a real successful startup and notify once."""
    led = ctx.led
    state = _credit_state(led, platform)
    if not state:
        return
    led.clear_usage(platform, [router.HOLD])
    led.set_kv(f"hold_reason:{platform}", None)
    led.set_kv(f"credit_state:{platform}", "{}")
    led.event("credit_recovered", detail=f"{platform} recovered from an out-of-credit outage")
    if state.get("alerted"):
        ctx.ping(f"Mahler: {platform} credits recovered",
                 f"{platform} passed startup and is back in rotation.", tags="white_check_mark")


def _record_run_usage(ctx, run, kind, log):
    """Everything the run's own log says about what it spent."""
    led, until = ctx.led, _backoff_until(ctx, run, log)
    if kind == "claude":
        # one reading covers every platform sharing that Claude login (D21, D25)
        record_claude_usage(ctx, log["usage"], backoff_until=until, platform=run["platform"])
        if log.get("credit_exhausted"):
            led.record_usage(run["platform"], router.HOLD, 100.0, until)
            led.set_kv(f"hold_reason:{run['platform']}", "no_credit")
        return
    for w, pct, resets in log["usage"]:
        led.record_usage(run["platform"], w, pct, resets)
    if log.get("credit_exhausted") and cline_free.managed(ctx.cfg["platforms"][run["platform"]]):
        return          # the model billed, not the platform: handled by _model_billed
    if log.get("credit_exhausted"):
        until = _backoff_until(ctx, run, log)
        led.record_usage(run["platform"], router.HOLD, 100.0, until)
        led.set_kv(f"hold_reason:{run['platform']}", "no_credit")
    if until:
        # Variants share the login's quota, even when it has no usage probe.
        for peer in quota_peers(ctx.cfg, run["platform"]):
            for w in ctx.cfg["platforms"][peer].get("windows", router.WINDOWS):
                led.record_usage(peer, w, 100.0, until)


SNAPSHOT_TRIES = 3              # a transient push failure should not cost the finished work
SNAPSHOT_RETRY_DELAY = 3        # seconds between snapshot push tries
MAX_PUSH_FAILURES = 3           # consecutive DONE runs whose push failed, before asking the owner


def unpushed_key(project, number):
    return f"unpushed_worktree:{project}#{number}"


def _push_failed_done(e):
    """A DONE run whose snapshot push failed is not a failed attempt: the work
    exists, only the conductor's push did not land. The commits wait in the kept
    worktree (kv `unpushed_worktree:`), the item stays `ready` but unlaunchable
    (tick skips it) and each tick retries the push from that worktree
    (`retry_unpushed`). Park for the owner if it keeps failing."""
    key = f"push_failures:{e.project}#{e.number}"
    n = int(e.led.get_kv(key) or 0) + 1
    e.led.set_kv(key, str(n))
    where = e.run["worktree"]
    e.led.set_kv(unpushed_key(e.project, e.number),
                 json.dumps({"run": e.run["id"], "worktree": where}))
    refund = _fix_charge_refund(e)
    if n >= MAX_PUSH_FAILURES:
        e.led.set_kv(key, None)
        question = (f"Run {e.run['id']} finished but its work could not be pushed {n} times; "
                    f"the commits are in the kept worktree {where}")
        e.set_state("needs_you", question, question=question, options=json.dumps([]), **refund)
        e.ping(f"Push keeps failing — {e.project} #{e.number}", question,
               tags="warning", console=True, card=True)
        return True
    e.set_state("ready", f"DONE but the snapshot push failed ({n}/{MAX_PUSH_FAILURES}) — "
                         f"retrying, no attempt spent", **refund)
    e.ping(f"Push failed — {e.project} #{e.number}",
           f"{e.run['platform']} ended DONE but the push failed; work kept at {where}",
           priority="default", tags="warning", card=True)
    return True


def retry_unpushed(ctx, project, item):
    """Re-run the snapshot push from the kept worktree of a DONE run whose push
    failed. Called by the tick for `ready` items holding the kv. -> True if it did anything."""
    led = ctx.led
    number = item["number"]
    kv = unpushed_key(project, number)
    try:
        rec = json.loads(led.get_kv(kv) or "{}")
    except ValueError:
        rec = {}
    wt, run_id = rec.get("worktree"), rec.get("run")
    if not wt or not run_id or not os.path.isdir(wt):
        ctx.say(f"{project}#{number}: kept worktree is gone — dropping the unpushed record")
        led.set_kv(kv, None)
        return True
    pol = ctx.policy(project)
    try:
        saved = runner.snapshot(pol["path"], wt, run_id, number, pol.get("base", "main"),
                                env=config.run_env(ctx.cfg, config.gh_account_of(pol)))
    except (runner.GitError, OSError) as err:
        ctx.say(f"{project}#{number}: push retry failed — {err}")
        key = f"push_failures:{project}#{number}"
        n = int(led.get_kv(key) or 0) + 1
        if n >= MAX_PUSH_FAILURES:
            led.set_kv(key, None)
            question = (f"Run {run_id} finished but its work could not be pushed {n} times; "
                        f"the commits are in the kept worktree {wt}")
            led.set_state(project, number, "needs_you", question,
                          question=question, options=json.dumps([]))
            ctx.ping(f"Push keeps failing — {project} #{number}", question, project, number,
                     tags="warning", console=True, card=True)
        else:
            led.set_kv(key, str(n))
        return True
    if saved:
        _record_handoff_index(led, project, number, saved)
        if saved.get("index_failed"):       # before `kv`, which protected it until now
            led.set_kv(runner.unsaved_index_key(run_id), "1")
    if _shippable(saved):
        led.upsert_item(project, number, branch=saved["ref"])
    led.set_kv(kv, None)
    led.set_kv(f"push_failures:{project}#{number}", None)
    cur = led.item(project, number)
    if _shippable(saved) or cur["branch"]:
        led.set_state(project, number, "verifying", "build done — the conductor ships it")
        ctx.ping(f"Build finished — {project} #{number}",
                 "the push succeeded on retry; the conductor ships it next",
                 project, number, priority="low", card=True)
    if saved and saved.get("index_failed"):
        ctx.say(f"{project}#{number}: staged changes not saved, keeping worktree {wt}")
        return True
    try:
        run = led.run(run_id)
        runner.remove_worktree(pol["path"], wt, run["branch"] if run else None,
                               runner.worktree_root(pol))
    except Exception as err:    # noqa: BLE001 — the janitor sweeps leftovers
        ctx.say(f"{project}#{number}: kept worktree not removed — {err}")
    return True


def _save_work(e):
    """Whatever the run left becomes a pushed ref and a handoff comment (D9) —
    unless its own merge already closed the issue, in which case it is done.

    A stale run still snapshots and reports its work before cleanup, but cannot
    update the item whose lease epoch superseded it.
    """
    ctx = e.ctx
    if not e.stale:
        try:
            e.closed = ctx.gh(e.project).issue_state(e.number) == "CLOSED"
        except GHError:
            pass
        if e.closed:
            from . import sync
            try:
                e.close = sync.read_close(ctx, e.project, e.item)
            except (GHError, ValueError) as err:
                # Without its reason the close is unread, like a failed state
                # read. The next sync polls in full and settles it.
                e.closed = False
                e.led.set_kv(f"etag:{e.project}", "")
                ctx.say(f"{e.project}#{e.number}: close reason lookup failed — {err}")
        _mark_stale(e)
        if e.closed and not e.stale:
            return
    if not e.run["worktree"]:
        return
    for attempt in range(SNAPSHOT_TRIES):
        try:
            e.saved = runner.snapshot(e.pol["path"], e.run["worktree"], e.run["id"], e.number,
                                      e.pol.get("base", "main"),
                                      env=config.run_env(ctx.cfg, config.gh_account_of(e.pol)))
            e.keep_worktree = e.push_failed = False
            break
        except (runner.GitError, OSError) as err:
            # _FsTimeout is an OSError: a stalled snapshot keeps the worktree and
            # is retried by the next tick, never again in this one (mahler#2073).
            e.keep_worktree = e.push_failed = True
            ctx.say(f"{e.project}#{e.number}: snapshot failed, keeping worktree — {err}")
            if isinstance(err, TimeoutError):
                break
            if attempt + 1 < SNAPSHOT_TRIES:
                time.sleep(SNAPSHOT_RETRY_DELAY)
    if e.saved and e.saved.get("index_failed"):
        e.keep_worktree = True          # the only copy of what was staged (mahler#2361)
        e.led.set_kv(runner.unsaved_index_key(e.run["id"]), "1")    # past the janitor's grace too
        ctx.say(f"{e.project}#{e.number}: staged changes not saved, keeping worktree")
    done = (e.verb == "DONE" and e.reason in (None, "quota")) or _wrong_status(e)
    if (not e.saved and not e.keep_worktree
            and (not done or (e.run["role"] == "build" and not e.stale))):
        try:
            clean_base = runner.no_work_base(
                e.run["worktree"], e.pol.get("base", "main"),
                env=config.run_env(ctx.cfg, config.gh_account_of(e.pol)))
            # An unsaved dirty tree must survive cleanup even if snapshot
            # returned None (for example, a base moved during the probe).
            if clean_base is None:
                e.keep_worktree = True
            elif done:
                e.no_work_base = clean_base
        except runner.GitError as err:
            e.keep_worktree = True
            ctx.say(f"{e.project}#{e.number}: no-work evidence unknown — {err}")
    _handoff_comment(ctx, e.run, e.item, e.reason, e.outcome, e.saved, e.log, e.keep_worktree)


def _did_zero_work_for_quota(e):
    """Whether a run ended on a quota/no_credit stop without making progress."""
    if e.reason not in ("quota", "no_credit"):
        return False
    if e.run["role"] in ("sort", "review", "design", "plan-check"):
        return not e.verb
    if e.run["worktree"] and _did_no_work(e.ctx, e.run, e.log, runner.exit_code(e.run), saved=e.saved):
        return True
    saved = e.saved or {}
    return saved.get("ahead", 0) == 0 and not saved.get("dirty")


def _record_zero_work_quota(e, threshold=3):
    """Track consecutive zero-work quota/no_credit endings per item and exclude
    looping platforms after `threshold` consecutive failures."""
    led = e.led
    key = f"zero_work_quota:{e.project}#{e.number}"
    try:
        state = json.loads(led.get_kv(key) or "{}")
    except (TypeError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    plat = e.run["platform"]
    if _did_zero_work_for_quota(e):
        count = int(state.get("count") or 0) + 1 if state.get("platform") == plat else 1
        excluded = list(state.get("excluded") or [])
        if count >= threshold and plat not in excluded:
            excluded.append(plat)
        led.set_kv(key, json.dumps({"platform": plat, "count": count, "excluded": excluded}))
    elif e.reason not in ("quota", "no_credit"):
        if state:
            led.set_kv(key, None)


def _close_the_books(e, code):
    """The lease, the run row and the worktree, once the ending is decided."""
    ctx, led, run = e.ctx, e.led, e.run
    cancel_fallback_verify(ctx, run)
    # Keep item ownership and fencing through the handoff, but release run
    # capacity immediately. Watching a PR does not execute a run (D19, D24).
    # On transport failure the old lease is left to expire.
    with led._tx():
        _mark_stale(e)
        if e.stale:
            pass                        # the current holder's lease is not ours to move or release
        elif led.item(e.project, e.number)["state"] == "verifying":
            transferred, info = led.claim(
                e.project, e.number, CONDUCTOR, "auto", e.pol["auto_lease_minutes"],
                capacity=False, handoff_from=(f"run:{run['id']}", run["epoch"]))
            if transferred is None:
                detail = info.get("unavailable") or "canonical lease transfer refused"
                ctx.say(f"{e.project}#{e.number}: {detail}; existing lease left to expire safely")
        else:
            led.release(e.project, e.number, holder=f"run:{run['id']}", epoch=run["epoch"])
    update_cols = {"status": "ended", "outcome": e.outcome, "exit_code": code,
                   "ended_at": iso(getattr(e, "ended_at", None) or _resolve_ended_at(led, run))}
    if not run["stop_reason"] and e.reason:     # mahler#124: record why it stopped
        update_cols["stop_reason"] = e.reason
    from .run_usage import columns
    update_cols.update(columns(e.log, run, ctx.cfg))
    led.update_run(run["id"], **update_cols)
    _record_zero_work_quota(e)
    from . import history
    final_run = led.q1("SELECT * FROM runs WHERE id=?", (run["id"],))
    history.index_run(led, final_run,
                      base=f"origin/{e.pol.get('base', 'main')}")
    try:
        final_item = led.item(e.project, e.number)
        history.record_run_note(led, final_run, final_item, e.pol, e.verb, e.saved,
                                e.log.get("tool_counts"))
    except Exception as exc:
        ctx.say(f"{e.project}#{e.number}: run note unavailable: {type(exc).__name__}")
    _check_estimate_calibration(ctx)
    _remove_verify_checkout(e)
    runner.reap_run_worktree(ctx, run)
    if not e.keep_worktree and run["worktree"]:
        reaped = runner.remove_worktree(
            e.pol["path"], run["worktree"], run["branch"], runner.worktree_root(e.pol))
        runner.log_reaped_worktree_processes(ctx, run, reaped)


def _remove_verify_checkout(e):
    """Fallback verification's checkout holds no work, so it goes even when the
    run's own worktree is kept. The janitor sweeps one that can't be removed."""
    if not e.run["worktree"]:
        return
    try:
        reaped = runner.remove_verify_checkout(
            e.pol["path"], e.run["worktree"], runner.worktree_root(e.pol))
    except (runner.GitError, OSError) as err:
        e.ctx.say(f"{e.project}#{e.number}: verify checkout not removed — {err}")
        return
    runner.log_reaped_worktree_processes(e.ctx, e.run, reaped)


def _fenced_out(led, run, item):
    """True when another holder's epoch has superseded this run's epoch."""
    epoch = int(run["epoch"])
    cur = led.item(run["project"], run["number"])
    if cur is not None and int(cur["epoch"] or 0) > epoch:
        return True
    lease = led.lease(run["project"], run["number"])
    return lease is not None and lease["epoch"] != epoch


def _mark_stale(e):
    """Remember and report a superseded epoch once, even across slow I/O."""
    if not e.stale and _fenced_out(e.led, e.run, e.item):
        e.stale = True
        e.led.event("stale_transition_dropped", e.project, e.number, {
            "run": e.run["id"], "role": e.run["role"], "epoch": e.run["epoch"],
            "outcome": e.outcome,
            "preserved_state": e.led.item(e.project, e.number)["state"]})


def _ci_rerun_spent(raw):
    """True if a ci-rerun record is spent for BLOCKED CI-RETRY."""
    if not raw:
        return False
    try:
        record = json.loads(raw)
    except (ValueError, TypeError):
        return True
    if not isinstance(record, dict):
        return True
    if record.get("fix_run"):
        return True
    if not record.get("done"):
        return True
    if "runs" not in record:
        return True
    return False


def _ci_retry_check(e):
    """Return (prepared, None) or (None, guard) for a fix run's BLOCKED CI-RETRY."""
    if (e.run["role"] != "fix" or e.verb != "BLOCKED"
            or not e.rest.startswith("CI-RETRY ") or not e.rest[9:].strip()):
        return None, None
    if e.stale:
        return None, "stale"
    if e.reason:
        return None, "interrupted"
    led = e.led
    attribution = json.loads(led.get_kv(f"ci-fix:{e.run['id']}") or "{}")
    pr, sha = attribution.get("pr"), attribution.get("sha")
    if not pr or not sha or e.item["pr"] != pr or attribution.get("refunded"):
        return None, "attribution"
    latest = led.last_run(e.project, e.number, roles=("build", "fix"))
    cycle = attribution.get("cycle")
    counters = {"attempts", "esc_tier", "esc_fails"}
    if (cycle != f"red:{e.project}#{e.number}:{pr}:{sha}"
            or set(attribution.get("before", {})) != counters
            or set(attribution.get("after", {})) != counters):
        return None, "cycle_mismatch"
    key = f"ci-rerun:{e.project}#{e.number}:{pr}:{sha}"
    if (not latest or latest["id"] != e.run["id"]
            or _ci_rerun_spent(led.get_kv(key))
            or not led.get_kv(cycle) or not led.get_kv(f"{cycle}:charged")
            or any(e.item[k] != v for k, v in attribution["after"].items())):
        return None, _ci_retry_state_guard(e, latest, key, cycle, attribution)
    try:
        gh = e.ctx.gh(e.project)
        view = gh.pr_view(pr)
        if view.get("state") != "OPEN":
            return None, "pr_not_open"
        if view.get("headRefOid") != sha or runner.git(e.run["worktree"], "rev-parse", "HEAD") != sha:
            return None, "head_mismatch"
        if runner.git(e.run["worktree"], "status", "--porcelain", "--untracked-files=all"):
            return None, "dirty_worktree"
        base = view.get("baseRefName") or e.pol.get("base", "main")
        if hasattr(gh, "base_checks"):
            required = set(gh.required_status_checks(base) or ()) if hasattr(gh, "required_status_checks") else None
            rollup = gh.base_checks(base)
            reported = {value for check in rollup or ()
                        for value in (check.get("name"), check.get("context")) if value}
            # PR-only required checks may never report on the base (mahler#2252).
            base_required = required & reported if required else None
            if checks_state(rollup, required=base_required or None) in {"red", "pending"}:
                return None, "base_not_green"
        runs = gh.ci_retry_runs(sha, base, reported=True)
        if not runs:
            return None, "no_retry_runs"
        return (key, attribution, runs), None
    except (GHError, runner.GitError, ValueError):
        return None, "lookup_error"


def _ci_retry_state_guard(e, latest, key, cycle, attribution):
    led = e.led
    if not latest or latest["id"] != e.run["id"]:
        return "not_latest"
    if _ci_rerun_spent(led.get_kv(key)):
        return "spent"
    if not led.get_kv(cycle) or not led.get_kv(f"{cycle}:charged"):
        return "cycle_missing"
    return "counters_changed"


def _prepare_ci_retry(e):
    prepared, guard = _ci_retry_check(e)
    if prepared is None and guard:
        try:
            e.led.event("ci_retry_rejected", e.project, e.number,
                        {"run": e.run["id"], "guard": guard})
            e.ctx.say(f"{e.project}#{e.number}: CI-RETRY rejected ({guard})")
        except Exception:                      # noqa: BLE001 — diagnostics only
            pass
    return prepared


def _apply_ci_retry(e, prepared):
    key, attribution, runs = prepared
    led = e.led
    current = led.item(e.project, e.number)
    if (_ci_rerun_spent(led.get_kv(key))
            or any(current[k] != v for k, v in attribution["after"].items())):
        _retry(e)
        return
    led.set_kv(key, json.dumps({"runs": runs, "since": iso(led.now()), "fix_run": e.run["id"]}))
    attribution["refunded"] = True
    led.set_kv(f"ci-fix:{e.run['id']}", json.dumps(attribution))
    led.set_kv(attribution["cycle"], None)
    led.set_kv(attribution["cycle"] + ":charged", None)
    led.set_kv(f"ci:{e.project}#{e.number}:{attribution['pr']}",
               json.dumps({"sha": attribution["sha"], "since": iso(led.now())}))
    e.set_state("verifying", "confirmed CI-RETRY; conductor reruns failed jobs",
                branch=e.run["branch"], **attribution["before"])


def _record_lessons(ctx, run, log):
    """D44 usage evidence: reported lessons count only if they were in this
    run's launch inventory. Never raises; diagnostics carry no lesson text."""
    if ctx.dry_run:
        return
    try:
        names, bad = platforms.lessons_report(log["final"] or log["last_text"])
        done, unknown = ctx.led.record_lesson_citations(
            run["project"], config.account_of(ctx.cfg["platforms"][run["platform"]]),
            run["id"], names)
        if bad or unknown:
            ctx.say(f"{run['project']}#{run['number']}: ignored {bad + unknown} "
                    f"unusable lesson report entries")
    except Exception as e:                      # noqa: BLE001 — never fail finalization
        ctx.say(f"{run['project']}#{run['number']}: lesson usage not recorded: {type(e).__name__}")


def finalize(ctx, run):
    """A run that ended passes through here exactly once."""
    led = ctx.led
    project, n = run["project"], run["number"]
    recorded = led.run(run["id"])
    if recorded is not None and recorded["status"] == "ended":
        from . import workflow_requests
        workflow_record = json.loads(led.get_kv(workflow_requests.key(project, n)) or "{}")
        if workflow_record.get("run") == run["id"]:
            return
        if recorded["stop_reason"] == "resume_rejected":
            return
        no_work = json.loads(led.get_kv(f"no_work_done:{project}#{n}") or "{}")
        if run["id"] in no_work.get("runs", []):
            return
    pol = ctx.policy(project)
    item = led.item(project, n)
    pconf = ctx.cfg["platforms"].get(run["platform"]) or {}
    kind = pconf["kind"]
    run_dict = dict(run)
    model = run_dict.get("model") or pconf.get("sort_model" if run_dict.get("role") == "sort" else "build_model") or pconf.get("model")
    log = platforms.read_log(run["log_path"], kind, model=model)
    cline_model_billed = (cline_free.managed(pconf)
                          and (log.get("credit_exhausted")
                               or isinstance(log.get("cost_usd"), (int, float))
                               and not isinstance(log.get("cost_usd"), bool)
                               and log["cost_usd"] > 0))
    _record_run_usage(ctx, run, kind, log)
    if pconf.get("api_credits") and not ctx.dry_run:
        from . import api_credits
        api_credits.after_run(ctx, run, pconf, log)    # D41: exhausted / key rejected
        api_credits.revoke_run_token(pconf, run["id"], led=ctx.led)  # the gateway forgets this run's token
    session_id = log.get("session_id")
    if not ctx.dry_run and isinstance(session_id, str) and session_id.strip():
        led.update_run(run["id"], session_id=session_id)

    verb, rest = _log_status_line(log)
    _record_lessons(ctx, run, log)
    code = runner.exit_code(run)
    setup_failed = code == 97 and run["role"] == "build"   # setup died before the agent ran
    reason = run["stop_reason"] or ("auth_denied" if _auth_denied(log, code, verb) else None) or \
             ("no_credit" if cline_model_billed or log.get("credit_exhausted")
                                     or log.get("auth_failed") else
                                     "quota" if log["quota_hit"] else None) or \
             ("model_unavailable" if _model_unavailable_fast(run, log, code, verb) else None) or \
             ("setup-failed" if setup_failed else None) or \
             ("silent" if not verb and (not run["log_path"] or not run["status_path"]
                                         or (not run["pid"] and not run["worktree"])) else None) or \
             ("zero_turns" if not verb and log.get("num_turns") == 0 else None)
    outcome = ("setup failed" if setup_failed
               else verb or (f"exit {code}" if code else "no status line"))
    if verb in ("BLOCKED", "WAITING", "YIELDED") and rest and not setup_failed:
        outcome = f"{verb} {rest}"
    if cline_model_billed:
        if not ctx.dry_run:
            _model_billed(ctx, run)
    elif log.get("credit_exhausted"):
        _record_credit_failure(ctx, run, log)
    elif reason is None and (log.get("ok") is True or verb in {
            "DONE", "READY", "SPLIT", "REVIEW-PASS", "DESIGNED"}):
        _record_credit_recovery(ctx, run["platform"])
    ctx.say(f"{project}#{n}: run {run['id']} ({run['role']} on {run['platform']}) ended — "
            f"{outcome}{f' [{reason}]' if reason else ''}")
    if ctx.dry_run:
        return
    if reason == "silent":
        _hold_platform(ctx, run)
    elif reason == "model_unavailable":
        _hold_model_unavailable(ctx, run, log)
    elif reason == "auth_denied":
        _hold_auth_denied(ctx, run, log)
    ending = Ending(ctx, run, item, pol, log, kind, verb, rest, reason, outcome)
    _mark_stale(ending)
    resume = json.loads(led.get_kv(f"resume-run:{run['id']}") or "{}")
    if (run["role"] in ("build", "fix") and resume and not reason and not verb
            and code != 0 and log.get("ok") is not True
            and platforms.resume_rejected(log)):
        ending.reason = "resume_rejected"
        with led._tx():
            _mark_stale(ending)
            if not ending.stale:
                if run["role"] == "fix":
                    ending.set_state("verifying", "saved session unavailable — fresh fix next")
                else:
                    ending.set_state("ready", "saved session unavailable — fresh build next")
        _close_the_books(ending, code)
        return
    if setup_failed:
        if not ending.stale and _setup_failure(ending):
            return
        _save_work(ending)
        _close_the_books(ending, code)
        return

    prepared_ci_retry = _prepare_ci_retry(ending)

    # Snapshot pushes and handoff comments can take long enough for an
    # interactive claim to replace us. Do them before taking the write lock.
    # A fallback verification re-entry already saved this work before the
    # verifier started. Keep that snapshot and handoff idempotent across ticks.
    fallback_record = json.loads(led.get_kv(f"fallback_verify:{run['id']}") or "null")
    fallback_started = fallback_record is not None
    if fallback_started:
        ending.saved = fallback_record.get("saved")
        # The verifier starts only when there are commits, so no snapshot means it failed.
        ending.keep_worktree = not ending.saved or bool(ending.saved.get("index_failed"))
    if run["role"] not in ("sort", "review", "design", "plan-check") and not fallback_started:
        _save_work(ending)

    # Prepare slow work without holding SQLite's single writer lock. The
    # transaction below must recheck the epoch after these calls return.
    _mark_stale(ending)
    if not ending.stale and not ending.closed:
        if _wrong_status(ending) and _shippable(ending.saved):
            ending.wrong_status_work = _saved_work_ahead(run, pol, ending.saved) > 0
        if run["role"] == "sort" and verb == "READY":
            from . import sync
            try:
                body = ctx.gh(project).issue_body(n)
                ending.plan_check = sync.prepare_plan(ctx, project, n, body)
                get_labels = getattr(ctx.gh(project), "issue_labels", None)
                if get_labels:
                    labels = get_labels(n)
                    if isinstance(labels, list) and all(isinstance(label, str) for label in labels):
                        ending.sorted_labels = labels
            except GHError as exc:
                ctx.say(f"{project}#{n}: plan admission failed — {exc}")
                ending.plan_check = (None, [], "Plan admission failed; retry sorting after GitHub access recovers.")
        elif run["role"] == "design" and verb == "DESIGNED":
            prepared_design = _prepare_design(ending)
        elif (run["role"] == "review" and verb in ("REVIEW-PASS", "REVIEW-FAIL")
                and (item["pr"] or not no_change.read(led, project, n))):
            prepared_review = _prepare_review(ending, "pass" if verb == "REVIEW-PASS" else "fail")
        elif run["role"] not in ("sort", "review", "design", "plan-check"):
            if (verb == "BLOCKED" and run["role"] in ("build", "fix") and rest
                    and not _blocked_on_unfiled_issues(ending)
                    and not _is_automation_blocked(ending)
                    and not _ACCESS_BLOCKER.search(rest) and not _GUI_DEFERRED.search(rest)):
                ending.blocked_external = (not _is_external_service_outage(ending)
                                           and _blocked_is_external(ending))
                if ending.blocked_external and not _blocked_dependencies(ending):
                    ending.blocked_check = _check_blocked_condition(ctx, project, n, rest)
            handler = next((handle for matches, handle in ENDINGS if matches(ending)), _retry)
            if handler is _ended_unconfirmed and not log.get("gateway_failed"):
                ending.verify_wait = (verb is None and _verification_in_progress(log, code, ending.reason)
                                      and _saved_work_ahead(run, pol, ending.saved) > 0)
                ending.verify_green = _try_verify_fallback(ctx, run, pol, ending.saved, item, log, code,
                                                           ending.reason)
                if ending.verify_green is None:
                    _mark_stale(ending)
                    if not ending.stale:
                        return              # watchdog polls on the next tick
                    cancel_fallback_verify(ctx, run)

    drafts = issue_drafts.read(ctx, run) if _hands_over_drafts(ending) else None
    from . import workflow_requests
    workflow_request = (workflow_requests.read(ctx, run)
                        if reason is None and not ending.closed
                        and ((run["role"] == "sort" and verb == "READY")
                             or (run["role"] in ("build", "fix")
                                 and verb in ("DONE", "BLOCKED", "YIELDED", "WAITING")))
                        else None)

    # Claim uses BEGIN IMMEDIATE too: checking the epoch and applying the
    # outcome in one transaction prevents a claim between the check and any
    # of the handler's item writes (including retry counters and branches).
    with led._tx():
        _mark_stale(ending)
        if not ending.stale:
            led.reset_setup_fails(project, n)
            if (run["role"] in ("build", "fix")
                    and ((verb in BUILD_STATUSES and reason is None)
                         or (_wrong_status(ending)
                             and (ending.verify_green or _wrong_status_evidence(ending))))):
                led.set_kv(_wrong_status_key(project, n), None)
            if ending.pr_body:
                led.set_kv(f"pr-body:{project}#{n}", ending.pr_body)
            issue_drafts.record(ctx, run, item, drafts)
            if ending.saved:
                _record_handoff_index(led, project, n, ending.saved)
            if _shippable(ending.saved):
                led.set_kv(_no_work_key(ending), None)
                led.set_kv(no_change.key(project, n), None)
                led.upsert_item(project, n, branch=ending.saved["ref"])
                if (ending.reason == "quota" and run["role"] in ("build", "fix")
                        and ending.saved.get("head_sha")):
                    # tick.quota_resume_source resumes only while the branch is still this head.
                    led.set_kv(f"quota-head:{run['id']}", ending.saved["head_sha"])
            if workflow_request:
                previous = json.loads(led.get_kv(workflow_requests.key(project, n)) or "{}")
                if previous.get("run") != run["id"]:
                    workflow_requests.save(led, project, n, run["id"], workflow_request)
                resume = ("inbox" if run["role"] == "sort" else
                          "verifying" if run["role"] == "fix" and item["pr"] else "ready")
                waits.hold(led, project, n, "workflow_request",
                           "conductor processing workflow requests", resume=resume)
            elif ending.closed:
                if run["role"] in ("build", "fix"):
                    led.set_kv(_outage_key(project, n), None)
                from . import sync
                unbuilt = ending.close[0]
                left_open = sync.record_close(led, project, n, ending.close)
                ending.set_state("done", outcome + (
                    f"; closed on GitHub as {close_words(unbuilt)}" if unbuilt else ""))
                if left_open:
                    ending.ping(*left_open, tags="warning")
                if verb == "MERGED" and not unbuilt:
                    ending.ping(f"Shipped — {project} #{n}", item["title"], tags="rocket", card=True)
            elif run["role"] == "sort":
                if _run_gh_auth_failure(ending):
                    _ended_run_gh_auth(ending)
                else:
                    if hasattr(ending, "sorted_labels"):
                        led.upsert_item(project, n, labels=json.dumps(ending.sorted_labels))
                    SORT_OUTCOMES.get(verb, _retry)(ending)
            elif run["role"] == "plan-check":
                plan_check.finish(ending)
            elif run["role"] == "review":
                if not item["pr"] and no_change.read(led, project, n):
                    no_change.finish(ending)
                elif verb in ("REVIEW-PASS", "REVIEW-FAIL"):
                    REVIEW_OUTCOMES[verb](ending, prepared_review, ending.defer)
                else:
                    REVIEW_OUTCOMES.get(verb, _review_inconclusive)(ending)
            elif run["role"] == "design":
                _design_result(ending, prepared_design if verb == "DESIGNED" else None)
            elif prepared_ci_retry:
                if run["role"] in ("build", "fix"):
                    led.set_kv(_outage_key(project, n), None)
                _apply_ci_retry(ending, prepared_ci_retry)
            elif not _dispatch(ending):
                return              # resumed; finalizes again when it ends
    ending.notify()
    _close_the_books(ending, code)
    if workflow_request and not ending.stale:
        workflow_requests.process(ctx, project, n)


def _check_estimate_calibration(ctx):
    """Periodically compare predicted vs actual durations and refine estimates (mahler#59)."""
    est_cfg = ctx.cfg.get("estimates", {})
    interval = est_cfg.get("calibration_interval", 10)
    window = est_cfg.get("calibration_window", 20)

    cur = int(ctx.led.get_kv("runs_since_calibration") or "0") + 1
    if cur >= interval:
        stats = ctx.led.calibrate_estimates(window=window)
        ctx.led.set_kv("runs_since_calibration", "0")
        if stats:
            ctx.say(f"Calibrated time estimates over {stats['samples']} runs: "
                    f"factor={stats['factor']:.2f}, MAE={stats['mae']}m")
    else:
        ctx.led.set_kv("runs_since_calibration", str(cur))


MODEL_UNAVAILABLE_GRACE_SECONDS = 120


def _model_unavailable_fast(run, log, code, verb):
    """A model-rejection error (issue #420) counts only when the run failed
    fast — within MODEL_UNAVAILABLE_GRACE_SECONDS of starting. A model that
    was accepted and later hit trouble mid-run is a different problem, and
    must not block the variant on a coincidental late error."""
    if (not log.get("model_unavailable") or code == 0
            or log.get("ok") is True or verb == "DONE"):
        return False
    started_at = row_get(run, "started_at")
    if not started_at:
        return False
    try:
        # The wrapper writes this file when the process exits. Watchdog
        # polling and finalization may happen much later.
        exited_at = os.stat(run["status_path"]).st_mtime
        elapsed = exited_at - parse(started_at).timestamp()
    except (OSError, KeyError, TypeError, ValueError):
        return False
    return 0 <= elapsed < MODEL_UNAVAILABLE_GRACE_SECONDS


def _hold_platform(ctx, run):
    """A run that never printed anything says more about the machine than the
    task: the next run on that platform would most likely block the same way.
    Stop starting runs there for a while and tell the owner what to look for."""
    pconf = ctx.cfg["platforms"][run["platform"]]
    until = ctx.led.now() + timedelta(minutes=pconf.get("backoff_minutes", 60))
    ctx.led.record_usage(run["platform"], router.HOLD, 100.0, iso(until))
    ctx.led.set_kv(f"hold_reason:{run['platform']}", "silent")
    ctx.ping(f"Mahler: {run['platform']} runs are stuck at startup",
             f"Run {run['id']} printed nothing for {ctx.policy(run['project'])['startup_timeout_minutes']} "
             "min. Usually a macOS permission dialog is waiting on the Mac mini (e.g. Documents "
             "access for python3 after a Homebrew upgrade): click Allow. "
             f"{run['platform']} is on hold until {until.astimezone():%H:%M}.",
             run["project"], run["number"], tags="warning")


def _auth_denied(log, code, verb):
    """The CLI's login was refused (mahler#1211) and the run produced nothing:
    a failed exit with no STATUS line. A run that got going and reported is
    judged on its report instead."""
    return bool(log.get("auth_denied") and code != 0
                and log.get("ok") is not True and not verb)


AUTH_HOLD_DAYS = 365   # "lasting": lifted by a working probe or `mahler unhold`


def _hold_auth_platform(ctx, run, log):
    """A machine-wide CLI login has expired (Cline, mahler#1485): hold the
    platform for every project until a probe shows it works again or the owner
    runs `mahler unhold`. One ping, only when the hold is new."""
    led, platform = ctx.led, run["platform"]
    fresh = led.get_kv(f"hold_reason:{platform}") != "auth"
    command = {"copilot": "copilot login", "kilo": "kilo auth login"}.get(log.get("kind"), "cline auth")
    until = led.now() + timedelta(days=AUTH_HOLD_DAYS)
    led.record_usage(platform, router.HOLD, 100.0, resets_at=iso(until))
    led.set_kv(f"hold_reason:{platform}", "auth")
    led.event("auth_denied", run["project"], run["number"],
              {"platform": platform, "run": run["id"], "scope": "platform"})
    if fresh:
        ctx.ping(f"Mahler: {platform} login expired",
                 f"Run {run['id']} ended with the CLI's login expired. Run `{command}` "
                 f"on the Mac mini; {platform} is blocked for every project until a "
                 "probe shows the login works (`mahler usage --probe`) or `mahler unhold "
                 f"{platform}`.",
                 run["project"], run["number"], priority="high", tags="warning")


def _hold_auth_denied(ctx, run, log):
    """Hold the platform for this project only: its login works elsewhere
    (work-copilot on work projects), so a global hold would idle it there."""
    kind = ctx.cfg["platforms"].get(run["platform"], {}).get("kind")
    log = dict(log, kind=kind)
    policy_denial = "policy settings" in (log.get("last_error") or "").lower()
    if kind in ("cline", "kilo") or (kind == "copilot" and not policy_denial):
        return _hold_auth_platform(ctx, run, log)
    led, platform, project = ctx.led, run["platform"], run["project"]
    fresh = router.project_hold(led, project, platform) is None
    until = led.now() + timedelta(minutes=AUTH_DENIED_HOLD_MINUTES)
    led.set_kv(router.project_hold_key(project, platform), iso(until))
    led.event("auth_denied", project, run["number"],
              {"platform": platform, "run": run["id"], "until": iso(until)})
    if fresh:
        detail = (log.get("last_error") or "access denied").strip()[-240:]
        ctx.ping(f"Mahler: {platform} is refused on {project}",
                 f"Run {run['id']} failed at startup: the CLI's login was refused "
                 f"({detail}). {platform} is off {project} until "
                 f"{until.astimezone():%H:%M}; other projects keep using it.",
                 project, run["number"], tags="warning")


def _model_billed(ctx, run):
    """A model on a free platform started billing: reject it and move on to
    another free model, or hold the platform if none is left (mahler#1507)."""
    led, platform = ctx.led, run["platform"]
    model = run["model"] or ctx.cfg["platforms"][platform].get("model")
    if model:
        cline_free.reject(led, model)
        led.event("free_model_billed", run["project"], run["number"],
                  {"platform": platform, "model": model, "run": run["id"]})
    if cline_free.candidates(led, ctx.cfg["platforms"][platform]):
        return
    until = led.now() + timedelta(minutes=ctx.cfg["platforms"][platform].get("backoff_minutes", 60))
    led.record_usage(platform, router.HOLD, 100.0, until)
    led.set_kv(f"hold_reason:{platform}", "no_free_models")
    ctx.ping(f"Mahler: {platform} has no free model left",
             f"{model or 'Its model'} billed Cline credits and Cline's free list offers no other "
             f"usable model, so {platform} is held to avoid spending credits.",
             run["project"], run["number"], tags="warning")


def _hold_model_unavailable(ctx, run, log=None):
    """Reject this launch selection until its model configuration changes."""
    from . import model_availability
    record, fresh = model_availability.reject(
        ctx.led, run["platform"], ctx.cfg["platforms"][run["platform"]], run, log or {})
    if fresh:
        from . import router
        from .config import account_of
        name = run["platform"]
        pc = ctx.cfg["platforms"][name]
        chosen, reasons = router.pick(ctx.cfg, ctx.led, run.get("role") or "build",
                                pin=name, account=account_of(pc), project=run["project"])
        fallback = (f"Fallback: {ctx.cfg['platforms'][chosen].get('model')} "
                    "on the next eligible attempt." if chosen else
                    "No advertised configured fallback currently qualifies; selection remains blocked. "
                    + "; ".join(reasons))
        ctx.led.event("model_rejected", run["project"], run["number"],
                      {"platform": name, "run": run["id"], "rejected_model": record["model"],
                       "effort": record["effort"], "fallback": chosen,
                       "config_key": f"platforms.{name}.model",
                       "available_models": record["available_models"]})
        ctx.ping(f"Mahler: {run['platform']}'s model is unavailable",
                 f"Run {run['id']} failed fast — the CLI rejected its configured model. "
                 f"Repair platforms.{name}.model (rejected pin {record['model']}) or effort. {fallback}\n"
                 f"{record['diagnostic']}\nAvailable models: {record['available_models']}",
                 run["project"], run["number"], tags="warning")


def _verification_in_progress(log, code=0, reason=None):
    """Use final prose or structured trailing tool activity, not earlier tool output."""
    log = log or {}
    if (log.get("tool_wait_pending") or log.get("tool_wait_killed")
            or log.get("tool_wait_active") and (code == 137 or reason == "hung")):
        return True
    text = ((log or {}).get("final") or (log or {}).get("last_text") or "")[-2000:]
    clause = r"(?:[^.!?\n]|\.(?=\S))"  # dots inside names like mahler.repo_guard don't end it
    return bool(re.search(
        r"(?:wait(?:ing)?|\brun\b|re-?runn?(?:ing)?|running|executing)" + clause + r"{0,180}"
        r"(?:verif\w*|tests?|unittest|runners?|background tasks?|full[- ]suite)"
        r"|(?:tests?|verif\w*|runners?|full[- ]suite(?: run)?)" + clause + r"{0,100}"
        r"(?:still (?:running|active)|in the background|(?:are|is) (?:still )?(?:running|executing|active))"
        r"|(?:remaining|rest of the) work is" + clause + r"{0,40}verif\w*"
        r"|inspect(?:ing)? the (?:test |verif\w+ )?failures?"
        r"|re-?runn?(?:ing)?" + clause + r"{0,80}failures?",
        text, re.IGNORECASE))


def _saved_work_ahead(run, pol, saved):
    return max(runner.commits_ahead(run["worktree"], pol.get("base", "main")),
               (saved or {}).get("ahead", 0))


def _did_no_work(ctx, run, log, code, *, verifying_saved_work=False, saved=None):
    """An errored run whose worktree HEAD never moved from launch and holds no
    uncommitted changes did no work (mahler#1485): old green commits on the
    branch must not count as this run's build. Staged changes that were already in
    the index at launch are an earlier run's work, not this one's (mahler#2361)."""
    if verifying_saved_work or (code == 0 and (log or {}).get("ok", True)):
        return False
    head = ctx.led.get_kv(f"launch_head:{run['id']}")
    if not isinstance(head, str) or not head:
        return False
    if runner.head_sha(run["worktree"]) != head:
        return False
    if not runner.worktree_dirty(run["worktree"]):
        return True
    launch_index = ctx.led.get_kv(f"launch_index:{run['id']}")
    return bool(launch_index and (saved or {}).get("head_sha") == head
                and runner.index_tree(run["worktree"]) == launch_index)


def _saved_commit(saved):
    """(ref, full SHA) of a pushed snapshot, or None when either is missing."""
    saved = saved or {}
    if not saved.get("ref") or not saved.get("head_sha"):
        return None
    return saved["ref"], saved["head_sha"]


def _try_verify_fallback(ctx, run, pol, saved, item, log=None, code=0, reason=None):
    """D18 verify-green fallback: no STATUS line, but if the branch has commits
    ahead of base (or uncommitted changes in saved snapshot) *and* the project's
    verify command passes on a clean checkout of the saved commit, treat as DONE.
    Only that commit can ship, so without one there is nothing to verify
    (mahler#2362). Returns True if the fallback can be applied after rechecking
    the epoch; None while pending."""
    led = ctx.led
    project, n = run["project"], run["number"]
    key = f"fallback_verify:{run['id']}"
    if led.get_kv(f"verify_failed:{run['id']}"):
        return False
    record = json.loads(led.get_kv(key) or "null")
    if record is not None:
        ok = runner.poll_verify_in_worktree(record)
        if ok is None and led.now().timestamp() < record["deadline"]:
            return None
        verified = _saved_commit(record.get("saved"))
        if ok is not True or not verified or _saved_commit(saved) != verified:
            cancel_fallback_verify(ctx, run)
            return False
        record["ok"] = True
        led.set_kv(key, json.dumps(record))
        return bool(_shippable(saved) or item["branch"])
    base = pol.get("base", "main")
    verify_cmd = pol.get("verify")
    if not verify_cmd:
        return False
    ahead = _saved_work_ahead(run, pol, saved)
    if _did_no_work(ctx, run, log, code, saved=saved,
                    verifying_saved_work=ahead > 0 and _verification_in_progress(log, code, reason)):
        ctx.say(f"{project}#{n}: run errored and made no new work — no verify-green fallback")
        return False
    if ahead == 0:
        ctx.say(f"{project}#{n}: no STATUS line, no commits ahead of {base} — failed attempt")
        return False
    if not _saved_commit(saved):
        ctx.say(f"{project}#{n}: no STATUS line and the work isn't saved to a ref — "
                f"no verify-green fallback")
        return False
    ctx.say(f"{project}#{n}: no STATUS line but {ahead} commit(s) ahead — starting verify")
    timeout = _fallback_verify_timeout(ctx, run, pol)
    setup = pol.get("setup")
    allowed = timeout * (2 if setup else 1)     # each command gets the full timeout
    record = {"deadline": led.now().timestamp() + allowed,
              "status": dict(run).get("status"),
              "yield_at": dict(run).get("yield_at"),
              "stop_reason": run["stop_reason"],
              "saved": saved}
    # Reserve before launching. An interrupted launch is failed, never retried.
    led.set_kv(key, json.dumps(record))
    try:
        record.update(runner.start_verify_in_worktree(
            pol["path"], run["worktree"], saved["head_sha"], verify_cmd, timeout=timeout,
            output_path=os.path.join(os.path.dirname(run["log_path"]), "verify.log"),
            root=runner.worktree_root(pol), setup=setup, link=pol.get("link")))
        # Making the checkout must not eat into the verifier's own time.
        record["deadline"] = led.now().timestamp() + allowed
        led.set_kv(key, json.dumps(record))
    except BaseException as exc:
        cancel_fallback_verify(ctx, run, record)
        if not isinstance(exc, Exception):
            raise
        ctx.say(f"{project}#{n}: fallback verify did not start — {exc}")
        return False
    return None


def cancel_fallback_verify(ctx, run, record=None):
    """Stop verification before closing, cancelling or losing ownership of a run.
    Its checkout is deleted by _close_the_books, where every ending arrives."""
    key = f"fallback_verify:{run['id']}"
    record = record or json.loads(ctx.led.get_kv(key) or "null")
    if record is not None:
        if not record.get("ok"):
            ctx.led.set_kv(f"verify_failed:{run['id']}", "1")
        runner.stop_verify_in_worktree(record)
        ctx.led.set_kv(key, None)


def _apply_verify_fallback(e):
    """Apply prepared verification only after the final atomic epoch check."""
    e.ctx.say(f"{e.project}#{e.number}: verify green — treating as DONE (agent didn't confirm)")
    e.set_state("verifying", "verify-green fallback — agent didn't confirm",
                summary=e.item["title"])
    e.led.set_kv(f"unconfirmed:{e.project}#{e.number}", "1")
    e.led.set_kv(_verify_wait_key(e.project, e.number), None)
    e.ping(f"Build finished (fallback) — {e.project} #{e.number}",
           f"{e.run['platform']} didn't end with STATUS: DONE, but "
           "verify passes; the conductor opens the PR next", priority="low", card=True)


RESUME_CAP = 2


def _try_cline_nudge(ctx, run, kind, log, pol):
    """Resume a free builder (Cline or Kilo) when it stopped prematurely or hit
    a transient network drop (mahler#17, mahler#426).

    Verified resume commands (mahler#426):
    - Cline 3.0.64:
      Exact commands tested:
        1. `cline --id <sid> --cwd <wt> --json --auto-approve true -t <secs> < <resume_file>`
        2. `cline --id <sid> --json "prompt"`
      Both exit 1 immediately with:
        {"type":"error","message":"JSON output mode requires a prompt argument or piped stdin (interactive mode is unsupported)"}
      because `--id` sets `interactive = true` in the CLI parser before stdin is checked.
      Stdin redirection does not bypass this check because `r.interactive` is checked
      before stdin is read.
      Therefore, Cline resume falls back to a fresh `cline` run in the same worktree with
      the resume prompt as positional argument and stdin redirection:
        `cline --cwd <wt> --json --auto-approve true -t <secs> [-m <model>] <prompt> < <resume_file>`
      The worktree preserves all accumulated work across resumes.
    - Kilo 7.6.2:
      Exact command tested:
        `kilo run <prompt> --session <id> --dir <wt> --auto --format json [-m <model>] < <resume_file>`
      Resumes the session with the same model and directory. When the error is
      "session not found" (or no sessionID was recorded in the log), it falls back to:
        `kilo run <prompt> --dir <wt> --auto --format json [-m <model>] < <resume_file>`

    Resumes under two conditions:
    1. Clean exit (exit 0) with no STATUS line (e.g. premature stop before commit/push).
       For Cline: finishReason == 'completed' (log["ok"] is True).
       For Kilo: exit code 0.
    2. Transient network error: the log's last error matches known drop patterns
       ("Network connection lost", "The socket connection was closed unexpectedly",
       "The operation timed out", "session not found").

    Quota hits and daily-cap errors never resume (they go to quota hold).
    Resumes are capped at RESUME_CAP (2) per run.

    Returns True if a resume was started (the run stays alive).
    """
    if kind not in ("cline", "kilo"):
        return False
    if log.get("quota_hit") or log.get("auth_failed"):
        return False
    pconf = ctx.cfg["platforms"].get(run["platform"]) or {}
    if pconf.get("api_credits") and router.usage_state(ctx.led, run["platform"], pconf)[0] != "ok":
        return False            # D41: a nudge spends credits too; only within the line
    nudged = int(dict(run).get("nudged") or 0)
    if nudged >= RESUME_CAP:
        return False

    code = runner.exit_code(run)
    last_err = (log.get("last_error") or "") + " " + (log.get("last_text") or "")
    net_err = platforms.is_network_error(log.get("last_error")) or platforms.is_network_error(log.get("last_text"))

    if net_err:
        pass
    elif code == 0:
        if kind == "cline" and not log.get("ok"):
            return False
    else:
        return False

    ctx.say(f"{run['project']}#{run['number']}: {kind} ended without STATUS "
            f"({'network error' if net_err else 'clean exit'}) — resuming ({nudged + 1}/{RESUME_CAP})")
    if ctx.dry_run:
        return True

    led = ctx.led
    next_nudged = nudged + 1
    run_dir = os.path.join(config.RUNS_DIR, str(run["id"]))
    config.ensure_private_dir(run_dir)
    resume_file = os.path.join(run_dir, f"resume-{next_nudged}.md")
    nudge_prompt = ("You stopped before finishing. Carry on with the next step of "
                    "your instructions, and end with the STATUS line. "
                    "If your work is done, commit it locally first; the conductor snapshots "
                    "and pushes the branch.")
    with open(resume_file, "w") as fh:
        fh.write(nudge_prompt)

    wt = run["worktree"]
    pconf = ctx.cfg["platforms"][run["platform"]]
    timeout_mins = pol.get("run_timeout_minutes", 60)

    session_id = None
    if kind == "kilo":
        if "session not found" not in last_err.lower():
            session_id = log.get("session_id")
    # For cline, session_id stays None (verified that --id rejects --json mode in 3.0.64)

    argv = platforms.resume_argv_for(pconf, nudge_prompt, wt, run["role"], timeout_mins, session_id=session_id)
    env = runner.run_env(ctx, run["project"], run["number"], run["platform"], run["id"], run["epoch"],
                         role=run["role"],
                         **({"reuse_cli_state": True} if kind == "kilo" else {}))

    pid = runner.spawn(argv, wt, run["log_path"], run["status_path"], env=env,
                       append=True, stdin_path=resume_file)
    led.update_run(run["id"], nudged=next_nudged, status="running", pid=pid)
    led.resume_lease(run["project"], run["number"], f"run:{run['id']}", run["epoch"],
                     pol["auto_lease_minutes"], max_parallel=pol.get("max_parallel"))
    return True


SETUP_FAIL_CAP = 2                                   # consecutive setup failures before needs_you


def _setup_failure(e):
    """Record a setup failure atomically, then report and clean up unlocked."""
    ctx, led, run, item = e.ctx, e.led, e.run, e.item
    project, n = e.project, e.number
    tail = runner.setup_tail(run, lines=30)
    with led._tx():
        _mark_stale(e)
        if e.stale:
            return False
        fails = led.bump_setup_fails(project, n)
        stuck = fails >= SETUP_FAIL_CAP
        if stuck:
            reason = f"setup failed {fails} times in a row — the environment, not the task"
            waits.hold(led, project, n, "setup", reason,
                       resume="ready" if item["sorted_at"] else "inbox")
        else:
            e.set_state("ready" if item["sorted_at"] else "inbox",
                        f"setup failed (failure {fails} of {SETUP_FAIL_CAP}) — retrying")
        led.release(project, n, holder=f"run:{run['id']}", epoch=run["epoch"])
        led.update_run(run["id"], status="ended", outcome="setup failed", exit_code=97,
                       ended_at=iso(getattr(e, "ended_at", None) or _resolve_ended_at(led, run)))
    _setup_failed_comment(ctx, run, fails, tail, stuck)
    if stuck:
        failures.report(ctx, project, n, "setup_failed", run=run, output=tail)
    else:
        ctx.ping(f"Setup failed — {project} #{n}",
                 f"run {run['id']}: setup failed ({fails}/{SETUP_FAIL_CAP}); retrying.",
                 project, n, priority="low", card=True)
    runner.reap_run_worktree(ctx, run)
    reaped = runner.remove_worktree(
        e.pol["path"], run["worktree"], run["branch"], runner.worktree_root(e.pol))
    runner.log_reaped_worktree_processes(ctx, run, reaped)
    return True


def _setup_failed_comment(ctx, run, fails, tail, stuck):
    why = ("this looks like a broken environment, not the task — Mahler waits and "
           "retries on its own with backoff; comment `/mahler go` to retry now" if stuck
           else f"retrying (consecutive setup failures capped at {SETUP_FAIL_CAP})")
    lines = [f"<!-- mahler:handoff run={run['id']} epoch={run['epoch']} "
             f"from={run['platform']} reason=setup-failed -->",
             f"**Setup failed** — run {run['id']} stopped during the project's setup step, "
             f"before the agent started (exit 97). {fails} in a row: {why}", ""]
    if tail:
        lines += ["Last 30 lines of setup.log:", "", "```", tail, "```"]
    else:
        lines.append("(setup.log was empty or missing)")
    try:
        ctx.gh(run["project"]).comment(run["number"], "\n".join(lines))
    except GHError as e:
        ctx.say(f"#{run['number']}: couldn't post setup-failure comment — {e}")


def retry_or_fail(ctx, project, n, item, reason, outcome, platform=None, duration_mins=None, explore=False, run=None, defer=None):
    led = ctx.led
    if explore:
        led.set_state(project, n, "ready" if item["sorted_at"] else "inbox",
                      "exploration failed — retry on the normal route")
        return
    if reason in NO_ATTEMPT:
        led.set_state(project, n, "ready" if item["sorted_at"] else "inbox", f"retry ({reason})")
        return
    attempts = item["attempts"] + 1

    cur_tier = row_get(item, "esc_tier", 0)
    cur_fails = row_get(item, "esc_fails", 0)
    new_tier = cur_tier
    new_fails = cur_fails + 1

    pconf = ctx.cfg.get("platforms", {}).get(platform, {}) if platform else {}
    run_tier = router.tier_of(pconf) if platform else 1

    # Overrun heuristic: size:s run took >= 10m on tier 1 and failed
    labels = json.loads(row_get(item, "labels", "[]"))
    size = next((l.split(":", 1)[1] for l in labels if l.startswith("size:")), None)
    overrun = (run_tier == 1 and size == "s" and duration_mins is not None and duration_mins >= 10.0)

    if overrun:
        new_tier = router.cap_escalation(ctx.cfg, ctx.policy(project),
                                          max(cur_tier, run_tier) + 1, size,
                                          role="build", pin=row_get(item, "pin"))
        new_fails = 0
        ctx.say(f"{project}#{n}: escalated to tier {new_tier} — size:s overrun on tier {run_tier} ({int(duration_mins)}m >= 10m)")
        led.event("escalated", project, n, {"tier_from": cur_tier, "tier_to": new_tier,
                  "platform": platform, "reason": f"duration overrun {int(duration_mins)}m"})
    elif new_fails >= 2:
        new_tier = router.cap_escalation(ctx.cfg, ctx.policy(project),
                                          max(cur_tier, run_tier) + 1, size,
                                          role="build", pin=row_get(item, "pin"))
        new_fails = 0
        ctx.say(f"{project}#{n}: escalated to tier {new_tier} after 2 failures on tier <= {max(cur_tier, run_tier)}")
        led.event("escalated", project, n, {"tier_from": cur_tier, "tier_to": new_tier,
                  "platform": platform, "reason": "2 failures"})

    if attempts >= ctx.policy(project)["max_attempts"]:
        led.set_state(project, n, "failed", f"{attempts} failed attempts — last: {outcome}",
                      attempts=attempts, esc_tier=new_tier, esc_fails=new_fails)
        send = defer or (lambda call, *args, **kwargs: call(*args, **kwargs))
        send(failures.report, ctx, project, n, reason or outcome, run=run)
        send(ctx.ping, f"Stuck — {project} #{n}",
                 f"{attempts} attempts failed ({outcome}). Comment `/mahler go` to retry.",
                 project, n, tags="warning")
    else:
        back = ("verifying" if row_get(item, "pr") else
                "ready" if item["sorted_at"] else "inbox")
        led.set_state(project, n, back, f"attempt {attempts} failed: {outcome}",
                      attempts=attempts, esc_tier=new_tier, esc_fails=new_fails)


REASON_TEXT = {
    "quota": "quota line reached", "preempted": "you took over in a session",
    "hung": "no progress for too long", "timeout": "hit the time limit",
    "silent": "never started — printed nothing",
    "zero_turns": "never started — completed zero turns",
    "closed": "the issue was closed", "parked": "parked", "lost-lease": "lost its lease",
    "setup-failed": "the project's setup step failed (exit 97)",
    "model_unavailable": "the CLI rejected its model",
    "no_credit": "the platform is out of credits",
    "auth_denied": "the platform's login was refused for this project",
}


def _handoff_comment(ctx, run, item, reason, outcome, saved, log, kept):
    mins = int((ctx.led.now() - parse(run["started_at"])).total_seconds() // 60)
    why = REASON_TEXT.get(reason, f"ended: {outcome}")
    lines = [f"<!-- mahler:agent handoff run={run['id']} epoch={run['epoch']} "
             f"from={run['platform']} reason={reason or 'ended'} -->",
             f"**Handoff** — {run['platform']} stopped after {mins} min ({why}).", ""]
    if saved:
        if _shippable(saved):
            lines.append(f"Work saved: `{saved['ref']}` @ {saved['sha']} — {saved['ahead']} commit(s) "
                         f"ahead of base{'; ' + saved['stat'] if saved['stat'] else ''}. "
                         "The next run starts from there.")
        if saved.get("index_ref"):
            lines.append(f"Staged changes saved: `{saved['index_ref']}` @ {saved['index_sha'][:9]} — "
                         "they differ from the working files. A build or fix run that carries "
                         "this work on finds them in its index.")
        if saved.get("index_failed"):
            lines.append("Couldn't save the staged changes (an unresolved merge, for example); "
                         f"the worktree was kept at `{run['worktree']}`.")
    elif kept:
        lines.append(f"Couldn't push a snapshot; the worktree was kept at `{run['worktree']}`.")
    else:
        lines.append("Nothing new to save.")
    tail = (log["last_text"] or "").strip()
    if tail:
        quoted = "\n".join("> " + l for l in tail[-700:].splitlines()[-12:])
        lines += ["", "Agent's last words:", quoted]
    try:
        ctx.gh(run["project"]).comment(run["number"], "\n".join(lines))
    except GHError as e:
        ctx.say(f"#{run['number']}: couldn't post handoff comment — {e}")
