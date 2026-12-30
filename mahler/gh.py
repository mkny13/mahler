"""Thin wrapper over the `gh` CLI — GitHub is the item store (DESIGN D4).

Mahler clients optionally resolve GitHub App tokens for every command;
other clients preserve their configured `gh auth` identity.
"""

import json
import hashlib
import time
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from urllib.parse import quote

from . import config, redact

STATE_LABELS = {
    "inbox": "mahler:inbox", "ready": "mahler:ready", "plan-check": "mahler:plan-check", "working": "mahler:working",
    "shipped": "mahler:shipped", "verifying": "mahler:verifying", "needs_you": "mahler:needs-you",
    "waiting": "mahler:waiting",
    "parked": "mahler:parked", "failed": "mahler:failed", "parent": "mahler:parent",
}
LABEL_STATES = {v: k for k, v in STATE_LABELS.items()}
LABEL_STATES["mahler:tracking"] = "parent"  # backward compatibility
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
CLOSE_REASONS = ("completed", "not_planned", "duplicate")
LABEL_COLORS = {
    "mahler:inbox": "ededed", "mahler:ready": "0e8a16", "mahler:plan-check": "fbca04", "mahler:working": "1d76db",
    "mahler:verifying": "00b8d9", "mahler:needs-you": "d93f0b", "mahler:waiting": "fbca04", "mahler:parked": "c5def5",
    "mahler:shipped": "0e8a16", "mahler:failed": "b60205", "mahler:parent": "5319e7",
    "mahler:ship": "1d76db",
    "type:bug": "d73a4a", "type:feature": "a2eeef", "type:chore": "fef2c0",
    "type:goal": "7057ff", "type:uat": "fbca04", "type:anomaly": "e99695",
    "size:s": "c2e0c6", "size:m": "bfd4f2", "size:l": "f9d0c4",
    "p1": "b60205", "p2": "fbca04", "p3": "c5def5",
    "needs:gh-read": "1f6feb",
}
PIN_COLOR = "d4c5f9"        # platform:* labels, created on the fly (mahler#20)
AGENT_MARK = "<!-- mahler"          # every Mahler/agent comment starts with this
AGENT_NOTE = "<!-- mahler:agent -->"  # the line Mahler's own comments start with
HELP_FOOTER = "\n\n<sub>[Mahler commands](https://github.com/mkny13/mahler/blob/main/docs/commands.md)</sub>"
CI_WORKFLOW_FALLBACKS = ("verify", "test")   # tried in order when no `ci` workflow has runs
_CI_TOOLCHAIN_FILES = {
    ".java-version", ".mise.toml", ".node-version", ".nvmrc", ".python-version",
    ".ruby-version", ".sdkmanrc", ".swift-version", ".tool-versions", ".xcode-version",
    "build.gradle", "build.gradle.kts", "global.json", "gradle.properties",
    "gradle-wrapper.properties", "libs.versions.toml", "mise.toml", "package.json",
    "package.resolved", "project.yml", "project.yaml", "settings.gradle",
    "settings.gradle.kts",
}
# `(?:>\s*)?` tolerates the line living inside a markdown blockquote (a "Part
# of #N" written under a quoted "> **Original request:**" preamble) — without
# it, the reference silently fails to parse and the item never gets linked to
# its parent, so close_finished_parents can never close the parent (found
# 2026-09-14 auditing why mahler#83's tree never auto-closed).
DEPENDS_RE = re.compile(r"^\s*(?:>\s*)?Depends on:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
PART_OF_RE = re.compile(r"^\s*(?:>\s*)?(?:\*{1,2})?Part of:?(?:\*{1,2})?\s*#(\d+)",
                        re.IGNORECASE | re.MULTILINE)
# mahler#210: the `## Plan` section's `Files:` line/list, parsed at every sync
# so the scheduler can block two ready/working items from building at once
# when their planned files intersect — mechanical detection instead of
# relying on the sort agent to notice and hand-label an `area:` collision.
PLAN_SECTION_RE = re.compile(r"^##\s*Plan\s*$(.*?)(?=^##\s|\Z)", re.IGNORECASE | re.MULTILINE | re.DOTALL)
FILES_LABEL_RE = re.compile(r"^[ \t]*(?:[-*][ \t]*)?\*{0,2}Files\b[^:\n]{0,30}:\*{0,2}[ \t]*(.*)$",
                            re.IGNORECASE | re.MULTILINE)
FILE_BULLET_RE = re.compile(r"^\s*[-*]\s*(.+?)\s*$")



def _etag_of(out):
    """The ETag header of a `gh api -i` response, or None.

    `gh api -i` prints the status line, then headers (CRLF-terminated), then
    a blank line, then the body. Only the header block is searched, so a
    body that happens to contain the word "etag" can't fool the parse."""
    head = re.split(r"\r?\n\r?\n", out, maxsplit=1)[0]
    m = re.search(r"^etag:\s*(.+?)\s*$", head, re.IGNORECASE | re.MULTILINE)
    return m.group(1) if m else None


def _parent_issue_projection(row):
    fields = ("number", "title", "state", "state_reason", "stateReason",
              "updated_at", "closed_at", "closedAt", "html_url", "url", "body")
    projected = {key: row[key] for key in fields if key in row}
    if "labels" in row:
        labels = row["labels"]
        projected["labels"] = ([{key: label[key] for key in ("name",) if key in label}
                                if isinstance(label, dict) else label for label in labels]
                               if labels is not None else None)
    if "closed_by" in row:
        closer = row["closed_by"]
        projected["closed_by"] = ({key: closer[key] for key in ("login",) if key in closer}
                                  if closer is not None else None)
    return projected


# Fields `gh issue list --json` accepts (gh 2.101/2.102). authorAssociation is
# not one of them; open_issues() reads it from the REST listing instead.
ISSUE_LIST_FIELDS = ("number,title,labels,body,createdAt,updatedAt,comments,url,"
                     "author,blocking,blockedBy")
# `gh issue list` truncates comments to the oldest 100.
LIST_COMMENT_CAP = 100


class GHError(RuntimeError):
    pass


class GHRateLimit(GHError):
    def __init__(self, reset=None):
        self.reset = reset
        super().__init__(f"GitHub API backoff until {reset or 'reset lookup'}")


def _safe_error(message, env):
    token = (env or {}).get("GH_TOKEN")
    if token:
        message = message.replace(token, redact.MARK)
    return redact.redact(message)


def _gh(*args, input=None, timeout=90, env=None):
    try:
        r = subprocess.run(["gh", *args], capture_output=True, text=True,
                           input=input, timeout=timeout, env=env)
    except (subprocess.SubprocessError, OSError) as e:
        raise GHError(f"gh {' '.join(args[:3])}: {_safe_error(str(e), env)}") from None
    if r.returncode != 0:
        response = (r.stdout or "") + "\n" + (r.stderr or "")
        if re.search(r"rate limit exceeded|secondary rate limit", response, re.I):
            match = re.search(r"^x-ratelimit-reset:\s*(\d+)", response, re.I | re.M)
            raise GHRateLimit(int(match[1]) if match else None)
        raise GHError(f"gh {' '.join(args[:3])}: "
                      f"{_safe_error((r.stderr or r.stdout).strip(), env)[:500]}")
    return r.stdout


_LABEL_MISSING_RE = re.compile(
    r"label.*not found|not found.*label|could not add label|'[^']+'\s*not found|\"[^\"]+\"\s*not found",
    re.I,
)


def _is_missing_label_error(exc, label=None):
    msg = str(exc)
    if _LABEL_MISSING_RE.search(msg):
        return True
    if label and (
        f"{label} not found" in msg.lower()
        or f"{label}: not found" in msg.lower()
    ):
        return True
    return False


_MISSING_ISSUE_RE = re.compile(
    r"Could not resolve to an issue|"
    r"GraphQL:\s*Could not resolve to an issue or pull request|"
    r"\bissue\s+view\b.*(?:not found|404)|"
    r"(?:issue|pull request)\s*#?\d*\s*(?:not found|does not exist)",
    re.I,
)


def is_missing_issue_error(exc):
    if _is_missing_label_error(exc):
        return False
    msg = str(exc or "")
    return bool(_MISSING_ISSUE_RE.search(msg))


def _git(path, *args, env=None):
    """Git in a project checkout, for the pushes the conductor owns (D18).
    Goes through the same credential setup as the run's own pushes."""
    for attempt in range(3):
        if attempt:
            time.sleep((0.2, 0.5)[attempt - 1])
        try:
            r = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True,
                               timeout=90, env=env)
        except InterruptedError as e:
            if attempt < 2:
                continue
            raise GHError(f"git {' '.join(args[:3])}: {_safe_error(str(e), env)}") from None
        except (subprocess.SubprocessError, OSError) as e:
            raise GHError(f"git {' '.join(args[:3])}: {_safe_error(str(e), env)}") from None
        if (r.returncode and attempt < 2
                and "interrupted system call" in (r.stderr or r.stdout or "").lower()):
            continue
        break
    if r.returncode != 0:
        raise GHError(f"git {' '.join(args[:3])}: "
                      f"{_safe_error((r.stderr or r.stdout).strip(), env)[:400]}")
    return r.stdout.strip()


def _git_bytes(path, *args, env=None):
    """Run git without decoding or normalizing its output."""
    for attempt in range(3):
        if attempt:
            time.sleep((0.2, 0.5)[attempt - 1])
        try:
            r = subprocess.run(["git", "-C", path, *args], capture_output=True,
                               timeout=90, env=env)
        except InterruptedError as e:
            if attempt < 2:
                continue
            raise GHError(f"git {' '.join(args[:3])}: {_safe_error(str(e), env)}") from None
        except (subprocess.SubprocessError, OSError) as e:
            raise GHError(f"git {' '.join(args[:3])}: {_safe_error(str(e), env)}") from None
        if (r.returncode and attempt < 2
                and b"interrupted system call" in (r.stderr or r.stdout).lower()):
            continue
        break
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).decode("utf-8", "replace").strip()
        raise GHError(f"git {' '.join(args[:3])}: {_safe_error(detail, env)[:400]}")
    return r.stdout


def _git_blob_bytes(path, revision_path, env=None):
    """Raw blob bytes (git show in text mode would corrupt binaries)."""
    try:
        r = subprocess.run(["git", "-C", path, "cat-file", "blob", revision_path],
                           capture_output=True, timeout=90, env=env)
    except (subprocess.SubprocessError, OSError) as e:
        raise GHError(f"git cat-file: {_safe_error(str(e), env)}") from None
    if r.returncode != 0:
        raise GHError("git cat-file: " + _safe_error(
            r.stderr.decode("utf-8", "replace").strip(), env)[:400])
    return r.stdout


_DIFF_INDEX_RE = re.compile(rb"^index [0-9a-f]+\.\.[0-9a-f]+(?: (.*))?$")
_DIFF_HUNK_RE = re.compile(rb"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")


def _normalize_diff(diff):
    """Ignore text blob hashes and hunk line numbers when comparing patches (D18)."""
    result = []
    state = "header"
    pending_index = None

    def flush_index(binary=False):
        nonlocal pending_index
        if pending_index is None:
            return
        line = pending_index
        pending_index = None
        if binary:
            result.append(line)
            return
        match = _DIFF_INDEX_RE.fullmatch(line)
        if match and match.group(1):
            result.append(b"index " + match.group(1))
        elif not match:
            result.append(line)

    for line in diff.split(b"\n"):
        if line.startswith(b"diff --git "):
            flush_index(state == "binary")
            state = "header"
            result.append(line)
        elif state == "header":
            if line.startswith(b"index "):
                flush_index()
                pending_index = line
            elif line.startswith(b"--- "):
                flush_index()
                state = "hunks"
                result.append(line)
            elif line == b"GIT binary patch" or line.startswith(b"Binary files "):
                flush_index(binary=True)
                state = "binary"
                result.append(line)
            else:
                result.append(line)
        elif state == "hunks":
            match = _DIFF_HUNK_RE.match(line)
            result.append(b"@@ @@" + line[match.end():] if match else line)
        else:
            result.append(line)
    flush_index(state == "binary")
    return b"\n".join(result)


def project_client(cfg, pol):
    """Use one project identity for conductor, interactive CLI and MCP calls."""
    from . import github_app

    settings = config.github_app_settings(cfg, pol)
    cache = (config.project_github_app_cache_dir(cfg, pol)
             if hasattr(config, "project_github_app_cache_dir")
             else os.path.join(config.STATE, "github-app-tokens"))
    app = (github_app.Installation(*settings, cache_dir=cache) if settings else None)
    return GH(pol["repo"], env=config.run_env(cfg, config.gh_account_of(pol)), app=app)


def classify_deployment_lookup_error(exc):
    """Sanitize and classify deployment lookup errors into safe diagnostic reasons.

    Never retains raw payloads, headers, tokens, or credential strings.
    """
    if isinstance(exc, (subprocess.TimeoutExpired, TimeoutError)):
        return "deployment lookup timed out"
    msg = str(exc or "")
    m = re.search(
        r"(?:\bHTTP(?:/\d+(?:\.\d+)?)?|\bstatus(?:\s+code)?)\s*[:=]?\s*([1-5]\d{2})\b|\(HTTP\s*([1-5]\d{2})\)",
        msg, re.I)
    if m:
        status = m.group(1) or m.group(2)
        return f"deployment lookup failed (HTTP {status})"
    if re.search(r"\b(timed? ?out|timeout)\b", msg, re.I):
        return "deployment lookup timed out"
    if isinstance(exc, GHRateLimit) or re.search(r"\brate limit\b", msg, re.I):
        return "deployment lookup failed (rate limit)"
    if isinstance(exc, (json.JSONDecodeError, ValueError)):
        return "deployment lookup failed (malformed response)"
    return "deployment lookup failed (provider/auth/response error)"


class WorkflowRuns(list):
    """One workflow's runs; `workflow` is the name that matched, which differs
    from the one asked for when `workflow_runs_since` fell back."""

    def __init__(self, workflow, runs=()):
        super().__init__(runs)
        self.workflow = workflow


class GH:
    def __init__(self, repo, env=None, app=None):
        self.app = app
        self.repo = repo
        self.env = env      # the project's account env (DESIGN D25); None = inherit
        self._relationships = {}
        self.rate_ledger = None
        self._rate_reset = 0
        self._login = None
        self._markers = {}
        self._recent_issues = None
        self._parent_inventory = None

    def _env(self, git=False):
        if self.app is None:
            return self.env
        env = dict(os.environ if self.env is None else self.env)
        env.pop("GH_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        env["GH_HOST"] = "github.com"
        env["GH_TOKEN"] = self.app.token()
        if git:
            # Pin origin to HTTPS and clear saved helpers: SSH and keychains
            # otherwise bypass GH_TOKEN. Nothing persists in the checkout.
            entries = [
                ("credential.helper", ""),
                ("credential.https://github.com.helper", ""),
                ("credential.https://github.com.helper", "!gh auth git-credential"),
            ]
            start = int(env.get("GIT_CONFIG_COUNT", "0"))
            for i, (key, value) in enumerate(entries, start):
                env[f"GIT_CONFIG_KEY_{i}"] = key
                env[f"GIT_CONFIG_VALUE_{i}"] = value
            env["GIT_CONFIG_COUNT"] = str(start + len(entries))
            env["GIT_TERMINAL_PROMPT"] = "0"
        return env

    def _rate_key(self):
        if self.app is not None:
            identity = f"app:{self.app.app_id}:{self.app.installation_id}"
        else:
            env = os.environ if self.env is None else self.env
            identity = json.dumps([env.get(k, "") for k in
                                   ("GH_HOST", "GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN")])
        return "github_backoff:" + hashlib.sha256(identity.encode()).hexdigest()

    def _gh(self, *args, **kw):
        key = self._rate_key()
        reset = (float(self.rate_ledger.get_kv(key, "0")) if self.rate_ledger is not None
                 else self._rate_reset)
        if time.time() < reset:
            raise GHRateLimit(reset)
        env = self._env()
        try:
            return _gh(*args, env=env, **kw)
        except GHRateLimit as exc:
            reset = exc.reset
            if reset is None:
                # gh's high-level commands omit response headers. One quota
                # lookup obtains the reset without retrying the failed action.
                try:
                    data = json.loads(_gh("api", "rate_limit", env=env))
                    exhausted = [r["reset"] for r in data.get("resources", {}).values()
                                 if r.get("remaining") == 0 and r.get("reset")]
                    reset = max(exhausted) if exhausted else None
                except (GHError, ValueError, KeyError, TypeError):
                    pass
            reset = max(float(reset or 0), time.time() + 60) if reset else time.time() + 3600
            self._rate_reset = reset
            if self.rate_ledger is not None:
                self.rate_ledger.set_kv(key, str(reset))
            raise GHRateLimit(reset) from None

    def _git_args(self, args):
        if self.app and args and args[0] in ("fetch", "push", "ls-remote"):
            return tuple(f"https://github.com/{self.repo}.git" if arg == "origin" else arg
                         for arg in args)
        return args

    def _git(self, path, *args):
        # D38: git fetch/push use the account's own git credentials, not the
        # GitHub App token used for API writes.
        return _git(path, *self._git_args(args), env=self._git_env())

    def _git_env(self):
        if self.app is None:
            return self.env
        # Keep the configured account identity for git fetch/push (including
        # account-scoped GH_TOKEN/GITHUB_TOKEN) while still avoiding App-token
        # minting here: only _env() resolves self.app.token().
        return dict(os.environ if self.env is None else self.env)

    def open_issues(self):
        # gh paginates up to --limit. Grow until the result proves exhaustion,
        # retaining its author and dependency fields for intake classification.
        limit = 300
        while True:
            out = self._gh("issue", "list", "-R", self.repo, "--state", "open",
                           "--limit", str(limit), "--json", ISSUE_LIST_FIELDS)
            issues = json.loads(out)
            if len(issues) < limit:
                break
            limit *= 2
        for issue in issues:
            author = issue.get("author")
            issue["authorLogin"] = author.get("login") if isinstance(author, dict) else None
        if any(isinstance(i["authorLogin"], str) and i["authorLogin"] for i in issues):
            # `gh issue list --json` has no authorAssociation field; the REST
            # listing does. A missing association stays untrusted (D46).
            associations = self._open_issue_associations()
            for issue in issues:
                issue["authorAssociation"] = associations.get(issue["number"])
        self._relationships = {
            issue["number"]: {
                "blocking": _relationship_refs(issue.get("blocking"), self.repo),
                "blockedBy": _relationship_refs(issue.get("blockedBy"), self.repo),
            }
            for issue in issues
        }
        return issues

    def _open_issue_associations(self):
        """Issue number -> author_association for every open issue (REST)."""
        pages = json.loads(self._gh(
            "api", f"repos/{self.repo}/issues?state=open&per_page=100",
            "--paginate", "--slurp"))
        return {i["number"]: i.get("author_association")
                for page in pages for i in page if "pull_request" not in i}

    def authenticated_login(self):
        """The configured user identity, not an App installation's bot identity."""
        if self._login is None:
            user = json.loads(_gh("api", "user", env=self._git_env()))
            login = user.get("login") if isinstance(user, dict) else None
            if not isinstance(login, str) or not login.strip():
                raise GHError("gh api user returned no configured login")
            self._login = login
        return self._login

    def app_login(self):
        """The configured App's GitHub issue-author login, if this project has one."""
        return self.app.app_login() if self.app is not None else None

    def _relationships_of(self, number):
        """Both native GitHub dependency directions for one issue.

        A full sync gets these fields in open_issues(), so this normally costs
        no extra request. Direct callers still get a current issue view.
        """
        if number not in self._relationships:
            out = self._gh("issue", "view", str(number), "-R", self.repo,
                           "--json", "blocking,blockedBy")
            issue = json.loads(out)
            return {
                "blocking": _relationship_refs(issue.get("blocking"), self.repo),
                "blockedBy": _relationship_refs(issue.get("blockedBy"), self.repo),
            }
        return self._relationships[number]

    def blocked_by_of(self, number):
        """Issues that natively block ``number`` on GitHub: issue numbers, or
        qualified {repo, number} dependencies in another repository."""
        return list(self._relationships_of(number)["blockedBy"])

    def issues_changed(self, etag=None):
        """Conditional probe of the issue collection, open and closed (mahler#90).

        One `gh api -i` GET with If-None-Match instead of the full `gh issue
        list`: a 304 doesn't count against the REST rate limit, so a quiet
        repo costs ~nothing per tick, and sync() skips the fetch (and the
        per-item closed checks) entirely. `sort=updated` makes the ETag a
        change-detector for the whole collection — any issue update re-sorts
        it to the top of page 1, changing the body and with it the ETag.
        `state=all` matters: a closed issue leaves the open collection, so
        with `state=open` closing any but the newest issue left the page, and
        the ETag, unchanged (mahler#2365). A 304 still means no change.

        Returns (changed, etag): False → keep polling with the same etag;
        True → the new etag to store (None when it couldn't be read, which
        just means the next tick probes with the old one and re-fetches).
        `gh api` treats a 304 as an error (exit 1, "gh: HTTP 304"), so that
        is caught here rather than surfacing as a failed sync."""
        args = ["api", "-i",
                f"repos/{self.repo}/issues?state=all&sort=updated&direction=desc&per_page=1"]
        if etag:
            args += ["-H", f"If-None-Match: {etag}"]
        try:
            out = self._gh(*args, timeout=30)
        except GHError as e:
            if "HTTP 304" in str(e):
                return False, etag
            raise
        return True, _etag_of(out)

    def issue_labels(self, number):
        out = self._gh("issue", "view", str(number), "-R", self.repo, "--json", "labels")
        return label_names(json.loads(out))

    def issue_state(self, number):
        out = self._gh("issue", "view", str(number), "-R", self.repo, "--json", "state")
        return json.loads(out)["state"]          # OPEN | CLOSED

    def issue_closure(self, number):
        """(state, close time) of an issue: OPEN | CLOSED, with no time while it is open.

        `gh issue view` answers for a pull request's number too; that is an error here."""
        issue = json.loads(self._gh("issue", "view", str(number), "-R", self.repo,
                                    "--json", "state,closedAt,url", timeout=15))
        if issue["url"].split("/")[-2] != "issues":
            raise GHError(f"#{number} is not an issue")
        return issue["state"], issue["closedAt"] or None

    def pr_closure(self, number):
        """(state, close time) of a pull request, including merged PRs."""
        pr = json.loads(self._gh("pr", "view", str(number), "-R", self.repo,
                                 "--json", "state,closedAt", timeout=15))
        return pr["state"], pr["closedAt"] or None

    def issue_close_reason(self, number):
        """One of CLOSE_REASONS, or None when GitHub records none (old closes).

        Ask only after `issue_state` said CLOSED: a reopened issue has a reason too."""
        out = self._gh("issue", "view", str(number), "-R", self.repo, "--json", "stateReason")
        reason = (json.loads(out).get("stateReason") or "").lower()
        return reason if reason in CLOSE_REASONS else None

    def issue_closed_by(self, number):
        """REST closure attribution, absent from some inventory payloads."""
        issue = json.loads(self._gh("api", f"repos/{self.repo}/issues/{int(number)}"))
        return issue.get("closed_by") or {}

    def issue_relocation(self, number):
        """Check REST API for an issue's transferred destination or deletion.

        If the issue was transferred to another repository, GitHub REST API
        follows the redirect and returns the issue from the new repository.
        If it was deleted or never existed, GitHub returns 404.
        """
        try:
            out = self._gh("api", f"repos/{self.repo}/issues/{number}")
            data = json.loads(out)
            if not isinstance(data, dict):
                return None
            repo_url = data.get("repository_url", "")
            expected_repo_url = f"https://api.github.com/repos/{self.repo}".lower()
            html_url = data.get("html_url", "")
            if (repo_url and repo_url.lower() != expected_repo_url) or (
                html_url and f"/{self.repo}/issues/" not in html_url
            ):
                return {
                    "url": data.get("url"),
                    "html_url": html_url,
                    "repository_url": repo_url,
                    "number": data.get("number"),
                }
            return None
        except GHError as exc:
            if "HTTP 404" in str(exc) or "Not Found" in str(exc):
                return None
            raise
        except (json.JSONDecodeError, ValueError):
            return None

    def _parent_pages(self, endpoint):
        """Bounded, exhaustive REST reads; truncation is never an empty relation."""
        rows = []
        for page in range(1, 21):
            batch = json.loads(self._gh("api", f"{endpoint}&per_page=100&page={page}"))
            if not isinstance(batch, list):
                raise GHError("invalid parent relationship page")
            rows.extend(batch)
            if len(batch) < 100:
                return rows
        raise GHError("parent relationship pagination incomplete")

    def parent_issue_inventory(self):
        """Cache complete inventory; later ticks only read changed issues.

        Bootstrap advances at most 20 pages per tick, failing closed until
        complete. Created order keeps earlier bootstrap pages stable.
        """
        from datetime import datetime, timezone
        if self._parent_inventory is not None:
            return self._parent_inventory
        key = f"parent_inventory:v1:{self.repo}"
        saved = self.rate_ledger.get_kv(key) if self.rate_ledger is not None else None
        cache = json.loads(saved) if saved else {}
        stored_rows = cache.get('rows', [])
        rows = {r['number']: _parent_issue_projection(r) for r in stored_rows}
        since = cache.get('since')
        started = cache.get('started') or datetime.now(timezone.utc).isoformat(timespec='seconds')
        page = cache.get('page', 1)
        endpoint = f"repos/{self.repo}/issues?state=all&sort=created&direction=asc"
        if since:
            endpoint += f"&since={quote(since, safe='')}"
        for _ in range(20):
            batch = json.loads(self._gh('api', f"{endpoint}&per_page=100&page={page}"))
            if not isinstance(batch, list):
                raise GHError('invalid parent inventory page')
            rows.update((r['number'], _parent_issue_projection(r))
                        for r in batch if 'pull_request' not in r)
            if len(batch) < 100:
                self._parent_inventory = list(rows.values())
                if (self.rate_ledger is not None
                        and (not since or self._parent_inventory != stored_rows)):
                    self.rate_ledger.set_kv(key, json.dumps({'rows': self._parent_inventory,
                                                           'since': started}))
                return self._parent_inventory
            page += 1
            if not since and self.rate_ledger is not None:
                self.rate_ledger.set_kv(key, json.dumps({'rows': list(rows.values()),
                                                       'page': page, 'started': started}))
        # Only bootstrap can safely resume a page offset across ticks. Delta
        # reads restart at their previous watermark if they exceed the cap.
        raise GHError('parent inventory pagination incomplete; retry next tick')

    def sub_issues(self, number):
        rows = self._parent_pages(f"repos/{self.repo}/issues/{number}/sub_issues?")
        for row in rows:
            if row.get("repository_url", "").lower() != f"https://api.github.com/repos/{self.repo}".lower():
                raise GHError("unsupported cross-repository sub-issue")
        return [row["number"] for row in rows]

    def closing_prs(self, number, *, local_only=False, include_cross_repo=False):
        """Include historical closed PRs and prove connection exhaustion.

        A PR in another repository is refused by default, left out with
        `local_only`, or included with `include_cross_repo`."""
        owner, repo = self.repo.split("/")
        query = """query($owner:String!, $repo:String!, $number:Int!, $cursor:String) {
          repository(owner:$owner,name:$repo) { issue(number:$number) {
            closedByPullRequestsReferences(first:100,after:$cursor,includeClosedPrs:true) {
              nodes { number state mergedAt url repository { nameWithOwner } }
              pageInfo { hasNextPage endCursor }
            }
          } }
        }"""
        rows, seen = [], set()
        cursor = None
        for _ in range(1000):
            args = ["api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}",
                    "-f", f"repo={repo}", "-F", f"number={number}"]
            if cursor:
                args += ["-f", f"cursor={cursor}"]
            result = json.loads(self._gh(*args))
            if result.get("errors"):
                raise GHError("closing PR lookup failed")
            connection = result["data"]["repository"]["issue"]["closedByPullRequestsReferences"]
            for row in connection["nodes"]:
                if row["repository"]["nameWithOwner"].lower() != self.repo.lower():
                    if local_only:
                        continue
                    if not include_cross_repo:
                        raise GHError("unsupported cross-repository closing PR")
                rows.append(row)
            page = connection["pageInfo"]
            if page["hasNextPage"] is False:
                return rows
            cursor = page["endCursor"]
            if not cursor or cursor in seen:
                raise GHError("closing PR pagination incomplete")
            seen.add(cursor)
        raise GHError("closing PR pagination incomplete")

    def issue_reopens(self, number):
        """Actual reopen timestamps; issue updatedAt also changes on later edits."""
        pages = json.loads(self._gh(
            "api", f"repos/{self.repo}/issues/{number}/events?per_page=100",
            "--paginate", "--slurp"))
        return [event["created_at"] for page in pages for event in page
                if event.get("event") == "reopened"]

    def issue_comments(self, number):
        """Fetch every comment, retaining GitHub attribution and durable identity."""
        pages = json.loads(self._gh(
            "api", f"repos/{self.repo}/issues/{number}/comments?per_page=100",
            "--paginate", "--slurp"))
        return [{"body": c.get("body", ""), "createdAt": c.get("created_at"),
                 "author": c.get("user"), "authorAssociation": c.get("author_association"),
                 "id": c.get("id"), "url": c.get("html_url")}
                for page in pages for c in page]

    def closed_issues_30d(self, *, now=None):
        """Return all issues closed in the trailing 30 days, or fail closed."""
        from datetime import datetime, timedelta, timezone

        now = now or datetime.now(timezone.utc)
        cutoff = now - timedelta(days=30)
        limit = 100
        while True:
            out = self._gh(
                "issue", "list", "-R", self.repo,
                "--state", "closed",
                "--search", f"closed:>={cutoff.date().isoformat()}",
                "--limit", str(limit),
                "--json", "number,title,body,labels,closedAt,stateReason",
            )
            try:
                issues = json.loads(out)
            except (ValueError, TypeError) as exc:
                raise GHError("invalid closed issue inventory JSON") from exc
            if not isinstance(issues, list) or len(issues) > limit:
                raise GHError("invalid closed issue inventory")
            if len(issues) < limit:
                break
            if limit == 1000:
                raise GHError("closed issue inventory exceeds GitHub search limit")
            limit = min(limit * 2, 1000)
        results = []
        for issue in issues:
            if (not isinstance(issue, dict)
                    or not isinstance(issue.get("number"), int)
                    or not isinstance(issue.get("title"), str)
                    or not isinstance(issue.get("body"), str)
                    or not isinstance(issue.get("labels"), list)
                    or any(not isinstance(label, dict) or not isinstance(label.get("name"), str)
                           for label in issue["labels"])
                    or "stateReason" not in issue
                    or (issue["stateReason"] is not None
                        and not isinstance(issue["stateReason"], str))):
                raise GHError("invalid closed issue inventory entry")
            try:
                closed_at = datetime.fromisoformat(issue["closedAt"].replace("Z", "+00:00"))
                if closed_at.utcoffset() is None:
                    raise ValueError("missing timezone")
            except (KeyError, AttributeError, TypeError, ValueError) as exc:
                raise GHError("invalid closed issue timestamp") from exc
            if cutoff <= closed_at <= now:
                results.append(issue)
        return results

    def comment(self, number, body, *, agent=True):
        """Console answers are human replies; all conductor comments stay marked."""
        if agent:
            if not body.startswith(AGENT_MARK):
                body = AGENT_NOTE + "\n" + body
            if not body.endswith(HELP_FOOTER):
                body += HELP_FOOTER
        self._gh("issue", "comment", str(number), "-R", self.repo, "--body-file", "-", input=body)

    def set_state_label(self, number, state, current_labels):
        want = STATE_LABELS.get(state)
        drop = [l for l in current_labels if l in LABEL_STATES and l != want]
        args = ["issue", "edit", str(number), "-R", self.repo]
        for l in drop:
            args += ["--remove-label", l]
        if want and want not in current_labels:
            args += ["--add-label", want]
        if len(args) > 5:
            try:
                self._gh(*args)
            except GHRateLimit:
                raise
            except GHError as exc:
                if not (want and want not in current_labels and _is_missing_label_error(exc, want)):
                    raise
                self.ensure_label(want)
                self._gh(*args)

    def set_pin_labels(self, number, want, current_labels):
        """`platform:*` labels are the pin's store of record (mahler#20): sync()
        re-derives pin=pin_of(labels) every tick, so a pin change must land here.
        Keeps exactly the label `want` names, or none at all; skips the gh call
        when nothing would change."""
        keep = f"platform:{want}" if want else None
        drop = [l for l in current_labels if l.startswith("platform:") and l != keep]
        args = ["issue", "edit", str(number), "-R", self.repo]
        for l in drop:
            args += ["--remove-label", l]
        if keep and keep not in current_labels:
            # --add-label fails on a label the repo doesn't have yet; --force
            # makes this idempotent (an existing label keeps its color).
            self._gh("label", "create", keep, "-R", self.repo, "--color", PIN_COLOR, "--force")
            args += ["--add-label", keep]
        if len(args) > 5:
            self._gh(*args)

    def add_label(self, number, label):
        self._gh("issue", "edit", str(number), "-R", self.repo, "--add-label", label)

    def remove_label(self, number, label):
        self._gh("issue", "edit", str(number), "-R", self.repo, "--remove-label", label)

    def request_dependency_rebase(self, number, bot):
        """Ask the owning bot to regenerate its branch using this project's login."""
        if bot == "dependabot":
            # Dependabot rejects commands authored by GitHub Apps even when
            # posting the comment succeeds. Use the project's existing user
            # credentials, as git writes do, without minting an App token.
            # Dependabot only acts on a command at the very start of the
            # comment, so post it bare: no agent marker, no help footer.
            GH(self.repo, env=self.env).comment(number, "@dependabot rebase", agent=False)
        elif bot == "renovate":
            pages = json.loads(self._gh(
                "api", f"repos/{self.repo}/labels?per_page=100", "--paginate", "--slurp"))
            if not any(label["name"].casefold() == "rebase" for page in pages for label in page):
                # Never --force: even a concurrent creation must preserve metadata.
                self._gh("label", "create", "rebase", "-R", self.repo)
            self.add_label(number, "rebase")
        else:
            raise ValueError(f"Unsupported dependency bot: {bot}")

    def request_dependency_recreate(self, number):
        """Ask Dependabot to rebuild a PR it ignored rebase commands on (mahler#2144)."""
        GH(self.repo, env=self.env).comment(number, "@dependabot recreate", agent=False)

    def ensure_label(self, name, color=None):
        if color is None:
            color = LABEL_COLORS.get(name, "ededed")
        self._gh("label", "create", name, "-R", self.repo, "--color", color, "--force")

    def ensure_labels(self):
        for name, color in LABEL_COLORS.items():
            self.ensure_label(name, color)

    def ensure_pass_label(self, pass_name):
        self.ensure_label(f"pass:{pass_name}", PIN_COLOR)

    def workflow_runs_since(self, workflow, since_iso):
        """Successful runs of *workflow* created on or after *since_iso*.

        Names match case-insensitively. Repos also call their CI workflow
        `verify` or `test`, so when *workflow* is `ci` and has no runs, the
        first of those with runs is used instead; two workflows are never mixed.

        Returns WorkflowRuns of (created_at, updated_at, seconds from
        run_started_at to updated_at). Raises GHError if the result is incomplete.
        """
        def run_key(run):
            run_id = run.get('id')
            if run_id is None:
                return ('run', run.get('name'), run.get('created_at'), run.get('updated_at'))
            return ('id', run_id)

        def fetch_window(lower, upper=None):
            runs = []
            total_count = 0
            for page in range(1, 11):
                if upper is None:
                    created = '>=' + lower
                else:
                    created = lower + '..' + upper
                out = self._gh(
                    'api', f"repos/{self.repo}/actions/runs?status=success"
                    f"&created={quote(created, safe='')}&per_page=100&page={page}")
                data = json.loads(out)
                if not isinstance(data, dict):
                    raise GHError('actions/runs response not JSON')
                batch = data.get('workflow_runs', [])
                if not isinstance(batch, list):
                    raise GHError('actions/runs: workflow_runs not a list')
                runs.extend(batch)
                total_count = data.get('total_count', len(runs))
                if len(batch) < 100:
                    break

            if total_count <= len(runs):
                return runs
            if len(runs) != 1000 or total_count <= 1000:
                raise GHError('actions/runs: incomplete result')

            # GitHub caps a filtered Actions run listing at 1,000 results.
            # Split at the oldest fetched run; inclusive ranges may overlap,
            # so the combined result is deduplicated below.
            boundary = min(run.get('created_at', '') for run in runs)
            if not boundary or boundary <= lower or (upper is not None and boundary >= upper):
                raise GHError('actions/runs: incomplete result')
            older = fetch_window(lower, boundary)
            older_keys = {run_key(run) for run in older}
            newer = fetch_window(boundary, upper)
            return older + [run for run in newer if run_key(run) not in older_keys]

        all_runs = fetch_window(since_iso)
        # Filter by workflow name
        names = [workflow]
        if workflow.casefold() == 'ci':
            names += CI_WORKFLOW_FALLBACKS
        for matched in names:
            runs = [r for r in all_runs
                    if (r.get('name') or '').casefold() == matched.casefold()]
            if runs:
                break
        else:
            matched = workflow
        # Build (created_at, updated_at, duration) entries
        from datetime import datetime, timezone
        result = WorkflowRuns(matched)
        for run in runs:
            created = run.get('created_at')
            updated = run.get('updated_at')
            started = run.get('run_started_at')
            if not created or not updated:
                continue
            try:
                created_dt = datetime.fromisoformat(created.replace('Z', '+00:00'))
                updated_dt = datetime.fromisoformat(updated.replace('Z', '+00:00'))
            except (ValueError, TypeError):
                continue
            if started:
                started_dt = datetime.fromisoformat(started.replace('Z', '+00:00'))
                duration = max(0, (updated_dt - started_dt).total_seconds())
            else:
                duration = max(0, (updated_dt - created_dt).total_seconds())
            result.append((created, updated, duration))
        return result

    def _marker_author_trusted(self, login, association, failures):
        """Whether a REST row's author may own a hidden marker (D46).

        Anyone can write a marker on a public repo, so only a trusted actor's or
        this project's own App or account counts. The configured identities are
        resolved only for authors GitHub's attribution doesn't settle. A failed
        lookup trusts nobody and is kept in `failures` by identity, so one marker
        search never repeats it; see _raise_if_unsettled()."""
        if trusted_actor(login, association, (self.repo.split("/", 1)[0],)):
            return True

        def app_comment_login():
            # REST names an App `<slug>[bot]`; a human could hold the bare slug.
            app = self.app_login()
            return (f"{app[4:]}[bot]" if isinstance(app, str)
                    and app.startswith("app/") and app[4:] else None)

        for name, resolve in (("app", app_comment_login),
                              ("account", self.authenticated_login)):
            if name in failures:
                continue
            try:
                if trusted_actor(login, None, (resolve(),)):
                    return True
            except GHError as exc:
                failures[name] = exc
            except ValueError:
                failures[name] = GHError("configured GitHub identity lookup returned invalid JSON")
        return False

    @staticmethod
    def _raise_if_unsettled(failures):
        """A match we couldn't attribute is not "absent": the caller would file a duplicate."""
        for exc in failures.values():
            raise exc

    def issue_by_marker(self, marker, state=None):
        """Trusted author's exact body match in bounded search, with a recent
        index-lag fallback. `state` ("open" or "closed") limits the match;
        None matches issues in any state."""
        key = (marker, state)
        if key in self._markers:
            return self._markers[key]
        state_term = f' is:{state}' if state else ''
        query = quote(f'repo:{self.repo} is:issue{state_term} in:body "{marker}"', safe='')
        data = json.loads(self._gh('api', f'search/issues?q={query}&per_page=100'))
        rows = data['items']
        failures = {}

        def owns_marker(row):
            return ('pull_request' not in row and marker in (row.get('body') or '')
                    and (state is None or row.get('state') == state)
                    and self._marker_author_trusted((row.get('user') or {}).get('login'),
                                                    row.get('author_association'), failures))

        for row in rows:
            if owns_marker(row):
                self._markers[key] = row['html_url']
                return row['html_url']
        if data.get('incomplete_results') or data.get('total_count', len(rows)) > 100:
            raise GHError('marker search incomplete')
        if self._recent_issues is None:
            self._recent_issues = json.loads(self._gh('api',
                f'repos/{self.repo}/issues?state=all&sort=updated&direction=desc&per_page=100'))
        url = next((r['html_url'] for r in self._recent_issues if owns_marker(r)), None)
        if url is None:
            self._raise_if_unsettled(failures)
        self._markers[key] = url
        return url

    def create_issue(self, title, body="", labels=()):
        args = ["issue", "create", "-R", self.repo, "--title", title, "--body-file", "-"]
        for l in labels:
            args += ["--label", l]
        def invalidate_markers():
            self._recent_issues = None
            markers = set(re.findall(r"<!-- mahler:[^>]+-->", body))
            for key in [k for k in self._markers if k[0] in markers]:
                del self._markers[key]
        try:
            url = self._gh(*args, input=body).strip()
        except GHRateLimit:
            invalidate_markers()
            raise
        except GHError as exc:
            # A failed response can follow a successful server-side creation.
            invalidate_markers()
            # A freshly onboarded repo has none of Mahler's labels (mahler#1531).
            if not (labels and re.search(r"label.*not found|not found.*label|could not add label",
                                         str(exc), re.I)):
                raise
            self.ensure_labels()
            url = self._gh(*args, input=body).strip()
        invalidate_markers()
        for marker in re.findall(r"<!-- mahler:[^>]+-->", body):
            self._markers[marker, None] = self._markers[marker, "open"] = url
        self._parent_inventory = None
        return url

    def discussion_issue(self, number):
        """Current issue and exhaustive comments, with a content revision token."""
        import hashlib
        issue = json.loads(self._gh("api", f"repos/{self.repo}/issues/{int(number)}"))
        if "pull_request" in issue:
            raise GHError("discussion tools accept issues, not pull requests")
        comments = self.issue_comments(number)
        result = {"number": issue["number"], "title": issue["title"],
                  "body": issue.get("body") or "", "labels": label_names(issue),
                  "url": issue["html_url"], "updated_at": issue["updated_at"],
                  "authorLogin": (issue.get("user") or {}).get("login"),
                  "authorAssociation": issue.get("author_association"),
                  "comments": comments}
        result["version"] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
        return result

    def discussion_edit(self, number, expected_version, refinement, marker, *, before_write=None):
        # Re-read immediately before writing. GitHub issue edits have no atomic
        # compare-and-swap API; this detects observed drift, not a later remote race.
        issue = self.discussion_issue(number)
        if issue["version"] != expected_version:
            raise GHError("conflict: issue changed; read it again before refining")
        if before_write is not None:
            before_write(issue)
        self.edit_issue_body(number, issue["body"] + "\n\n## Discussion refinement\n"
                             + refinement + "\n\n" + marker)
        return issue["url"]

    def edit_issue_body(self, number, body):
        self._gh("issue", "edit", str(number), "-R", self.repo,
                 "--body-file", "-", input=body)

    def default_branch_settings(self):
        """Read merge policy and the default branch; never change settings."""
        return json.loads(self._gh("api", f"repos/{self.repo}"))

    def branch_protection(self, branch):
        """Unavailable/unsupported protection raises GHError, not a clean pass."""
        return json.loads(self._gh(
            "api", f"repos/{self.repo}/branches/{quote(branch, safe='')}/protection"))

    def branch_rules(self, branch):
        """Effective ruleset rules, which can supplement classic protection."""
        return json.loads(self._gh(
            "api", f"repos/{self.repo}/rules/branches/{quote(branch, safe='')}"))

    def ruleset(self, ruleset_id):
        """Full ruleset (the only place `bypass_actors` appears); read-only."""
        return json.loads(self._gh("api", f"repos/{self.repo}/rulesets/{int(ruleset_id)}"))

    def required_status_checks(self, branch):
        """Return the set of required status check contexts for `branch`.

        Queries classic branch protection and repository rulesets, returning
        a set of check context names. Explicit 403/404 responses mean the
        configuration is absent or unavailable to this installation. Other
        lookup and response failures are uncertain and must be retried.
        """
        if not branch:
            return set()
        if not hasattr(self, "_required_status_checks_cache"):
            self._required_status_checks_cache = {}
        if branch in self._required_status_checks_cache:
            return set(self._required_status_checks_cache[branch])

        contexts = set()
        errors = []

        def tolerated_absence(exc):
            return bool(re.search(r"\bHTTP\s+(?:403|404)\b", str(exc), re.IGNORECASE))

        def required_list(value, where):
            if value is None:
                return []
            if not isinstance(value, list):
                raise ValueError(f"malformed {where}: expected a list")
            return value

        try:
            protection = self.branch_protection(branch)
            if not isinstance(protection, dict):
                raise ValueError("malformed branch protection response: expected an object")
            status = protection.get("required_status_checks")
            if status is not None:
                if not isinstance(status, dict):
                    raise ValueError("malformed required_status_checks protection: expected an object")
                for context in required_list(status.get("contexts"), "protection contexts"):
                    if not isinstance(context, str):
                        raise ValueError("malformed protection context: expected a string")
                    if context:
                        contexts.add(context)
                for check in required_list(status.get("checks"), "protection checks"):
                    if not isinstance(check, dict) or not isinstance(check.get("context"), str):
                        raise ValueError("malformed protection check: expected a context string")
                    if check["context"]:
                        contexts.add(check["context"])
        except GHError as exc:
            if not tolerated_absence(exc):
                errors.append(exc)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            errors.append(exc)

        try:
            rules = self.branch_rules(branch)
            if not isinstance(rules, list):
                raise ValueError("malformed branch rules response: expected a list")
            for rule in rules:
                if not isinstance(rule, dict):
                    raise ValueError("malformed branch rule: expected an object")
                if rule.get("type") != "required_status_checks":
                    continue
                params = rule.get("parameters")
                if not isinstance(params, dict):
                    raise ValueError("malformed required status check rule parameters")
                for check in required_list(
                        params.get("required_status_checks"), "ruleset required checks"):
                    if not isinstance(check, dict) or not isinstance(check.get("context"), str):
                        raise ValueError("malformed ruleset check: expected a context string")
                    if check["context"]:
                        contexts.add(check["context"])
        except GHError as exc:
            if not tolerated_absence(exc):
                errors.append(exc)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            errors.append(exc)

        if errors:
            raise errors[0]

        self._required_status_checks_cache[branch] = set(contexts)
        return set(contexts)

    # ---------- the conductor ships (DESIGN D18) ----------

    def issue_body(self, number):
        return json.loads(self._gh("issue", "view", str(number), "-R", self.repo,
                                   "--json", "body")).get("body") or ""

    def push_branch(self, path, branch, ref, *, expected_head=None):
        """Make origin's `branch` point at the saved work `ref` (D18).

        `ref` is an already-pushed ref (a mahler/snapshot/* branch). No-op when
        `branch` is already there. With expected_head, `ref` is a local commit
        and the push is conditional on the remote still being at expected_head.
        Returns the sha now at `branch`."""
        if expected_head is not None:
            sha = self._git(path, "rev-parse", "--verify", f"{ref}^{{commit}}")
            self._git(path, "push", "--quiet", "--no-verify",
                      f"--force-with-lease=refs/heads/{branch}:{expected_head}",
                      "origin", f"{sha}:refs/heads/{branch}")
            return sha
        if re.fullmatch(r"mahler/revert-\d+", ref):
            # Console reverts are prepared locally by the tick; only the
            # conductor pushes them, after acquiring its lease.
            sha = self._git(path, "rev-parse", "--verify", f"refs/heads/{ref}^{{commit}}")
        else:
            self._git(path, "fetch", "--quiet", "--force", "origin", f"refs/heads/{ref}")
            sha = self._git(path, "rev-parse", "FETCH_HEAD")
        out = subprocess.run(["git", "-C", path, *self._git_args(("ls-remote", "origin",
                              f"refs/heads/{branch}"))], capture_output=True, text=True,
                             timeout=90, env=self._git_env())
        if out.returncode == 0 and out.stdout.strip().startswith(sha):
            return sha
        self._git(path, "push", "--quiet", "--no-verify", "--force", "origin",
                  f"{sha}:refs/heads/{branch}")
        return sha

    def pr_for_head(self, head):
        """An open PR already made from `head` in this repo, or None (idempotent PR opening).

        `--head` also matches fork PRs using the same branch name, which are
        never returned (nor is a PR whose origin is unreported). The high limit
        stops newer fork PRs from crowding ours out of the result."""
        out = self._gh("pr", "list", "-R", self.repo, "--head", head, "--state", "open",
                       "--limit", "1000", "--json", "number,isCrossRepository")
        return next((pr["number"] for pr in json.loads(out)
                     if pr.get("isCrossRepository") is False), None)

    def pr_create(self, head, base, title, body):
        out = self._gh("pr", "create", "-R", self.repo, "--head", head, "--base", base,
                       "--title", title, "--body-file", "-", input=body)
        m = re.search(r"/pull/(\d+)", out)
        if not m:
            raise GHError(f"gh pr create: no PR url in {out.strip()[:200]!r}")
        return int(m.group(1))

    def pr_refresh_mergeability(self, number):
        """Request GitHub's on-demand mergeability computation."""
        self._gh("api", "--method", "GET", f"repos/{self.repo}/pulls/{number}")

    def pr_view(self, number):
        view = json.loads(self._gh("pr", "view", str(number), "-R", self.repo, "--json",
                                   "state,body,statusCheckRollup,mergeable,headRefName,"
                                   "headRefOid,baseRefName,baseRefOid,mergeCommit,title,mergedAt,mergeStateStatus"))
        rollup = view.get("statusCheckRollup")
        if isinstance(rollup, list) and view.get("headRefOid"):
            view["statusCheckRollup"] = self._enrich_check_runs(rollup, view["headRefOid"])
        return view

    def _enrich_check_runs(self, rollup, head_sha):
        """Attach original Actions execution identity only to duplicate check names."""
        duplicate_names = {}
        for check in rollup:
            name = check.get("name")
            if name:
                duplicate_names[name] = duplicate_names.get(name, 0) + 1
        candidates = []
        for index, check in enumerate(rollup):
            if not check.get("name") or duplicate_names.get(check["name"], 0) < 2:
                continue
            match = _ACTION_RUN_URL.match(check.get("detailsUrl") or "")
            if match and match.group(2).casefold() == self.repo.casefold():
                candidates.append((index, check, match.group(1).casefold(),
                                   match.group(2), int(match.group(3))))
        if not candidates:
            return rollup

        runs = self.workflow_runs_for_commit(head_sha)
        runs_by_id = {}
        for run in runs:
            if not isinstance(run, dict):
                continue
            if run.get("head_sha") != head_sha or type(run.get("id")) is not int:
                continue
            repository_data = run.get("repository")
            run_repo = (repository_data.get("full_name")
                        if isinstance(repository_data, dict) else None)
            if run_repo and (not isinstance(run_repo, str)
                             or run_repo.casefold() != self.repo.casefold()):
                continue
            runs_by_id.setdefault(run["id"], []).append(run)

        enriched = list(rollup)
        actions_by_id = {}
        for index, check, provider, repository, run_id in candidates:
            matches = runs_by_id.get(run_id, [])
            if len(matches) != 1:
                continue
            listed_run = matches[0]
            if run_id not in actions_by_id:
                actions_by_id[run_id] = self.actions_run(run_id)
            run = actions_by_id[run_id]
            if not isinstance(run, dict):
                continue
            workflow_id = listed_run.get("workflow_id")
            created_at = listed_run.get("created_at")
            attempt = run.get("run_attempt")
            listed_order = _execution_timestamp(created_at)
            action_order = _execution_timestamp(run.get("created_at"))
            if (type(workflow_id) is not int or workflow_id <= 0
                    or type(run.get("id")) is not int or run["id"] != run_id
                    or type(run.get("workflow_id")) is not int
                    or run["workflow_id"] != workflow_id
                    or run.get("head_sha") != head_sha
                    or type(attempt) is not int or attempt <= 0
                    or listed_order is None or action_order != listed_order):
                continue
            for metadata in (listed_run, run):
                repository_data = metadata.get("repository")
                full_name = (repository_data.get("full_name")
                             if isinstance(repository_data, dict) else None)
                if full_name and (not isinstance(full_name, str)
                                  or full_name.casefold() != repository.casefold()):
                    break
            else:
                enriched[index] = {
                    **check,
                    "_mahler_execution": {
                        "provider": provider, "repository": repository,
                        "workflow_id": workflow_id, "head_sha": head_sha,
                        "created_at": created_at, "run_id": run_id,
                        "run_attempt": attempt,
                    },
                }
        return enriched

    def actions_job(self, job_id):
        """One Actions job: its conclusion, runner and steps."""
        return self._api_json("GET", f"actions/jobs/{int(job_id)}")

    def actions_run_jobs(self, run_id, attempt):
        """Every job of one attempt of a run; [] when GitHub's list is incomplete."""
        data = self._api_json(
            "GET", f"actions/runs/{int(run_id)}/attempts/{int(attempt)}/jobs?per_page=100")
        rows = data.get("jobs", [])
        return rows if data.get("total_count") == len(rows) else []

    def check_run_annotations(self, check_run_id):
        """Annotations of a check run (an Actions job's check run has the job's id)."""
        return self._api_json(
            "GET", f"check-runs/{int(check_run_id)}/annotations?per_page=100")

    def repo_is_private(self):
        """False only when GitHub says the repo is public; None when it says nothing."""
        return self.default_branch_settings().get("private")

    def actions_run(self, run_id):
        return self._api_json("GET", f"actions/runs/{int(run_id)}")

    def workflow_exists(self, workflow):
        try:
            self._api_json("GET", "actions/workflows/" + quote(workflow, safe=""))
            return True
        except GHError as exc:
            if re.search(r"\b404\b", str(exc)):
                return False
            raise

    def project_workflow_policy(self, base):
        import base64
        import tomllib
        from . import config
        try:
            data = self._api_json("GET", "contents/.mahler/project.toml?ref=" + quote(base, safe=""))
        except GHError as exc:
            if re.search(r"\b404\b", str(exc)):
                return []
            raise
        if data.get("encoding") != "base64" or not isinstance(data.get("content"), str):
            raise GHError("invalid project policy response")
        try:
            raw = base64.b64decode("".join(data["content"].split()), validate=True)
            if len(raw) > 100_000:
                raise ValueError("project policy too large")
            return config.validate_workflow_names(tomllib.loads(raw.decode("utf-8")).get(
                "allowed_workflows", []))
        except (ValueError, UnicodeError) as exc:
            raise GHError(f"invalid project workflow policy: {type(exc).__name__}") from None

    def dispatch_workflow(self, workflow, ref, inputs):
        self._api_json("POST", "actions/workflows/" + quote(workflow, safe="") + "/dispatches",
                       {"ref": ref, "inputs": inputs})

    def rerun_failed_jobs(self, run_id):
        self._api_json("POST", f"actions/runs/{int(run_id)}/rerun-failed-jobs")

    def failed_job_logs(self, run_id):
        """Failed Actions job output for identifying conductor-remediable PR-body checks."""
        return self._gh("run", "view", str(int(run_id)), "-R", self.repo, "--log-failed")

    def rerun_run(self, run_id):
        """Re-run a whole workflow run (a cancelled one, mahler#1530)."""
        self._api_json("POST", f"actions/runs/{int(run_id)}/rerun")

    def workflow_runs_for_commit(self, sha):
        """All attempts' current run state, using this project's credentials."""
        rows = []
        for page in range(1, 11):
            data = self._api_json(
                "GET", "actions/runs?head_sha=" + quote(sha, safe="")
                + f"&per_page=100&page={page}")
            batch = data["workflow_runs"]
            rows.extend(batch)
            if len(rows) >= data["total_count"]:
                return rows
            if not batch:
                break
        raise GHError("incomplete workflow run lookup")

    def workflow_runs_for_branch(self, branch, event="push", per_page=100):
        """One page of workflow runs for a branch (first page only)."""
        data = self._api_json(
            "GET",
            "actions/runs?branch=" + quote(branch, safe="")
            + "&event=" + quote(event, safe="")
            + "&per_page=" + str(per_page),
        )
        return data["workflow_runs"]

    def ci_retry_runs(self, head, base, *, reported=False):
        """Select exact-head failures for the bounded retry, without a base baseline."""
        def runs(sha):
            data = self._api_json("GET", "actions/runs?head_sha=" + quote(sha, safe="") + "&per_page=100")
            rows = data.get("workflow_runs", [])
            if data.get("total_count") != len(rows):
                return []
            return [r for r in rows if r.get("head_sha") == sha]

        if not head or not base:
            return []
        head_runs = runs(head)
        failed = [r for r in head_runs if r.get("status") == "completed"
                  and r.get("conclusion") in {"failure", "timed_out"}]
        selected = []
        for run in failed:
            # A workflow may run more than once on one SHA (push and PR events,
            # for example). The failed-jobs endpoint targets a run ID, not a
            # workflow or job name; those names need not be unique. Only an
            # ambiguous run identity prevents this bounded retry.
            if (not run.get("id") or not run.get("run_attempt")
                    or sum(r.get("id") == run["id"] for r in head_runs) != 1):
                continue
            failed_jobs = [j for j in self.actions_run_jobs(run["id"], run["run_attempt"])
                           if j.get("conclusion") in {"failure", "timed_out"}]
            if not failed_jobs:
                continue
            selected.append({"id": run["id"], "attempt": run["run_attempt"]})
        return selected

    def exact_preview(self, sha, environment, *, timeout=5, return_reason=False):
        """Two bounded lookups; incomplete/ambiguous observations never prove live.

        Explicit prod/production targets are supported (#1287, owner #1604),
        regardless of Vercel's production_environment flag. Other environments
        require that flag to be exactly False; Production is never a fallback.
        Do not filter the first lookup by SHA: that hides a newer deployment.
        """
        from urllib.parse import urlencode, urlsplit

        def result(url=None, reason=""):
            return (url, reason) if return_reason else url

        if not re.fullmatch(r"[0-9a-f]{40}", sha) or not environment:
            return result(reason="invalid merge SHA or environment")
        production = environment.strip().casefold() in ("prod", "production")
        query = urlencode({"environment": environment, "per_page": 100})
        try:
            deployments = json.loads(self._gh(
                "api", "--method", "GET", f"repos/{self.repo}/deployments?{query}", timeout=timeout))
        except Exception as exc:
            return result(reason=classify_deployment_lookup_error(exc))
        if not isinstance(deployments, list) or not deployments:
            return result(reason="no deployments found for environment")
        if any(not isinstance(d, dict) or type(d.get("id")) is not int
               or d.get("environment") != environment for d in deployments):
            return result(reason="malformed deployments or environment mismatch")
        matches = [d for d in deployments if d.get("sha") == sha]
        if len(matches) != 1:
            return result(reason="merge SHA not found" if not matches else "multiple deployments for merge SHA")
        deployment = matches[0]
        if deployment["id"] != max(d["id"] for d in deployments):
            return result(reason="deployment is not newest")
        if not production and deployment.get("production_environment") is not False:
            return result(reason="non-production deployment requires production_environment=false")
        repository_url = f"https://api.github.com/repos/{self.repo}"
        if deployment.get("repository_url", repository_url) != repository_url:
            return result(reason="deployment repository mismatch")
        try:
            statuses = json.loads(self._gh(
                "api", "--method", "GET",
                f"repos/{self.repo}/deployments/{deployment['id']}/statuses?per_page=100",
                timeout=timeout))
        except Exception as exc:
            return result(reason=classify_deployment_lookup_error(exc))
        if not isinstance(statuses, list) or not statuses:
            return result(reason="no deployment statuses found")
        if any(not isinstance(s, dict) or type(s.get("id")) is not int for s in statuses):
            return result(reason="malformed deployment statuses")
        latest_id = max(s["id"] for s in statuses)
        latest = [s for s in statuses if s["id"] == latest_id]
        if len(latest) != 1:
            return result(reason="ambiguous newest deployment status")
        status = latest[0]
        if status.get("state") != "success":
            state = status.get("state")
            # Only known states are safe diagnostics; never persist provider payloads.
            state = state if state in ("pending", "queued", "in_progress", "failure", "error", "inactive") else "unknown"
            return result(reason=f"latest deployment status is {state}")
        if status.get("environment", environment) != environment:
            return result(reason="deployment status environment mismatch")
        url = status.get("environment_url") or ""
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment
                or any(ord(c) <= 32 for c in url) or "\\" in url or "@" in parsed.netloc):
            return result(reason="invalid deployment URL")
        return result(url)

    def screenshot_preview(self, sha, environment):
        """Bounded exact-head preview discovery; never infer a production target."""
        from urllib.parse import urlencode, urlsplit

        if not environment or environment.casefold() == "production":
            return None
        query = urlencode({"sha": sha, "environment": environment, "per_page": 20})
        deployments = json.loads(self._gh(
            "api", "--method", "GET", f"repos/{self.repo}/deployments?{query}"))
        for deployment in sorted(deployments[:20], key=lambda d: d["id"], reverse=True):
            if (deployment.get("sha") != sha or deployment.get("environment") != environment
                    or deployment.get("production_environment") is not False):
                continue
            statuses = json.loads(self._gh(
                "api", "--method", "GET",
                f"repos/{self.repo}/deployments/{int(deployment['id'])}/statuses?per_page=1"))
            if not statuses or statuses[0].get("state") != "success":
                continue
            status = statuses[0]
            if status.get("environment", environment) != environment:
                continue
            url = status.get("environment_url") or ""
            parsed = urlsplit(url)
            if (parsed.scheme == "https" and parsed.hostname and not parsed.username
                    and not parsed.password and not any(c.isspace() for c in url)
                    and "\\" not in url and "@" not in parsed.netloc):
                return url
        return None

    def _api_json(self, method, path, payload=None):
        args = ["api", "--method", method, f"repos/{self.repo}/{path}"]
        if payload is not None:
            args += ["--input", "-"]
        out = self._gh(*args, input=json.dumps(payload) if payload is not None else None)
        return json.loads(out) if out.strip() else {}

    def publish_artifacts(self, branch, directory, files, message):
        """Commit `files` ({path: bytes}) under `directory` on the artifact `branch`.

        Git Database API only: blobs, tree, commit, then a non-force ref update.
        A missing branch becomes an orphan root holding only these files. Never
        touches any other ref. Returns the commit SHA. A published directory is
        reused rather than rewritten. Ref races raise GHError (advisory).
        """
        import base64

        if branch in ("main", "master") or not re.fullmatch(r"[A-Za-z0-9._-]+", branch or ""):
            raise GHError("artifacts: unsafe branch")
        ref = f"git/ref/heads/{quote(branch)}"
        try:
            parent = self._api_json("GET", ref)["object"]["sha"]
        except GHError as e:
            if "404" not in str(e) and "Not Found" not in str(e):
                raise
            parent = None
        base_tree = None
        if parent:
            commit = self._api_json("GET", f"git/commits/{parent}")
            base_tree = commit["tree"]["sha"]
            listing = self._api_json("GET", f"git/trees/{base_tree}?recursive=1")
            if any(t.get("path", "").startswith(directory + "/") for t in listing.get("tree", [])):
                return parent
        entries = []
        for name, data in files.items():
            blob = self._api_json("POST", "git/blobs", {
                "content": base64.b64encode(data).decode("ascii"), "encoding": "base64"})
            entries.append({"path": f"{directory}/{name}", "mode": "100644",
                            "type": "blob", "sha": blob["sha"]})
        tree = self._api_json("POST", "git/trees", {
            **({"base_tree": base_tree} if base_tree else {}), "tree": entries})
        commit = self._api_json("POST", "git/commits", {
            "message": message, "tree": tree["sha"], "parents": [parent] if parent else []})
        if parent:
            self._api_json("PATCH", f"git/refs/heads/{quote(branch)}",
                           {"sha": commit["sha"], "force": False})
        else:
            self._api_json("POST", "git/refs",
                           {"ref": f"refs/heads/{branch}", "sha": commit["sha"]})
        return commit["sha"]

    def artifact_url(self, commit, path):
        return f"https://github.com/{self.repo}/blob/{commit}/{quote(path)}"

    def find_comment(self, number, marker):
        """Id of the newest trusted author's agent comment containing `marker`, or None."""
        failures = {}
        for c in reversed(self.issue_comments(number)):
            body = c.get("body") or ""
            if (marker in body and body.startswith(AGENT_MARK)
                    and self._marker_author_trusted((c.get("author") or {}).get("login"),
                                                    c.get("authorAssociation"), failures)):
                return c["id"]
        self._raise_if_unsettled(failures)
        return None

    def comment_create(self, number, body):
        return self._api_json("POST", f"issues/{int(number)}/comments", {"body": body})["id"]

    def comment_edit(self, comment_id, body):
        self._api_json("PATCH", f"issues/comments/{int(comment_id)}", {"body": body})

    def pr_edit_body(self, number, body):
        self._gh("pr", "edit", str(number), "-R", self.repo, "--body-file", "-", input=body)

    def open_prs(self, limit=50):
        """Open PRs, for the unowned-PR check (mahler#407)."""
        return json.loads(self._gh("pr", "list", "-R", self.repo, "--state", "open",
                                   "--limit", str(limit), "--json",
                                   "number,title,body,url,labels,headRefName,createdAt,isDraft,author"))

    def dependency_pr_view(self, number):
        """Bot identity, complete update description, files and exact merge gates."""
        return json.loads(self._gh("pr", "view", str(number), "-R", self.repo, "--json",
            "number,url,title,body,author,isCrossRepository,isDraft,state,headRefName,"
            "headRefOid,baseRefName,mergeable,mergeStateStatus,statusCheckRollup,mergedAt,files"))

    def pr_merge_info(self, number):
        return json.loads(self._gh("pr", "view", str(number), "-R", self.repo, "--json",
                                   "state,mergeCommit,title,baseRefName,mergedAt"))

    def pr_for_commit(self, sha):
        """Find the pull request that merged a commit SHA."""
        try:
            out = self._gh("api", f"repos/{self.repo}/commits/{sha}/pulls")
            prs = json.loads(out or "[]")
            for pr in prs:
                if pr.get("merged_at"):
                    return pr.get("number")
            if prs and prs[0].get("number"):
                return prs[0]["number"]
        except (GHError, json.JSONDecodeError, KeyError, IndexError):
            pass
        return None

    def base_in_head(self, path, base, head):
        """Fetch exact objects without changing working files; prove ancestry.

        False is proven drift. Any failed/indeterminate operation raises GHError.
        Fetch the target last, with an explicit refspec independent of fetch config.
        """
        if not isinstance(head, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", head):
            raise GHError("freshness: missing or invalid PR head SHA")
        if not isinstance(base, str) or not base:
            raise GHError("freshness: missing PR target branch")
        self._git(path, "check-ref-format", f"refs/heads/{base}")
        self._git(path, "fetch", "--quiet", "--no-tags", "origin", head)
        self._git(path, "fetch", "--quiet", "--no-tags", "origin",
                  f"+refs/heads/{base}:refs/remotes/origin/{base}")
        tip = self._git(path, "rev-parse", "--verify", f"refs/remotes/origin/{base}^{{commit}}")
        # Shallow history cannot prove a negative ancestry result.
        if self._git(path, "rev-parse", "--is-shallow-repository") != "false":
            raise GHError("freshness: use a complete checkout to prove base ancestry")
        try:
            result = subprocess.run(
                ["git", "-C", path, "merge-base", "--is-ancestor", tip, head],
                capture_output=True, text=True, timeout=90, env=self._git_env())
        except (subprocess.SubprocessError, OSError) as e:
            raise GHError("freshness: ancestry check failed") from None
        if result.returncode not in (0, 1):
            raise GHError("freshness: ancestry check failed: " +
                          redact.redact(result.stderr.strip())[:400])
        return result.returncode == 0

    def dependency_files(self, path, base, head):
        """Return changed dependency-file snapshots from the fetched PR base/head."""
        from .dependency_vetting import relevant_path

        if not isinstance(head, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", head):
            raise GHError("dependency vetting: missing or invalid PR head SHA")
        if not isinstance(base, str) or not base:
            raise GHError("dependency vetting: missing PR target branch")
        self._git(path, "check-ref-format", f"refs/heads/{base}")
        self._git(path, "fetch", "--quiet", "--no-tags", "origin", head)
        self._git(path, "fetch", "--quiet", "--no-tags", "origin",
                  f"+refs/heads/{base}:refs/remotes/origin/{base}")
        target = self._git(path, "rev-parse", "--verify",
                           f"refs/remotes/origin/{base}^{{commit}}")
        self._git(path, "rev-parse", "--verify", f"{head}^{{commit}}")
        names = self._git(path, "diff", "--name-only", "-z", target, head).split("\0")
        if not any(relevant_path(name) for name in names if name):
            return {}, {}

        def snapshot(revision):
            tree_paths = self._git(path, "ls-tree", "-r", "--name-only", "-z",
                                   revision).split("\0")
            result = {}
            for name in tree_paths:
                if name and relevant_path(name):
                    if name.rsplit("/", 1)[-1] == "gradle-wrapper.jar":
                        try:
                            blob = _git_blob_bytes(path, f"{revision}:{name}", self._git_env())
                        except GHError:
                            raise GHError(f"dependency vetting: cannot read {name}") from None
                        result[name] = "sha256:" + hashlib.sha256(blob).hexdigest()
                        continue
                    try:
                        result[name] = self._git(path, "show", f"{revision}:{name}")
                    except GHError:
                        raise GHError(f"dependency vetting: cannot read {name}") from None
            return result

        return snapshot(target), snapshot(head)

    def update_reviewed_branch(self, path, branch, base, head, authorize, *, before_push=None):
        """Merge current target into the reviewed head in an isolated checkout.

        Return (new SHA, unchanged normalized patch), or None for a proven conflict.
        Errors never change the source checkout or discard the remote branch.
        """
        if not re.fullmatch(r"[0-9a-fA-F]{40}", head or ""):
            raise GHError("update: invalid reviewed head")
        if not branch or not base or branch == base:
            raise GHError("update: missing or unsafe PR branches")
        for ref in (branch, base):
            self._git(path, "check-ref-format", f"refs/heads/{ref}")
        remote = self._git(path, "remote", "get-url", "origin")
        with tempfile.TemporaryDirectory(prefix="mahler-pr-update-") as wt:
            self._git(wt, "init", "--quiet")
            self._git(wt, "remote", "add", "origin", remote)
            for ref in (branch, base):
                self._git(wt, "fetch", "--quiet", "--no-tags", "origin",
                          f"refs/heads/{ref}:refs/remotes/origin/{ref}")
            actual = self._git(wt, "rev-parse", f"refs/remotes/origin/{branch}")
            if actual != head:
                raise GHError("update: PR head changed")
            target = self._git(wt, "rev-parse", f"refs/remotes/origin/{base}")
            old_base = self._git(wt, "merge-base", head, target)
            self._git(wt, "checkout", "--quiet", "--detach", head)
            try:
                self._git(wt, "-c", "user.name=Mahler", "-c", "user.email=mahler@localhost",
                          "-c", "commit.gpgSign=false", "merge", "--no-edit", "--no-verify", target)
            except GHError:
                if self._git(wt, "ls-files", "--unmerged"):
                    return None
                raise
            updated = self._git(wt, "rev-parse", "HEAD")
            def patch(parent, tip):
                return _normalize_diff(_git_bytes(
                    wt, "diff", "--no-color", "--no-ext-diff", "--no-textconv",
                    "--binary", "--full-index", parent, tip, "--", env=self._git_env()))
            unchanged = patch(old_base, head) == patch(target, updated)
            if before_push is not None:
                before_push(updated, unchanged)
            if not authorize():
                raise GHError("update: PR or lease changed before push")
            self._git(wt, "push", "--quiet",
                      f"--force-with-lease=refs/heads/{branch}:{head}",
                      "origin", f"{updated}:refs/heads/{branch}")
            return updated, unchanged

    def source_line(self, path, sha, file, line):
        """The text of `file` line `line` at commit `sha`, or None if it can't
        be read (unknown object, missing file, line out of range)."""
        try:
            self._git(path, "fetch", "--quiet", "--no-tags", "origin", sha)
        except GHError:
            pass                      # the object may already be local
        try:
            text = self._git(path, "show", f"{sha}:{file}")
        except GHError:
            return None
        lines = text.splitlines()
        return lines[line - 1] if 0 < line <= len(lines) else None

    def pr_merge(self, number, head):
        if not isinstance(head, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", head):
            raise GHError("merge: missing or invalid PR head SHA")
        self._gh("pr", "merge", str(number), "-R", self.repo, "--squash", "--delete-branch",
                 "--match-head-commit", head)

    def failed_run_log(self, branch, tail=150):
        """The latest failed CI run on a branch: (run id, tail of its failing
        log) — (None, '') when no failed run is there. This is what a fix
        run's prompt diagnoses from (DESIGN D18, mahler#18)."""
        out = self._gh("run", "list", "-R", self.repo, "--branch", branch, "--status", "failure",
                       "--limit", "1", "--json", "databaseId")
        runs = json.loads(out or "[]")
        if not runs:
            return None, ""
        run_id = runs[0]["databaseId"]
        log = self._gh("run", "view", str(run_id), "-R", self.repo, "--log-failed", timeout=90)
        return run_id, "\n".join(log.splitlines()[-tail:])

    def diff_files(self, path, old_head, new_head):
        """Names of files touched between old_head and new_head."""
        try:
            out = self._git(path, "diff", "--name-only", f"{old_head}..{new_head}")
            return [f.strip() for f in out.splitlines() if f.strip()]
        except Exception:
            try:
                self._git(path, "fetch", "--quiet", "--no-tags", "origin", old_head)
                out = self._git(path, "diff", "--name-only", f"{old_head}..{new_head}")
                return [f.strip() for f in out.splitlines() if f.strip()]
            except Exception:
                return []

    def pr_ci_toolchain_files(self, number):
        """Changed PR paths that can alter CI or its toolchain."""
        out = self._gh("pr", "diff", str(number), "-R", self.repo, "--name-only")
        paths = []
        for path in out.splitlines():
            path = path.strip()
            if not path:
                continue
            normalized = path.removeprefix("./")
            name = normalized.rsplit("/", 1)[-1].lower()
            lockfile = ("lockfile" in name or name.endswith((".lock", ".lockb")) or
                        "-lock." in name)
            if (normalized.startswith(".github/workflows/") or
                    name in _CI_TOOLCHAIN_FILES or lockfile):
                paths.append(path)
        return paths

    def close_issue(self, number, comment=None):
        """Close an issue, optionally with a comment."""
        args = ["issue", "close", str(number), "-R", self.repo]
        if comment:
            args += ["--comment", comment]
        self._gh(*args)

    def pr_close(self, number, comment):
        """Close a pull request with a conductor-marked comment."""
        body = comment if comment.startswith(AGENT_MARK) else AGENT_NOTE + "\n" + comment
        self._gh("pr", "close", str(number), "-R", self.repo, "--comment", body)

    def delete_branch(self, branch):
        """Delete a remote branch; an already-missing one counts as deleted."""
        try:
            self._gh("api", "-X", "DELETE", f"repos/{self.repo}/git/refs/heads/{branch}")
        except GHError as e:
            if "reference does not exist" not in str(e).lower() and "not found" not in str(e).lower():
                raise

    def reopen_issue(self, number):
        self._gh("issue", "reopen", str(number), "-R", self.repo)

    def set_priority_label(self, number, priority, current_labels):
        want = f"p{priority}"
        args = ["issue", "edit", str(number), "-R", self.repo]
        for l in current_labels:
            if l in ("p1", "p2", "p3") and l != want:
                args += ["--remove-label", l]
        if want not in current_labels:
            args += ["--add-label", want]
        if len(args) > 5:
            self._gh(*args)

    def branch_sha(self, branch):
        """The current remote commit SHA of `branch`."""
        out = self._gh("api", f"repos/{self.repo}/commits/{branch}")
        data = json.loads(out)
        return data["sha"]

    def base_checks(self, branch):
        """Check runs and commit statuses on `branch`'s head, as rollup-style dicts."""
        sha = self.branch_sha(branch)
        runs = json.loads(self._gh("api", f"repos/{self.repo}/commits/{sha}/check-runs?per_page=100"))
        status = json.loads(self._gh("api", f"repos/{self.repo}/commits/{sha}/status"))
        rollup = [{"name": r.get("name"), "status": (r.get("status") or "").upper(),
                   "conclusion": (r.get("conclusion") or "").upper(),
                   "detailsUrl": r.get("details_url") or r.get("html_url") or "",
                   "startedAt": r.get("started_at"), "completedAt": r.get("completed_at")}
                  for r in runs.get("check_runs", [])]
        rollup += [{"context": c.get("context"), "state": (c.get("state") or "").upper()}
                   for c in status.get("statuses", [])]
        return rollup

    def failed_step(self, details_url):
        """Name of the first failed step of the Actions job behind a check's
        detailsUrl, or None when it isn't an Actions job or no step failed."""
        m = _JOB_URL.search(details_url or "")
        if not m:
            return None
        job = self.actions_job(m[1])
        for step in job.get("steps") or []:
            if (step.get("conclusion") or "").lower() in _BAD_STEPS:
                return step.get("name") or None
        return None

    def get_release(self, tag):
        """Information about a GitHub release for `tag`, or None if not found."""
        try:
            out = self._gh("release", "view", tag, "-R", self.repo,
                           "--json", "tagName,targetCommitish,body,url")
            return json.loads(out)
        except GHError as e:
            msg = str(e).lower()
            if "release not found" in msg or "not found" in msg or "404" in msg:
                return None
            raise

    def latest_release(self):
        """Latest published GitHub release with its tag resolved to a commit SHA."""
        try:
            out = self._gh("release", "view", "-R", self.repo,
                           "--json", "tagName,targetCommitish,body,url,publishedAt")
        except GHError as e:
            msg = str(e).lower()
            if "release not found" in msg or "no releases" in msg or "not found" in msg or "404" in msg:
                return None
            raise
        release = json.loads(out)
        tag = release.get("tagName")
        if not tag:
            return None
        release["checkpointSha"] = self.get_tag_sha(tag)
        return release

    def get_tag_sha(self, tag):
        """The commit SHA pointed to by git tag, or None if tag does not exist."""
        try:
            out = self._gh("api", f"repos/{self.repo}/git/ref/tags/{tag}")
            data = json.loads(out)
            obj = data.get("object", {})
            if obj.get("type") == "commit":
                return obj.get("sha")
            elif obj.get("type") == "tag":
                tag_obj = json.loads(self._gh("api", f"repos/{self.repo}/git/tags/{obj.get('sha')}"))
                return tag_obj.get("object", {}).get("sha")
            return obj.get("sha")
        except GHError as e:
            msg = str(e).lower()
            if "not found" in msg or "404" in msg:
                return None
            raise

    def release_create(self, tag, target, title, notes):
        """Create a GitHub release and git tag pointing to `target`.
        Returns the release URL."""
        out = self._gh("release", "create", tag, "-R", self.repo,
                       "--target", target, "--title", title,
                       "--notes-file", "-", input=notes)
        url = out.strip()
        if not url.startswith("http"):
            rel = self.get_release(tag)
            if rel and rel.get("url"):
                url = rel["url"]
            else:
                url = f"https://github.com/{self.repo}/releases/tag/{tag}"
        return url


def label_names(issue):
    return [l["name"] if isinstance(l, dict) else l for l in issue.get("labels", [])]


def trusted_actor(login, association, trusted_logins=()):
    """Whether GitHub attribution or an explicitly trusted login admits an actor."""
    if isinstance(association, str) and association.upper() in TRUSTED_ASSOCIATIONS:
        return True
    if not isinstance(login, str) or not login.strip():
        return False
    login = login.casefold()
    return any(isinstance(trusted, str) and trusted.strip()
               and login == trusted.casefold() for trusted in trusted_logins)


_ISSUE_URL_REPO = re.compile(r"^https?://[^/]+/([^/]+/[^/]+)/(?:issues|pull)/\d+(?:[/?#]|$)")


def _relationship_refs(relationship, repo):
    """Normalize gh's ``{nodes: [{number: N, url: ...}]}`` relationship shape.

    A node in ``repo`` stays an int; one in another repository becomes the same
    ``{"repo", "number"}`` object ``depends_of`` emits, so it can't be mistaken
    for a local issue. gh exports no repository field today, only the URL."""
    refs = []
    for node in (relationship or {}).get("nodes", []):
        number = node.get("number") if isinstance(node, dict) else None
        if not isinstance(number, int) or isinstance(number, bool):
            continue
        owner = (node.get("repository") or {}).get("nameWithOwner")
        if not owner:
            match = _ISSUE_URL_REPO.match(node.get("url") or "")
            owner = match[1] if match else repo
        ref = number if owner.casefold() == repo.casefold() else {"repo": owner, "number": number}
        if ref not in refs:
            refs.append(ref)
    return refs


def priority_of(labels):
    for p in ("p1", "p2", "p3"):
        if p in labels:
            return int(p[1])
    return 2


def pin_of(labels):
    for l in labels:
        if l.startswith("platform:"):
            return l.split(":", 1)[1]
    return None


def depends_of(body):
    """Keep local issue numbers as ints; qualified refs are JSON-safe objects."""
    deps = []
    for m in DEPENDS_RE.finditer(body or ""):
        for ref in re.finditer(
                r"(?<![\w./#-])(?P<repo>[\w.-]+(?:/[\w.-]+)?)?"
                r"#(?P<number>\d+)(?!\w)", m.group(1)):
            number = int(ref["number"])
            deps.append({"repo": ref["repo"], "number": number}
                        if ref["repo"] else number)
    return deps


def dependency_target(dep, project, projects):
    """Resolve only against enabled config, never guess a qualified ref's owner."""
    if isinstance(dep, int):
        return project, dep
    repo = dep["repo"].casefold()
    matches = [p["name"] for p in projects if p.get("enabled") and
               (p["repo"].casefold() == repo if "/" in repo else
                repo in (p["name"].casefold(),
                         p["repo"].rsplit("/", 1)[-1].casefold()))]
    return (matches[0], dep["number"]) if len(matches) == 1 else None


def referenced_items(body, project, projects):
    """Resolve whole-token repository issue references to other managed projects."""
    targets = []
    for ref in re.finditer(r"(?<![\w./#-])(?P<repo>[\w.-]+(?:/[\w.-]+)?)"
                           r"#(?P<number>\d+)(?!\w)", body or ""):
        target = dependency_target({"repo": ref["repo"], "number": int(ref["number"])},
                                   project, projects)
        if target and target[0] != project and target not in targets:
            targets.append(target)
    return targets


def dependency_ref(dep, project):
    """Human-readable hold diagnostics, preserving the authored qualifier."""
    return (f"{project}#{dep}" if isinstance(dep, int) else
            f"{dep['repo']}#{dep['number']}")


def close_words(reason):
    """A close reason as prose, to follow "closed as": "not planned", "duplicate"."""
    return reason.replace("_", " ")


def part_of(body):
    """Parent issue number if body has 'Part of #N' (case-insensitive), or None."""
    m = PART_OF_RE.search(body or "")
    return int(m.group(1)) if m else None


def files_of(body):
    """The planned file list from the issue's `## Plan` section (mahler#210):
    a `Files:` line naming paths inline, comma-separated, or a bullet list
    under a bare `Files:` line — whichever the sort agent wrote. [] if the
    section or line is missing, so an old-shaped or hand-written body just
    never blocks anything on file overlap."""
    section = PLAN_SECTION_RE.search(body or "")
    if not section:
        return []
    label = FILES_LABEL_RE.search(section.group(1))
    if not label:
        return []
    inline = label.group(1).strip()
    if inline:
        lines = section.group(1)[label.end():].splitlines()
        if lines:
            lines = lines[1:]
        consumed = 0
        for line in lines:
            line = line.strip()
            if not line:
                break
            if not inline.endswith(","):
                break
            inline += " " + line
            consumed += 1
            if consumed >= 10:
                break
        raw = inline.split(",")
    else:
        raw = []
        for line in section.group(1)[label.end():].splitlines():
            if not line.strip():
                if raw:
                    break
                continue
            bullet = FILE_BULLET_RE.match(line)
            if not bullet:
                break
            raw.append(bullet.group(1))
    files = []
    for tok in raw:
        tok = tok.strip().strip("\"'*")
        if "`" in tok:
            # A path may have a trailing explanation, but prose mentioning a
            # path is not a file declaration (mahler#230).
            quoted = re.match(r"^`([^`]+)`", tok)
            if not quoted:
                continue
            tok = quoted.group(1)
        if (tok and tok.lower() not in ("none", "n/a")
                and not any(c.isspace() for c in tok)
                and "`" not in tok and ("/" in tok or "." in tok)):
            files.append(tok)
    return files


def has_sections(body, *headings):
    """True when the body contains every requested markdown heading."""
    wanted = {re.sub(r"^#{1,6}\s*", "", heading).strip().lower()
              for heading in headings}
    found = set()
    for line in (body or "").splitlines():
        match = re.match(r"^#{1,6}\s+(.+?)\s*$", line, re.IGNORECASE)
        if match:
            found.add(match.group(1).strip().lower())
    return found.issuperset(wanted)



COMMAND_RE = re.compile(r"^\s*/mahler\s+(go|park|platform|stop)\b\s*(\S*)", re.IGNORECASE | re.MULTILINE)


def parse_command(body):
    """`/mahler go` · `/mahler park` · `/mahler platform agy-gemini` — or None."""
    m = COMMAND_RE.search(body or "")
    if not m:
        return None
    return m.group(1).lower(), (m.group(2) or None)


# ---------- PR bodies and CI states (DESIGN D18) ----------

def needs_human_of(body):
    """The issue's 'Needs a human to check' section, verbatim (or empty)."""
    body = (body or "")
    if body.endswith(HELP_FOOTER):
        body = body[:-len(HELP_FOOTER)]
    out, grab = [], False
    for line in body.splitlines():
        h = re.match(r"^(#{1,6})\s+(.*?)\s*$", line)
        if h:
            grab = h.group(2).strip().lower() == "needs a human to check"
            continue
        if grab:
            out.append(line)
    
    text = "\n".join(out).strip()
    cmp_text = re.sub(r"^[-*]\s*", "", text).strip().lower()
    if cmp_text in ("nothing", "nothing.", "nothing to check", "none", "n/a"):
        return ""
    if cmp_text.startswith("nothing known yet"):
        return ""
        
    return text


def pr_body(number, summary, needs="", unconfirmed=False, manual_steps=None):
    """The PR body the conductor opens with: `Fixes #N`, the agent's one-line
    summary, and the issue's 'Needs a human to check' list."""
    lines = [AGENT_NOTE, f"Fixes #{number}", "", summary or "", ""]
    if unconfirmed:
        lines += ["> **Note:** The agent did not end with a STATUS line confirming "
                  "it had finished.  This PR was opened because the branch has commits "
                  "ahead of base and the project's verify passed.", ""]
    if needs:
        lines += ["## Needs a human to check", needs, ""]
    if manual_steps is not None:
        lines += ["## Manual steps for the owner", manual_steps, ""]
    
    body = "\n".join(lines)
    if not body.endswith(HELP_FOOTER):
        body += HELP_FOOTER
    return body


def merge_pr_body(body, addition):
    """Merge run-supplied Markdown sections into a conductor-owned PR body."""
    body = (body or "").strip()
    addition = (addition or "").strip()
    if not addition:
        return body
    if body.endswith(HELP_FOOTER):
        body = body[:-len(HELP_FOOTER)].rstrip()
    if body.startswith(AGENT_NOTE):
        content = body[len(AGENT_NOTE):].lstrip()
    else:
        content = body
    addition = addition.replace(AGENT_NOTE, "").replace(HELP_FOOTER, "").strip()

    existing = content.splitlines()
    for match in re.finditer(r"^(#{1,6})\s+(.+?)\s*#*\s*$", addition, re.MULTILINE):
        heading, title = match.group(1), match.group(2).strip().casefold()
        start = next((i for i, line in enumerate(existing)
                      if (found := re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line))
                      and found.group(1) == heading
                      and found.group(2).strip().casefold() == title), None)
        if start is not None:
            end = start + 1
            while end < len(existing):
                found = re.match(r"^(#{1,6})\s+", existing[end])
                if found and len(found.group(1)) <= len(heading):
                    break
                end += 1
            del existing[start:end]

    content = "\n".join(existing).rstrip()
    if content:
        content += "\n\n"
    merged = f"{AGENT_NOTE}\n{content}{addition}"
    return merged.rstrip() + HELP_FOOTER


def pr_body_missing_section(log):
    """Required PR-body heading named by a CI diagnostic, or None."""
    text = log or ""
    if not re.search(r"\b(?:missing|without|must|requires?|explain)\b", text, re.I):
        return None
    if not re.search(r"\bPR body\b", text, re.I):
        return None
    error_lines = [
        line for line in text.splitlines()
        if "##[error]" in line.lower()
        and not re.search(
            r"##\[error\]\s*Process completed with exit code \d+\.?\s*$",
            line, re.I)
    ]
    if any(not re.search(
            r"(?:existing tests changed without an explanation|"
            r"(?:missing|must include|required).{0,100}(?:section|pr body))",
            line, re.I) for line in error_lines):
        return None
    match = re.search(
        r"\b(?:under|include)\s+['\"“]([^'\"”\n]{1,160})['\"”]\s+in the PR body",
        text, re.I)
    return match.group(1).strip() if match else None


def pr_summary_of(body):
    """The agent summary out of a PR body the conductor wrote."""
    body = (body or "")
    if body.endswith(HELP_FOOTER):
        body = body[:-len(HELP_FOOTER)]
    m = re.search(r"^Fixes #\d+\s*$", body, re.MULTILINE)
    if not m:
        return ""
    out = []
    for line in body[m.end():].splitlines():
        if line.startswith("#"):
            break
        if line.strip():
            out.append(line.strip())
        elif out:
            break
    return " ".join(out).strip()


_BAD_CHECKS = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "STARTUP_FAILURE", "STALE"}
_WAIT_CHECKS = {"PENDING", "QUEUED", "IN_PROGRESS", "REQUESTED", "WAITING", "EXPECTED"}
_ACTION_RUN_URL = re.compile(
    r"^https?://([^/]+)/([^/]+/[^/]+)/actions/runs/(\d+)(?:/|$)", re.IGNORECASE)


def _execution_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).timestamp()


def _effective_checks(rollup):
    """Drop superseded Actions executions only when identity and order are complete."""
    rows = list(rollup or [])
    groups = {}
    for index, check in enumerate(rows):
        execution = check.get("_mahler_execution")
        if not isinstance(execution, dict):
            continue
        name = check.get("name")
        provider = execution.get("provider")
        repository = execution.get("repository")
        workflow_id = execution.get("workflow_id")
        head_sha = execution.get("head_sha")
        run_id = execution.get("run_id")
        attempt = execution.get("run_attempt")
        created_at = execution.get("created_at")
        created_order = _execution_timestamp(created_at)
        if (not name or not isinstance(provider, str) or not provider
                or not isinstance(repository, str) or not repository
                or type(workflow_id) is not int or workflow_id <= 0
                or not isinstance(head_sha, str) or not head_sha
                or type(run_id) is not int or run_id <= 0
                or type(attempt) is not int or attempt <= 0
                or created_order is None):
            continue
        identity = (name, provider.casefold(), repository.casefold(),
                    workflow_id, head_sha)
        groups.setdefault(identity, []).append(
            (index, run_id, attempt, created_order))

    superseded = set()
    for members in groups.values():
        by_run = {}
        for index, run_id, attempt, created_order in members:
            by_run.setdefault(run_id, {}).setdefault(attempt, []).append(
                (index, created_order))
        # Duplicate rows for one execution attempt are ambiguous (for example,
        # duplicate matrix jobs with the same displayed name); keep them all.
        if any(len(attempt_rows) != 1
               for attempts in by_run.values() for attempt_rows in attempts.values()):
            continue
        latest_attempts = {}
        for run_id, attempts in by_run.items():
            attempt = max(attempts)
            latest_attempts[run_id] = attempts[attempt][0]
            for older_attempt, entries in attempts.items():
                if older_attempt != attempt:
                    superseded.update(index for index, _ in entries)
        if len(latest_attempts) < 2:
            continue
        latest_run_id = max(
            latest_attempts,
            key=lambda run_id: (latest_attempts[run_id][1], run_id))
        superseded.update(
            index for run_id, (index, _) in latest_attempts.items()
            if run_id != latest_run_id)
    return [check for index, check in enumerate(rows) if index not in superseded]


def checks_state(rollup, required=None):
    """A PR's statusCheckRollup -> green | pending | red | none.

    When `required` is provided and non-empty, evaluation is filtered to only
    those check runs or status contexts whose name or context matches `required`.
    If any required check is bad, returns "red". If any required check is waiting
    or has not reported yet, returns "pending". If all required checks succeed,
    returns "green" even if optional checks fail.

    When `required` is None or empty, falls back to evaluating all items in `rollup`.
    """
    if required:
        req_set = set(required)
        relevant = []
        matched_reqs = set()
        for c in _effective_checks(rollup):
            name = c.get("name")
            context = c.get("context")
            match = (name in req_set if name else False) or (context in req_set if context else False)
            if match:
                relevant.append(c)
                if name and name in req_set:
                    matched_reqs.add(name)
                if context and context in req_set:
                    matched_reqs.add(context)
        states = [(c.get("conclusion") or c.get("state") or c.get("status") or "").upper()
                  for c in relevant]
        if any(s in _BAD_CHECKS for s in states):
            return "red"
        if matched_reqs != req_set or any(s in _WAIT_CHECKS or s not in {"SUCCESS", "NEUTRAL", "SKIPPED"}
                                          for s in states):
            return "pending"
        return "green"

    states = [(c.get("conclusion") or c.get("state") or c.get("status") or "").upper()
              for c in _effective_checks(rollup)]
    if not states:
        return "none"                       # no CI configured: nothing to wait for
    if any(s in _BAD_CHECKS for s in states):
        return "red"
    if any(s in _WAIT_CHECKS or s not in {"SUCCESS", "NEUTRAL", "SKIPPED"}
           for s in states):
        return "pending"
    return "green"


def failing_checks(rollup, required=None):
    """Names of failed checks (only required ones when `required` is given)."""
    names = []
    for c in _effective_checks(rollup):
        name = c.get("name") or c.get("context")
        state = (c.get("conclusion") or c.get("state") or c.get("status") or "").upper()
        if name and state in _BAD_CHECKS and (not required or name in required) and name not in names:
            names.append(name)
    return names


_RUN_URL = re.compile(r"/actions/runs/(\d+)(?:/|$)")
_JOB_URL = re.compile(r"/actions/runs/\d+/job/(\d+)(?:[/?#]|$)")
_BAD_STEPS = {"failure", "timed_out", "cancelled", "startup_failure"}


def failing_check_urls(rollup, required=None):
    """{failed check name: its detailsUrl} (only required checks when given)."""
    urls = {}
    for c in _effective_checks(rollup):
        name = c.get("name") or c.get("context")
        state = (c.get("conclusion") or c.get("state") or c.get("status") or "").upper()
        if name and state in _BAD_CHECKS and (not required or name in required):
            urls.setdefault(name, c.get("detailsUrl") or c.get("targetUrl") or "")
    return urls


def cancelled_only(rollup, required=None):
    """True when CI is red only because checks were cancelled (mahler#1530).

    A cancelled check has no code cause to fix, so the conductor reruns it
    instead of starting a fix run. Any other bad conclusion (failure,
    timeout, startup failure, ...) among the relevant checks means False.
    """
    if checks_state(rollup, required=required) != "red":
        return False
    bad = []
    for c in _effective_checks(rollup):
        name, context = c.get("name"), c.get("context")
        if required and not ((name and name in required) or (context and context in required)):
            continue
        state = (c.get("conclusion") or c.get("state") or c.get("status") or "").upper()
        if state in _BAD_CHECKS:
            bad.append(state)
    return bool(bad) and all(s == "CANCELLED" for s in bad)


def cancelled_run_ids(rollup, required=None):
    """Actions run ids behind the relevant cancelled checks, in rollup order,
    or None when any cancelled check is not an Actions run (nothing to rerun)."""
    ids = []
    for c in _effective_checks(rollup):
        name, context = c.get("name"), c.get("context")
        if required and not ((name and name in required) or (context and context in required)):
            continue
        state = (c.get("conclusion") or c.get("state") or c.get("status") or "").upper()
        if state != "CANCELLED":
            continue
        m = _RUN_URL.search(c.get("detailsUrl") or "")
        if not m:
            return None
        if int(m[1]) not in ids:
            ids.append(int(m[1]))
    return ids


def non_required_failures(rollup, required=None):
    """Return a list of non-required check names/contexts that have failed."""
    if not required:
        return []
    req_set = set(required)
    failures = []
    for c in _effective_checks(rollup):
        name = c.get("name")
        context = c.get("context")
        is_req = (name in req_set if name else False) or (context in req_set if context else False)
        if not is_req:
            state = (c.get("conclusion") or c.get("state") or c.get("status") or "").upper()
            if state in _BAD_CHECKS:
                identifier = name or context or "unknown"
                if identifier not in failures:
                    failures.append(identifier)
    return failures


UAT_PASS_COMMENT = "✅ **UAT passed** (from the console)."


def evidence_logins(client, repo):
    """Logins that may complete a shipment besides trusted associations (D10).

    The repo owner, the configured account and the App's comment login. REST
    comments name an App `<slug>[bot]`, not app_login()'s `app/<slug>`; the bare
    slug is never trusted, since a human account could hold it. A failed lookup
    adds nothing (fail closed)."""
    logins = (repo.split("/", 1)[0],)
    try:
        account = client.authenticated_login()
        if isinstance(account, str):
            logins += (account,)
    except (GHError, ValueError):
        pass
    try:
        app = client.app_login()
        if isinstance(app, str) and app.startswith("app/") and app[4:]:
            logins += (f"{app[4:]}[bot]",)
    except (GHError, ValueError):
        pass
    return logins


def completion_evidence(comment, shipped_at, trusted_logins=()):
    """D10's explicit, attributable evidence grammar; ordinary prose is inert.

    Only a trusted actor's comment counts, in every form."""
    from .ledger import parse

    author = (comment.get("author") or {}).get("login")
    source = comment.get("url") or comment.get("id")
    try:
        created = parse(comment.get("createdAt"))
        merged = parse(shipped_at)
        if not created or not merged or created <= merged:
            return None
    except (ValueError, TypeError):
        return None
    if not author or not source:
        return None
    if not trusted_actor(author, comment.get("authorAssociation"), trusted_logins):
        return None
    body = (comment.get("body") or "").strip()
    if body == UAT_PASS_COMMENT:
        kind = "console"
    elif (comment.get("authorAssociation") == "OWNER"
          and re.fullmatch(r"Verified:\s*\S[^\n]*", body)):
        kind = "owner"
    elif re.fullmatch(
            r"Smoke: PASS[ \t]+(?:https?://\S+|(?:report|tag|artifact)[=:][ \t]*\S+)", body):
        kind = "smoke"
    else:
        return None
    return dict(source=str(source), author=author, created_at=comment["createdAt"],
                kind=kind, body=body)
