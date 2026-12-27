"""Platform adapters: how to launch each CLI headless, and how to read its quota.

Verified against the real CLIs on 2026-09-12 (DESIGN D8):
  * claude -p --output-format stream-json --verbose emits `rate_limit_event`
    lines carrying unifiedWindows.five_hour / seven_day utilization (0..1).
    A lean probe (haiku, no tools, no MCP, no settings) costs ~700 tokens.
    NOT --bare: bare mode skips OAuth and silently does nothing.
  * agy -p ignores its cwd unless given --add-dir; `agy -p /usage
    --output-format json` reports remaining_fraction per pool and window, for
    free. --print-timeout defaults to 5m, so runs must raise it.

Verified against the real CLI on 2026-09-13 (mahler#157):
  * `codex exec --ephemeral --dangerously-bypass-approvals-and-sandbox
    --color never --json -C <worktree> <prompt>` uses the Codex CLI's existing
    ChatGPT login and emits JSONL. Final text is an `item.completed` event whose
    item type is `agent_message`; a successful turn ends with `turn.completed`.
    The exec stream has no account-wide quota field. The zero-token app-server
    account/rateLimits/read probe supplies it separately (mahler#276).

Verified against the real CLIs on 2026-09-13 (mahler#25):
  * `copilot -p <prompt> --allow-all-tools --output-format json -C <dir>`
    (binary `copilot`, package `@github/copilot`) ran a real end-to-end
    non-interactive prompt against this machine's GitHub-Education Copilot
    license. --allow-all-tools is required for non-interactive mode. JSONL
    events: assistant text arrives as `{"type":"assistant.message","data":
    {"content": "..."}}`; the run ends with `{"type":"result","exitCode":0,
    "usage":{...}}`. That per-run event has no account-wide quota, but the
    account-wide cap turned out to be probeable a different way — see below.

  * `kilo run <message> --dir <dir> --auto --format json` (binary `kilo`,
    package `@kilocode/cli`) — flags confirmed from `--help`, but auth
    (`kilo auth login`, a browser flow only the account owner can do) wasn't
    available to verify a real successful run's JSON shape, only a failure:
    `{"type":"error","error":{"data":{"statusCode":401,...}}}`. read_log
    falls back to a generic string-walk over each event for kilo, so a run
    still surfaces its STATUS line even if the exact event schema drifts.

Verified against the real CLI on 2026-09-13, after login (mahler#29):
  * Kilo's default model needs an explicit free route — without one, every
    run fails immediately with `{"type":"error","error":{"data":
    {"statusCode":402,"message":"Add credits to continue, or switch to a
    free model"}}}` (`error_type: "usage_limit_exceeded"`, no "quota" in the
    text). `kilo/kilo-auto/free` works and auto-picks among Kilo's `:free`
    models. A real success event looks like `{"type":"text","part":
    {"type":"text","text":"..."}}` ... `{"type":"step_finish","part":
    {"type":"step-finish","reason":"stop",...}}` — matched by the generic
    string-walk (it finds "text" nested under "part") without changes.

Verified 2026-09-12 (mahler#38): unlike Cline/Kilo, Copilot's cap is real and
checkable, just not from the CLI. GitHub Copilot moved off "premium requests"
to "AI Credits" billing on 2026-06-01 (1 credit = $0.01; Pro/Education include
1500/month). `gh api /users/<login>/settings/billing/ai_credit/usage` reports
this month's consumption (`usageItems[].grossQuantity`, one row per model) —
confirmed live against this account. It needs the `user` OAuth scope on the
`gh` token (`gh auth refresh -h github.com -s user`) and only reports
consumption, not the cap, so the 1500/month figure is config
(`monthly_cap_credits`), not something the response carries. Routed as a
normal metered platform with a single "monthly" window (see router.py's
per-platform `pconf["windows"]`), re-probed at most every `stale_minutes`.
"""

import json
import math
import os
import re
import subprocess
import selectors
import tempfile
import time
import tomllib
from datetime import datetime, timezone

from . import redact

HOME = os.path.expanduser("~")

# Credit exhaustion is separate from a transient rate limit.  Keep these
# phrases ahead of QUOTA_WORDS: the latter intentionally contains "credit" and
# would otherwise turn a permanent account balance failure into a one-hour
# retry (mahler#523).
CREDIT_EXHAUSTED_WORDS = (
    "insufficient balance",
    "add credits to continue",
    "credits balance is $-",
    # Anthropic API (D41): "Your credit balance is too low to access the
    # Anthropic API". Team-plan credits are exhausted until the cycle resets.
    "credit balance is too low",
)


def is_credit_exhausted(text):
    """Whether text identifies an account with no spendable credits."""
    if not text:
        return False
    if isinstance(text, dict):
        return is_credit_exhausted(json.dumps(text))
    if isinstance(text, list):
        return is_credit_exhausted(json.dumps(text))
    lower = str(text).lower()
    return any(word in lower for word in CREDIT_EXHAUSTED_WORDS)


WORKSPACE_SPEND_LIMIT_WORDS = (
    "workspace api usage limits",
    "reached your specified workspace api usage limits",
)

_REGAIN_ACCESS_RE = re.compile(
    r"regain\s+access\s+on\s+(\d{4}-\d{2}-\d{2})\s+at\s+(\d{2}:\d{2})\s+UTC\b",
    re.IGNORECASE,
)


def is_workspace_spend_limit(text):
    """Whether text reports a workspace API spend/usage limit."""
    if not text:
        return False
    if isinstance(text, (dict, list)):
        return is_workspace_spend_limit(json.dumps(text))
    lower = str(text).lower()
    return any(word in lower for word in WORKSPACE_SPEND_LIMIT_WORDS)


def regain_access_at(text):
    """Parse 'regain access on YYYY-MM-DD at HH:MM UTC' -> UTC datetime or None."""
    if not text:
        return None
    if isinstance(text, (dict, list)):
        text = json.dumps(text)
    matches = list(_REGAIN_ACCESS_RE.finditer(str(text)))
    if not matches:
        return None
    m = matches[-1]
    try:
        dt = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M")
        return dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None

# Free-tier exhaustion doesn't always say "quota": Kilo's out-of-credits error
# (mahler#29) is "Add credits to continue" / error_type "usage_limit_exceeded".
QUOTA_WORDS = ("rate limit", "429", "quota", "credit", "usage limit",
               "usage_limit_exceeded")

# Provider overloads use the same backoff/no-attempt path as quota exhaustion.
# Only inspect error records, never ordinary assistant or tool output.
CAPACITY_ERROR_PATTERN = re.compile(
    r"\b(?:model (?:is )?at capacity|overloaded|overloaded_error|529)\b"
)

# Transient network drops and session errors that free builders can resume from (mahler#426).
NETWORK_ERRORS = (
    "network connection lost",
    "the socket connection was closed unexpectedly",
    "the operation timed out",
    "session not found",
)


def is_network_error(text):
    """Whether error text matches known transient network drops (mahler#426)."""
    if not text:
        return False
    lower = str(text).lower()
    return any(p in lower for p in NETWORK_ERRORS)


# The CLI's GitHub login is refused outright (mahler#1211): Copilot prints
# "Error: Access denied by policy settings" when the token it authenticated
# with has no Copilot seat — e.g. a GitHub App installation token. This is
# the platform's login failing for this run's environment, not the item.
AUTH_DENIED_WORDS = (
    "access denied by policy settings",
    # Cline's expired login (mahler#1485): {"type":"error","message":
    # "cline requires re-authentication."}. Fixed machine-wide by `cline auth`.
    "requires re-authentication",
    # Kilo expired login (mahler#1775).
    "your authentication token is invalid",
    "please sign in again",
    # Copilot with no usable login falls back to `gh` and validates that
    # token against /user (mahler#1506). Fixed by `copilot login`.
    "failed to fetch github cli user login",
    "authentication token found but could not be validated",
)


def is_auth_denied(text):
    """Whether error text says the CLI's login was refused by policy."""
    if not text:
        return False
    if not isinstance(text, str):
        text = json.dumps(text)
    lower = text.lower()
    return any(word in lower for word in AUTH_DENIED_WORDS)


# A CLI rejecting the configured model is a permanent problem for that
# variant, not a rate limit — distinct from QUOTA_WORDS so a bad model pin
# never gets treated as a quota hit (issue #420, D33). Phrasing collected
# from real errors, e.g. the Codex 400 that disabled codex-high on the
# personal account.
MODEL_UNAVAILABLE_WORDS = (
    "model not found", "unknown model", "invalid model", "not a valid model",
    "unsupported model", "model is not supported", "does not support model",
    "model not allowed", "model not enabled", "model_not_found",
    # Anthropic's 400 for a model that needs retention the organization
    # hasn't enabled (Opus 5.6 on the API, mahler#2305).
    "data retention enabled",
)

# Match one model ID, optionally quoted, rather than arbitrary intervening
# prose (which could describe an unrelated failure). "available" covers
# Copilot's rejection wording (mahler#420, config.py:355): `copilot --model
# <slug> -p "hi"` errors "Error: Model '<slug>' is not available." for a
# rejected model, distinct from a generic service-availability error since
# it always names the model between "model" and "is not".
MODEL_UNAVAILABLE_PATTERN = re.compile(
    r"""\bmodel\s+['"`]?[-\w./:]+['"`]?\s+(?:is\s+)?not\s+"""
    r"(?:found|supported|allowed|enabled|available)\b"
)


def is_model_unavailable(text):
    """Whether error text says a model isn't supported, found or allowed."""
    if not text:
        return False
    if isinstance(text, dict):
        return any(is_model_unavailable(value) for value in text.values())
    if isinstance(text, list):
        return any(is_model_unavailable(value) for value in text)
    lower = str(text).lower()
    return (any(p in lower for p in MODEL_UNAVAILABLE_WORDS)
            or bool(MODEL_UNAVAILABLE_PATTERN.search(lower)))

# Guardrails (DESIGN D12): destructive command stems agents must never run.
# Kept platform-neutral; each argv builder renders its own CLI's deny syntax.
# These are prefix rules — a speed bump against accidents, not a security
# boundary for a determined agent (a reordered flag or `git push origin
# :branch` evades them). The real boundary is the least-privilege token issued
# to the run; branch protection and the lease pre-push hook remain additional
# fences.
# Known unmatchable-by-prefix gaps, accepted in mahler#77: mid-string refspec
# deletions (`git push origin :branch`), `git checkout -- <path>`, `gh repo
# edit --visibility`. The API rules below cover the known destructive forms
# without blocking all read-only `gh api` use.
DENY_STEMS = [
    # remote history and refs
    "git push --force", "git push -f", "git push --force-with-lease",
    "git push --delete", "git push -d", "git push --mirror",
    "git filter-branch", "git filter-repo", "git reset --hard",
    "git worktree remove",
    # GitHub data
    "gh repo delete", "gh repo archive", "gh release delete", "gh issue delete",
    # D18 and credential access: agents cannot merge, mutate workflows, or read secrets.
    "gh pr merge", "gh auth token", "gh auth status --show-token",
    "gh secret", "gh variable", "gh api -X DELETE",
    "gh api --method DELETE", "gh workflow run", "gh run rerun",
    "gh repo edit", "gh api repos/*/branches/*/protection",
    # filesystem (both flag orders)
    "rm -rf /", "rm -rf ~", "rm -fr /", "rm -fr ~",
]

# Claude: --disallowedTools takes Bash prefix rules, `Bash(<stem>:*)`.
CLAUDE_DENY = [f"Bash({stem}:*)" for stem in DENY_STEMS]
# Copilot: shell prefix rules, `shell(<stem>:*)`. Per `copilot help permissions`
# (verified 2026-09-13): "Denial rules always take precedence over allow rules,
# even --allow-all-tools."
COPILOT_DENY = [f"shell({stem}:*)" for stem in DENY_STEMS]
# Kiro: --trust-tools is an allow-list, not a deny-list (verified 2026-10-01,
# `kiro-cli chat --help`). Kiro is built with --trust-tools=read,write,glob,grep,
# which never includes the `shell` tool — DENY_STEMS are unreachable by the agent.
KIRO_TRUST_TOOLS = "read,write,glob,grep"

# File-path denials (mahler#2071, DESIGN D12). One gitignore-style list, rendered
# into each CLI's own path-deny rules where it has them
# (docs/security/file-blocking-coverage.md). Accident-prevention, not containment.
BLOCKED_PATHS = [
    "~/.mahler/**", "~/.mahler/github-app-tokens/**", "~/.ssh/**",
    "**/.env", "**/.env.*",
    "!**/.env.example", "!**/.env.sample", "!**/.env.template",
]
_STATE_KNOWN = ("config.toml", "mahler.db")


def _glob_regex(pattern, home):
    if pattern.startswith("~/"):
        pattern = home.rstrip("/") + pattern[1:]
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out + r"\Z")


def path_matches(pattern, path, home=None):
    """Whether a BLOCKED_PATHS-style glob matches an absolute path."""
    home = home or os.path.expanduser("~")
    if pattern.startswith("!"):
        pattern = pattern[1:]
    if not pattern.startswith(("/", "~/", "**")):
        pattern = "**/" + pattern  # relative: matched anywhere, like the CLIs do
    return bool(_glob_regex(pattern, home).match(os.path.abspath(path)))


def paths_match(patterns, path, home=None):
    """Whether an ordered gitignore-style rule list blocks `path`."""
    blocked = False
    for pattern in patterns:
        negated = pattern.startswith("!")
        if path_matches(pattern, path, home):
            blocked = not negated
    return blocked


def _expand_around(root, keep, names=()):
    """Rules blocking everything under `root` except the path(s) in `keep`."""
    keep = [k for k in keep if k == root or k.startswith(root + "/")]
    if root in keep:
        return []
    try:
        entries = set(os.listdir(root)) | set(names)
    except OSError:
        entries = set(names)
    rules = []
    for name in sorted(entries):
        child = os.path.join(root, name)
        if any(k == child for k in keep):
            continue
        if any(k.startswith(child + "/") for k in keep):
            rules += _expand_around(child, keep)
        elif os.path.isdir(child):
            rules.append(child + "/**")
        else:
            rules.append(child)
    return rules


def _validate_extra_paths(value):
    """Additive-only entries: non-empty strings, no null bytes, no `!` negation."""
    for item in value:
        if not isinstance(item, str) or not item.strip() or "\0" in item:
            raise ValueError(f"blocked_paths entries must be non-empty strings: {item!r}")
        if item.lstrip().startswith("!"):
            raise ValueError(f"blocked_paths entries cannot negate defaults: {item!r}")
    return list(value)


def project_blocked_paths(worktree):
    """Validated `blocked_paths = [...]` from the worktree's .mahler/project.toml."""
    try:
        with open(os.path.join(worktree, ".mahler", "project.toml"), "rb") as f:
            value = tomllib.load(f).get("blocked_paths")
    except (OSError, tomllib.TOMLDecodeError):
        return []
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("blocked_paths must be a list of strings")
    return _validate_extra_paths(value)


def blocked_paths(worktree, extra=(), keep=(), home=None):
    """Effective blocked-path globs for a run. Projects add entries, never remove.

    `~/.mahler/**` is rendered as explicit siblings that leave out `worktree` and
    each `keep` path (where the run writes its result); the secret globs still apply.
    """
    home = os.path.abspath(home or os.path.expanduser("~"))
    state = os.path.join(home, ".mahler")
    worktree = os.path.abspath(worktree)
    keeps = [worktree] + [os.path.abspath(k) for k in keep]
    rules = []
    for rule in BLOCKED_PATHS:
        if rule == "~/.mahler/**" and any(k.startswith(state + "/") for k in keeps):
            rules += _expand_around(state, keeps, _STATE_KNOWN)
        else:
            rules.append(rule)
    rules += _validate_extra_paths(extra)
    rules = list(dict.fromkeys(rules))
    probes = []
    for base in keeps:
        probes += [base, os.path.join(base, "src", "foo.py"), os.path.join(base, ".git"),
                   os.path.join(base, ".git", "config")]
    for probe in probes:
        if paths_match(rules, probe, home):
            raise ValueError(f"blocked path rules would cover {probe}")
    return rules


def claude_path_rules(paths):
    """Claude Code path rules: `~/` home, `//abs` absolute, else cwd-relative gitignore."""
    out = []
    for path in paths:
        spec = "/" + path if path.startswith("/") else path
        out += [f"Read({spec})", f"Edit({spec})"]
    return out


def copilot_path_rules(paths):
    """Copilot's exact/trailing-name write denials; globs/negation are unsupported."""
    out = []
    for path in paths:
        # A bare filename matches that trailing component at any depth. This
        # preserves the useful exact `.env` rule without pretending Copilot
        # 1.0.x understands the gitignore globs accepted by Claude Code.
        if path.startswith("**/") and not any(c in path[3:] for c in "*?["):
            path = path[3:]
        if path.startswith("!") or any(c in path for c in "*?["):
            continue
        out.append(f"write({path})")
    return out


def which(binary, fallbacks=()):
    for d in os.environ.get("PATH", "").split(os.pathsep) + list(fallbacks):
        p = os.path.join(d, binary)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def claude_exe():
    return which("claude", [os.path.join(HOME, ".local/bin")])


def agy_exe():
    return which("agy", [os.path.join(HOME, ".local/bin")])


def probe_cline(pconf=None, env=None):
    """Bounded non-interactive login check (mahler#1485).
    -> True (works), False (needs `cline auth`), None (couldn't tell)."""
    exe = cline_exe()
    if not exe:
        return None
    argv = [exe, "--json", "--auto-approve", "false", "-t", "30"]
    argv += _cline_provider_args(pconf)
    if (pconf or {}).get("model"):
        argv += ["-m", pconf["model"]]
    with tempfile.TemporaryDirectory() as d:
        try:
            r = subprocess.run(argv + ["--cwd", d, "Reply with the single word OK."],
                               capture_output=True, text=True, timeout=60, env=env,
                               stdin=subprocess.DEVNULL)
        except (subprocess.SubprocessError, OSError):
            return None
    out = (r.stdout or "") + (r.stderr or "")
    if is_auth_denied(out):
        return False
    return True if r.returncode == 0 else None



def probe_kilo(pconf=None, env=None):
    """Bounded login check: True works, False needs auth, None is unknown."""
    exe = kilo_exe()
    if not exe:
        return None
    with tempfile.TemporaryDirectory() as d:
        argv = [exe, "run", "Reply with the single word OK.",
                "--dir", d, "--auto", "--format", "json"]
        if (pconf or {}).get("model"):
            argv += ["-m", pconf["model"]]
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=60,
                               env=env, stdin=subprocess.DEVNULL)
        except (subprocess.SubprocessError, OSError):
            return None
    if is_auth_denied((r.stdout or "") + (r.stderr or "")):
        return False
    return True if r.returncode == 0 else None


def probe_copilot_login(env=None):
    """Bounded login check (mahler#1506).
    -> True (works), False (needs `copilot login`), None (couldn't tell)."""
    exe = copilot_exe()
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "-p", "Reply with the single word OK."],
                           capture_output=True, text=True, timeout=90, env=env,
                           stdin=subprocess.DEVNULL)
    except (subprocess.SubprocessError, OSError):
        return None
    if is_auth_denied((r.stdout or "") + (r.stderr or "")):
        return False
    return True if r.returncode == 0 else None


def _billed(node):
    """True if any `cost`-named field in a parsed JSON event is above zero."""
    if isinstance(node, dict):
        return any((isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
                    and "cost" in str(k).lower()) or _billed(v) for k, v in node.items())
    if isinstance(node, list):
        return any(_billed(v) for v in node)
    return False


# The `cline` wrapper is present but its real binary is gone (a broken npm
# install). Every model fails the same way, so it is reported as its own cause
# rather than as "no free model passed" (mahler#1837).
CLINE_BROKEN_INSTALL = "broken-install"
CLINE_BROKEN_INSTALL_WORDS = ("could not find the cline cli binary",)


def _cline_provider_args(pconf):
    """`-P <provider>` when configured, as the run argv passes it. Without it
    Cline uses its saved default provider, which may not serve the model
    (mahler#1837)."""
    provider = (pconf or {}).get("provider")
    return ["-P", provider] if provider else []


def probe_cline_model(pconf, model, env=None):
    """Run one tiny prompt on `model` to see it works without billing
    (mahler#1507). -> True (ran, no charge seen), False (billed or insufficient
    balance), CLINE_BROKEN_INSTALL (the CLI itself is broken), None (couldn't
    tell)."""
    exe = cline_exe()
    if not exe:
        return None
    argv = [exe, "--json", "--auto-approve", "false", "-t", "60"]
    argv += _cline_provider_args(pconf)
    with tempfile.TemporaryDirectory() as d:
        try:
            r = subprocess.run(argv + ["-m", model, "--cwd", d, "Reply with the single word OK."],
                               capture_output=True, text=True, timeout=90, env=env,
                               stdin=subprocess.DEVNULL)
        except (subprocess.SubprocessError, OSError):
            return None
    out = (r.stdout or "") + (r.stderr or "")
    if any(word in out.lower() for word in CLINE_BROKEN_INSTALL_WORDS):
        return CLINE_BROKEN_INSTALL
    if is_credit_exhausted(out):
        return False
    events = []
    for line in (r.stdout or "").splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            pass
    if _billed(events):
        return False
    return True if r.returncode == 0 else None


def cline_exe():
    return which("cline", ["/opt/homebrew/bin"])


def copilot_exe():
    return which("copilot", [os.path.join(HOME, ".local/bin"), "/opt/homebrew/bin"])


def codex_exe():
    return which("codex", [os.path.join(HOME, ".local/bin"), "/opt/homebrew/bin",
                           "/Applications/Codex.app/Contents/Resources"])


def sdk_run_exe():
    return which("mahler-sdk-run", [os.path.join(HOME, ".local/bin"), "/opt/homebrew/bin"])


def kilo_exe():
    return which("kilo", [os.path.join(HOME, ".local/bin"), "/opt/homebrew/bin"])


def vibe_exe():
    # The launchd daemon's PATH may lack ~/.local/bin, where `uv tool install` puts vibe.
    return which("vibe", [os.path.join(HOME, ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin"])


def kiro_exe():
    return which("kiro-cli", ["/opt/homebrew/bin", os.path.join(HOME, ".local/bin")])


def _epoch_iso(secs):
    return datetime.fromtimestamp(int(secs), timezone.utc).isoformat() if secs else None


# ---------- argv builders ----------

EFFORTS = {
    "claude": {"low", "medium", "high", "xhigh", "max"},
    "codex": {"minimal", "low", "medium", "high", "xhigh"},
    "copilot": {"none", "minimal", "low", "medium", "high", "xhigh", "max"},
    "agy": {"low", "medium", "high"},
    "cline": {"none", "low", "medium", "high", "xhigh"},
    "agent-sdk": set(),           # no effort flag
    "kilo": None,                 # provider-specific free-form variants
    "kiro": {"low", "medium", "high", "xhigh", "max"},
    "vibe": set(),                # no effort flag: thinking is per-model in config.toml
}


def effort_value(pconf, role):
    """Return the configured, valid effort/variant for this role, or None."""
    kind = pconf.get("kind")
    value = (pconf.get(f"{role}_effort") if kind == "claude" else None) or pconf.get("effort")
    if not value or not isinstance(value, str):
        return None
    value = value.strip()
    if not value or (EFFORTS.get(kind) is not None and value not in EFFORTS[kind]):
        return None
    return value


def effort_args(pconf, role):
    """CLI arguments for configured effort, preserving an empty default."""
    value = effort_value(pconf, role)
    if value is None:
        return []
    flag = {"claude": "--effort", "codex": "-c", "copilot": "--reasoning-effort",
            "agy": "--effort", "cline": "--thinking", "kilo": "--variant",
            "kiro": "--effort", "vibe": "--effort"}[pconf["kind"]]
    if pconf["kind"] == "codex":
        return [flag, f'model_reasoning_effort="{value}"']
    return [flag, value]


def effort_warnings(cfg):
    """One warning per platform with an invalid configured effort."""
    out = []
    for name, pconf in cfg.get("platforms", {}).items():
        for key in ("effort", "sort_effort", "build_effort"):
            if key not in pconf or not pconf[key]:
                continue
            role = key[:-7] if key.endswith("_effort") else "build"
            if effort_value({**pconf, key: pconf[key]}, role) != str(pconf[key]).strip():
                out.append(f"warning: platform {name} has invalid {key} {pconf[key]!r}; using CLI default")
                break
    return out

def claude_argv(pconf, prompt, worktree, role):
    model = pconf.get("sort_model") if role == "sort" else pconf.get("build_model")
    argv = [claude_exe(), "-p", prompt, "--output-format", "stream-json", "--verbose",
            "--permission-mode", "bypassPermissions", "--disallowedTools", *CLAUDE_DENY,
            *claude_path_rules(blocked_paths(worktree, project_blocked_paths(worktree)))]
    if model:
        argv += ["--model", model]
    argv += effort_args(pconf, role)
    return argv


def agy_argv(pconf, prompt, worktree, role, timeout_minutes=60):
    # Known guardrail gap (mahler#77, accepted): agy exposes no deny-list flag —
    # `agy --help` offers only the coarse `--sandbox` ("terminal restrictions")
    # next to the `--dangerously-skip-permissions` Mahler needs for unattended
    # runs, and combining them unverified would risk breaking free-tier runs.
    # Nothing to wire; re-check `agy --help` on CLI upgrades.
    argv = [agy_exe(), "-p", prompt, "--add-dir", worktree,
            "--dangerously-skip-permissions", "--output-format", "stream-json",
            "--print-timeout", f"{int(timeout_minutes)}m"]
    if pconf.get("model"):
        argv += ["--model", pconf["model"]]
    argv += effort_args(pconf, role)
    return argv


def cline_argv(pconf, prompt, worktree, role, timeout_minutes=60):
    # Known guardrail gap (mahler#77, accepted): the cline CLI has no deny-list
    # flag — `--auto-approve` is all-or-nothing. `--hooks-dir` could in
    # principle inject a PreToolUse-style command filter, but the hook payload
    # contract is unverified (DESIGN.md's open cline question); revisit there
    # before wiring one.
    argv = [cline_exe(), "--cwd", worktree, "--json", "--auto-approve", "true",
            "-t", str(int(timeout_minutes) * 60)]
    argv += _cline_provider_args(pconf)
    if pconf.get("model"):
        argv += ["-m", pconf["model"]]
    return argv + effort_args(pconf, role) + [prompt]


def copilot_argv(pconf, prompt, worktree, role, timeout_minutes=60):
    argv = [copilot_exe(), "-p", prompt, "-C", worktree,
            "--allow-all-tools", "--allow-all-paths", "--allow-all-urls",
            "--output-format", "json", "--no-color", "--no-auto-update"]
    # Denials take precedence over allow rules (`copilot help
    # permissions`), so these stay enforced in the all-tools mode runs need.
    paths = blocked_paths(worktree, project_blocked_paths(worktree))
    for pattern in COPILOT_DENY + copilot_path_rules(paths):
        argv += ["--deny-tool", pattern]
    if pconf.get("model"):
        argv += ["--model", pconf["model"]]
    if pconf.get("auto_tier"):
        argv += ["--auto-tier", pconf["auto_tier"]]
    argv += effort_args(pconf, role)
    return argv


def codex_argv(pconf, prompt, worktree, role, timeout_minutes=60):
    # Known guardrail gap (mahler#77, accepted): codex has no deny-list flag.
    # execpolicy `.rules` files are loaded unless `--ignore-rules` and could
    # deny commands, but they live in $CODEX_HOME or the project — outside this
    # repo — and their effect under `--ephemeral` + bypass is unverified.
    # Future work, not a flag to wire today.
    argv = [codex_exe(), "exec", "--ephemeral",
            "--dangerously-bypass-approvals-and-sandbox",
            "--color", "never", "--json", "-C", worktree]
    if pconf.get("model"):
        argv += ["--model", pconf["model"]]
    argv += effort_args(pconf, role)
    return argv + [prompt]


def kilo_argv(pconf, prompt, worktree, role, timeout_minutes=60):
    # Known guardrail gap (mahler#77, accepted): `kilo run` exposes no
    # deny-list flag; `--auto` approves every tool. Accepted for the free-tier
    # runner (build order last, size s only).
    argv = [kilo_exe(), "run"] + effort_args(pconf, role) + [prompt, "--dir", worktree, "--auto", "--format", "json"]
    if pconf.get("model"):
        argv += ["-m", pconf["model"]]
    return argv


PLAN_ROLES = ("plan", "design")


def credit_model(pconf, role=None):
    """The model an API-credits platform runs for `role`: its planning model
    for plan/design, else its general model."""
    model = pconf.get("model") or "claude-sonnet-5-6"
    if role in PLAN_ROLES:
        return pconf.get("plan_model") or model
    return model


def agent_sdk_argv(pconf, prompt, worktree, role, timeout_minutes=60, run_dir=None):
    # The Agent SDK runner (sdk_runner/, DESIGN D41) reads its prompt from a
    # file: runner.launch writes `prompt.md` in the run's dir before spawning.
    # Claude Code's own Bash(<stem>:*) deny syntax is what the SDK takes.
    prompt_file = os.path.join(run_dir, "prompt.md") if run_dir else "prompt.md"
    argv = [sdk_run_exe(), "--prompt-file", prompt_file, "--cwd", worktree,
            "--model", credit_model(pconf, role) if pconf.get("api_credits") else pconf["model"],
            "--project-settings"]
    max_out = (pconf.get("credit_pool") or {}).get("max_output_tokens")
    if max_out:
        argv += ["--max-output-tokens", str(max_out)]
    keep = [run_dir] if run_dir else []
    paths = blocked_paths(worktree, project_blocked_paths(worktree), keep=keep)
    for rule in CLAUDE_DENY + claude_path_rules(paths):
        argv += ["--disallowed-tool", rule]
    return argv


def kiro_argv(pconf, prompt, worktree, role, timeout_minutes=60):
    # Verified 2026-10-01 (mahler#622): kiro-cli 2.26.1, `kiro-cli chat <prompt>
    # --output-format stream-json --no-interactive`. The CLI runs in its cwd —
    # the worktree is set by runner.spawn(cwd=worktree) — so no --cwd flag is
    # needed. --trust-tools is an allow-list (per `kiro-cli chat --help`):
    # limiting to read,write,glob,grep stops the agent from running arbitrary
    # shell commands or calling out over the network. --no-interactive +
    # stream-json implies no prompt is needed. Kiro has no deny-list flag
    # (mahler#77, accepted: the tool allow-list is the guardrail).
    argv = [kiro_exe(), "chat", prompt, "--output-format", "stream-json",
            "--no-interactive", "--trust-tools", KIRO_TRUST_TOOLS]
    if pconf.get("model"):
        argv += ["--model", pconf["model"]]
    argv += effort_args(pconf, role)
    return argv


def vibe_argv(pconf, prompt, worktree, role, timeout_minutes=60):
    # Verified 2026-10-01 (mahler#623): vibe 2.25.8, headless streaming JSON.
    # --max-price 0 refuses any paid spend (D8). The model has no flag: it is
    # pinned in the per-run VIBE_HOME config.toml (vibe_env). Known guardrail
    # gap (accepted, like agy/cline/codex, mahler#77): vibe's bash tool has no
    # command deny-list under --auto-approve.
    max_turns = max(10, min(int(timeout_minutes), 200))
    return [vibe_exe(), "--prompt", prompt, "--workdir", worktree,
            "--output", "streaming", "--trust", "--auto-approve",
            "--max-price", "0", "--max-turns", str(max_turns)]


def vibe_resume_argv(pconf, prompt, worktree, role, timeout_minutes=60, session_id=None):
    # `--resume <session_id>` continues a session (verified 2026-10-01); with no
    # id it falls back to a fresh run in the same worktree.
    argv = vibe_argv(pconf, prompt, worktree, role, timeout_minutes)
    if session_id:
        argv += ["--resume", session_id]
    return argv


def vibe_env(pconf, run_dir, base_env=None):
    """Env additions for a vibe run: a run-isolated VIBE_HOME whose config.toml
    pins the configured free model (vibe's default alias is pay-gated), plus
    MISTRAL_API_KEY read from ~/.vibe/.env when not already in the environment.
    The key is passed through the env only, never written to the run dir."""
    base_env = os.environ if base_env is None else base_env
    model = pconf.get("model") or "codestral-latest"
    home = os.path.join(run_dir, "vibe_home")
    os.makedirs(home, exist_ok=True)
    with open(os.path.join(home, "config.toml"), "w") as fh:
        fh.write(f'active_model = {json.dumps(model)}\n\n[[models]]\n'
                 f'name = {json.dumps(model)}\nprovider = "mistral"\n'
                 f'alias = {json.dumps(model)}\n')
    out = {"VIBE_HOME": home}
    if not base_env.get("MISTRAL_API_KEY"):
        try:
            with open(os.path.join(HOME, ".vibe", ".env"), encoding="utf-8") as fh:
                for line in fh:
                    k, sep, v = line.strip().partition("=")
                    if sep and k.strip() == "MISTRAL_API_KEY" and v.strip():
                        out["MISTRAL_API_KEY"] = v.strip().strip("'\"")
        except OSError:
            pass
    return out


def argv_for(pconf, prompt, worktree, role, timeout_minutes, run_dir=None):
    if pconf["kind"] == "agent-sdk":
        return agent_sdk_argv(pconf, prompt, worktree, role, timeout_minutes, run_dir)
    if pconf["kind"] == "claude":
        return claude_argv(pconf, prompt, worktree, role)
    if pconf["kind"] == "agy":
        return agy_argv(pconf, prompt, worktree, role, timeout_minutes)
    if pconf["kind"] == "cline":
        return cline_argv(pconf, prompt, worktree, role, timeout_minutes)
    if pconf["kind"] == "copilot":
        return copilot_argv(pconf, prompt, worktree, role, timeout_minutes)
    if pconf["kind"] == "codex":
        return codex_argv(pconf, prompt, worktree, role, timeout_minutes)
    if pconf["kind"] == "kilo":
        return kilo_argv(pconf, prompt, worktree, role, timeout_minutes)
    if pconf["kind"] == "kiro":
        return kiro_argv(pconf, prompt, worktree, role, timeout_minutes)
    if pconf["kind"] == "vibe":
        return vibe_argv(pconf, prompt, worktree, role, timeout_minutes)
    raise ValueError(f"unknown platform kind {pconf['kind']!r}")


def cline_resume_argv(pconf, prompt, worktree, role, timeout_minutes=60, session_id=None):
    # Verified with Cline 3.0.64 (mahler#426):
    # Exact commands tested:
    #   1. `cline --id <session-id> --cwd <worktree> --json --auto-approve true -t <secs> < <resume_file>`
    #   2. `cline --id <session-id> --json "prompt"`
    # Both fail with:
    #   {"ts":"...","type":"error","message":"JSON output mode requires a prompt argument or piped stdin (interactive mode is unsupported)"}
    # because `--id` sets `interactive = true` in the CLI parser before stdin is checked.
    # Stdin redirection does not bypass this check because `r.interactive` is checked
    # before stdin is read.
    # Therefore, Cline resume always falls back to a fresh cline run in the same worktree
    # with the prompt as positional argument (and stdin redirection via runner.spawn):
    #   `cline --cwd <wt> --json --auto-approve true -t <secs> [-m <model>] <prompt> < <resume_file>`
    argv = [cline_exe(), "--cwd", worktree, "--json", "--auto-approve", "true",
            "-t", str(int(timeout_minutes) * 60)]
    argv += _cline_provider_args(pconf)
    if pconf.get("model"):
        argv += ["-m", pconf["model"]]
    return argv + effort_args(pconf, role) + [prompt]


def kilo_resume_argv(pconf, prompt, worktree, role, timeout_minutes=60, session_id=None):
    # Verified with Kilo 7.6.2 (mahler#426):
    # Exact command tested:
    #   `kilo run <prompt> --session <id> --dir <wt> --auto --format json [-m <model>] < <resume_file>`
    # Kilo CLI accepts `-s/--session <id>` to continue an existing session.
    # When session_id is None (or "session not found" occurred), it falls back to a fresh run
    # without `--session` in the same worktree:
    #   `kilo run <prompt> --dir <wt> --auto --format json [-m <model>] < <resume_file>`
    argv = [kilo_exe(), "run"] + effort_args(pconf, role) + [prompt]
    if session_id:
        argv += ["--session", session_id]
    argv += ["--dir", worktree, "--auto", "--format", "json"]
    if pconf.get("model"):
        argv += ["-m", pconf["model"]]
    return argv


def supports_resume(pconf):
    """True session continuation, unlike Cline's transient fresh-run nudge."""
    return pconf.get("kind") in {"claude", "codex", "kilo", "vibe"}


def resume_argv_for(pconf, prompt, worktree, role, timeout_minutes, session_id=None):
    # Never turn an absent/blank ID into a CLI's latest-session/picker mode.
    session_id = session_id.strip() if isinstance(session_id, str) else None
    if pconf["kind"] in {"claude", "codex"}:
        if not session_id:
            raise ValueError("resume requires an explicit session ID")
        if pconf["kind"] == "claude":
            # Claude Code 2.1.286, `claude --help`, 2026-10-07: -p and
            # --resume <id> coexist with stream-json, permissions, model/effort.
            return claude_argv(pconf, prompt, worktree, role) + ["--resume", session_id]
        # codex-cli 0.154.0, `codex exec --help` / `exec resume --help`,
        # 2026-10-07: -C/--color belong BEFORE resume; explicit ID needs no
        # --last/--all. Keep the prepared worktree as the working root.
        argv = [codex_exe(), "exec", "-C", worktree, "--color", "never",
                "resume", "--json", "--dangerously-bypass-approvals-and-sandbox"]
        if pconf.get("model"):
            argv += ["--model", pconf["model"]]
        return argv + effort_args(pconf, role) + [session_id, prompt]
    if pconf["kind"] == "cline":
        return cline_resume_argv(pconf, prompt, worktree, role, timeout_minutes, session_id=session_id)
    if pconf["kind"] == "kilo":
        return kilo_resume_argv(pconf, prompt, worktree, role, timeout_minutes, session_id=session_id)
    if pconf["kind"] == "vibe":
        return vibe_resume_argv(pconf, prompt, worktree, role, timeout_minutes, session_id=session_id)
    raise ValueError(f"resume not supported for platform kind {pconf['kind']!r}")


def available(pconf):
    exe = {"agent-sdk": sdk_run_exe, "claude": claude_exe, "agy": agy_exe, "cline": cline_exe,
           "copilot": copilot_exe, "codex": codex_exe,
           "kilo": kilo_exe, "kiro": kiro_exe, "vibe": vibe_exe}[pconf["kind"]]()
    return exe is not None


# ---------- quota ----------

def claude_samples_from_event(ev):
    """rate_limit_event -> [(window, used_pct, resets_at_iso)]"""
    info = ev.get("rate_limit_info") or {}
    wins = info.get("unifiedWindows") or {}
    out = []
    for src, dst in (("five_hour", "5h"), ("seven_day", "weekly")):
        w = wins.get(src)
        if w and w.get("utilization") is not None:
            out.append((dst, round(100 * float(w["utilization"]), 1), _epoch_iso(w.get("resetsAt"))))
    if info.get("status") == "rejected":           # hit the wall: treat as exhausted
        window = "5h" if info.get("rateLimitType") == "five_hour" else "weekly"
        out.append((window, 100.0, _epoch_iso(info.get("resetsAt"))))
    if info.get("isUsingOverage"):    # paid extra usage: treat as exhausted (mahler#136)
        window = "5h" if info.get("rateLimitType") == "five_hour" else "weekly"
        out.append((window, 100.0, _epoch_iso(info.get("resetsAt"))))
    return out


def _claude_oauth(keychain_service, credentials_file):
    try:
        if credentials_file:
            with open(credentials_file, encoding="utf-8") as fh:
                return json.load(fh).get("claudeAiOauth") or {}
        if not keychain_service:
            return {}
        raw = subprocess.run(["security", "find-generic-password", "-s",
                              keychain_service, "-w"],
                             capture_output=True, text=True, timeout=10)
        return json.loads(raw.stdout).get("claudeAiOauth") or {}
    except (subprocess.SubprocessError, OSError, ValueError):
        return {}


def claude_oauth_status(keychain_service="Claude Code-credentials", credentials_file=None):
    """-> 'ok' | 'expired' | 'signed_out' | 'unavailable'. 'signed_out' only when
    the entry is missing/empty or holds neither accessToken nor refreshToken;
    an expired access token Claude Code will refresh, or a transient keychain
    failure, never counts (mahler#2054)."""
    try:
        if credentials_file:
            try:
                with open(credentials_file, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (FileNotFoundError, ValueError):
                return "signed_out"
        elif not keychain_service:
            return "unavailable"
        else:
            raw = subprocess.run(["security", "find-generic-password", "-s",
                                  keychain_service, "-w"],
                                 capture_output=True, text=True, timeout=10)
            if raw.returncode == 44 or (raw.returncode == 0 and not raw.stdout.strip()):
                return "signed_out"
            if raw.returncode != 0:
                return "unavailable"
            try:
                data = json.loads(raw.stdout)
            except ValueError:
                return "signed_out"
    except (subprocess.SubprocessError, OSError):
        return "unavailable"
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    oauth = oauth if isinstance(oauth, dict) else {}
    access, refresh = oauth.get("accessToken"), oauth.get("refreshToken")
    has_access = isinstance(access, str) and bool(access)
    has_refresh = isinstance(refresh, str) and bool(refresh)
    if not has_access and not has_refresh:
        return "signed_out"
    if claude_oauth_token(keychain_service, credentials_file) is None:
        return "expired"
    return "ok"


def codex_auth_status(home):
    """'signed_out' when auth.json is missing, empty, unparseable or explicitly
    logged out (chatgpt mode with no tokens); else 'ok'."""
    try:
        with open(os.path.join(home, "auth.json"), encoding="utf-8") as fh:
            raw = fh.read()
    except OSError:
        return "signed_out"
    if not raw.strip():
        return "signed_out"
    try:
        data = json.loads(raw)
    except ValueError:
        return "signed_out"
    if not isinstance(data, dict):
        return "signed_out"
    if data.get("auth_mode") == "chatgpt" and not data.get("tokens"):
        return "signed_out"
    return "ok"


def claude_oauth_token(keychain_service="Claude Code-credentials", credentials_file=None):
    """The login's current OAuth access token, or None when missing or expired.
    Held only in memory by the caller; never logged or written (D25)."""
    oauth = _claude_oauth(keychain_service, credentials_file)
    token, expires = oauth.get("accessToken"), oauth.get("expiresAt")
    if not isinstance(token, str) or not token:
        return None
    try:
        if expires and expires / 1000 < datetime.now(timezone.utc).timestamp():
            return None
    except TypeError:
        return None
    return token


def oauth_usage(keychain_service="Claude Code-credentials", credentials_file=None,
                keep_ids=False):
    """Zero-token Claude reading — the same endpoint Claude Code's /usage and the
    Claude Usage menu-bar app use: GET api.anthropic.com/api/oauth/usage with
    Claude Code's own OAuth access token from the login keychain (or, for a
    login kept in its own config dir, the keychain entry or credentials file
    that account's config names — DESIGN D25).

    The token is read fresh each time, held only in memory, sent only to
    Anthropic, and never logged or written anywhere. Mahler never refreshes it
    (that would race Claude Code's own refresh); an expired token just means
    this source is skipped until Claude Code next refreshes it.
    The same body carries `cedar_ember`, the login's banked rate-limit reset
    grants (mahler#1598, D35); keep_ids only for the transient read right
    before spending one.
    -> ClaudeUsage [(window, used_pct, resets_iso)], status 'ok'; otherwise an
    empty QuotaRead whose status says why (mahler#2347): 'unavailable' (no
    login, network or HTTP failure) or 'drift' (the reply changed shape)."""
    import http.client
    import urllib.error
    import urllib.request
    token = claude_oauth_token(keychain_service, credentials_file)
    if not token:
        return QuotaRead()
    req = urllib.request.Request(
        "https://api.anthropic.com/api/oauth/usage?cedar_ember=1", headers={
            "Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "mahler"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read()
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return QuotaRead()
    try:
        body = json.loads(raw)
        if not _claude_shape_ok(body):
            return QuotaRead(status="drift")
        return _claude_usage(body, keep_ids=keep_ids)
    except (TypeError, ValueError, AttributeError, KeyError, OverflowError,
            RecursionError):
        return QuotaRead(status="drift")


class QuotaRead(list):
    """Quota samples with a sanitized read status: 'ok', 'drift' or
    'unavailable' (mahler#2347)."""

    def __init__(self, samples=(), status="unavailable"):
        super().__init__(samples)
        self.status = status


class ClaudeUsage(QuotaRead):
    """Claude routing samples plus banked reset-grant metadata (mahler#1598)."""

    def __init__(self, samples, metadata):
        super().__init__(samples, "ok")
        self.metadata = metadata


def _claude_shape_ok(body):
    """Whether a usage reply still has the windows Mahler reads. A null window
    or a null `utilization` is valid; `cedar_ember` fails closed separately."""
    if not isinstance(body, dict) or not {"five_hour", "seven_day"} & body.keys():
        return False
    for key in ("five_hour", "seven_day"):
        window = body.get(key)
        if window is None:
            continue
        if not isinstance(window, dict) or "utilization" not in window:
            return False
        pct = window["utilization"]
        if pct is not None and (isinstance(pct, bool) or not isinstance(pct, (int, float))
                                or not math.isfinite(pct) or pct < 0):
            return False
    return True


_GRANT_ID = re.compile(r"^[a-z0-9_-]{1,40}$")


def _iso_or_none(value):
    """ISO timestamp string -> normalized UTC ISO; None stays None; else raise."""
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError("invalid timestamp")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _claude_grants(cedar):
    """Validated cedar_ember grants, or [] when absent, ineligible or malformed.
    Anything unexpected anywhere means "no credits" (fail closed)."""
    if not isinstance(cedar, dict) or cedar.get("eligible") is not True:
        return []
    raw = cedar.get("grants")
    if not isinstance(raw, list):
        return []
    grants = []
    try:
        for g in raw:
            if not isinstance(g, dict):
                raise ValueError("grant")
            gid, left = g.get("id"), g.get("resets_left")
            if not isinstance(gid, str) or not _GRANT_ID.match(gid):
                raise ValueError("grant id")
            if type(left) is not int or left < 0:
                raise ValueError("resets_left")
            for key in ("paused", "usable_now", "gives_back_weekly"):
                if g.get(key) is not None and not isinstance(g[key], bool):
                    raise ValueError(key)
            if g.get("clears") is not None and not isinstance(g["clears"], list):
                raise ValueError("clears")
            grants.append({"id": gid, "resets_left": left,
                           "expires_at": _iso_or_none(g.get("ends_at")),
                           "usable_now": g.get("usable_now") is True,
                           "paused": g.get("paused") is True})
    except (ValueError, TypeError, OverflowError):
        return []
    return grants


def _claude_usage(body, keep_ids=False):
    out = []
    for src, dst in (("five_hour", "5h"), ("seven_day", "weekly")):
        w = body.get(src) or {}
        if w.get("utilization") is not None:
            out.append((dst, float(w["utilization"]), w.get("resets_at")))
    usable = [g for g in _claude_grants(body.get("cedar_ember"))
              if g["usable_now"] and not g["paused"] and g["resets_left"] > 0]
    metadata = {
        "reset_credits": sum(g["resets_left"] for g in usable),
        # past expiries are dropped by the readers, against the ledger clock
        "credit_expiries": sorted(g["expires_at"] for g in usable if g["expires_at"]),
    }
    if keep_ids:
        # Transient, never persisted: grant ids let the reset-spend pass
        # target one expiring banked grant (mahler#1598).
        metadata["credit_rows"] = usable
    return ClaudeUsage(out, metadata)


_ORG_UUID = re.compile(r"^[0-9A-Fa-f-]{8,64}$")


def claude_organization_uuid(account=None, cfg=None, env=None, home=None):
    """oauthAccount.organizationUuid from the login's own `.claude.json` (D25).

    A login kept in its own CLAUDE_CONFIG_DIR reads `<dir>/.claude.json`; the
    machine's default (personal) login reads `~/.claude.json`. A non-default
    account with no config dir of its own gets None — never the personal
    file. -> the UUID string, or None."""
    acct = account or "personal"
    cdir = (env or {}).get("CLAUDE_CONFIG_DIR")
    if not cdir and cfg is not None:
        cdir = ((cfg.get("accounts", {}).get(acct) or {}).get("env") or {}).get(
            "CLAUDE_CONFIG_DIR")
    if cdir:
        path = os.path.join(os.path.expanduser(str(cdir)), ".claude.json")
    elif acct == "personal":
        path = os.path.join(os.path.expanduser(str(home or "~")), ".claude.json")
    else:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            org = (json.load(fh).get("oauthAccount") or {}).get("organizationUuid")
    except (OSError, ValueError, AttributeError):
        return None
    return org if isinstance(org, str) and _ORG_UUID.match(org) else None


CLAUDE_RESET_RESULTS = {"reset", "already_used", "not_limited", "cooldown",
                        "ineligible", "unavailable"}


def consume_claude_credit(token, org_uuid, grant_id, request_id, timeout=15):
    """Spend one banked Claude rate-limit reset (mahler#1598, D35).

    POST /api/organizations/{org}/reset_rate_limits with body
    {"program": "cedar_ember", "grant_id", "request_id"} (as t3code's
    claudeResetCredits.ts sends it). An undocumented endpoint: anything
    unexpected is not a spend. -> one of CLAUDE_RESET_RESULTS,
    'rateLimited' (429), 'signedOut' (401/403), or None when the call failed.
    """
    import urllib.error
    import urllib.request
    if (not token or not isinstance(org_uuid, str) or not _ORG_UUID.match(org_uuid)
            or not isinstance(grant_id, str) or not _GRANT_ID.match(grant_id)
            or not request_id):
        return None
    req = urllib.request.Request(
        f"https://api.anthropic.com/api/organizations/{org_uuid}/reset_rate_limits",
        data=json.dumps({"program": "cedar_ember", "grant_id": grant_id,
                         "request_id": request_id}).encode(),
        method="POST", headers={
            "Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20",
            "Content-Type": "application/json", "User-Agent": "mahler"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        e.close()
        if e.code == 429:
            return "rateLimited"
        if e.code in (401, 403):
            return "signedOut"
        return None
    except (urllib.error.URLError, OSError, ValueError):
        return None
    result = body.get("result") if isinstance(body, dict) else None
    return result if result in CLAUDE_RESET_RESULTS else None


class CodexUsage(list):
    """Routing samples plus a sanitized, read-only account summary."""

    def __init__(self, samples, metadata):
        super().__init__(samples)
        self.metadata = metadata


def _codex_usage(result, keep_ids=False):
    limits = result["rateLimits"]
    raw_windows = []
    for key in ("primary", "secondary"):
        window = limits.get(key)
        if window is None:
            continue
        minutes, pct = window["windowDurationMins"], window["usedPercent"]
        if (type(minutes) is not int or minutes <= 0 or
                type(pct) not in (int, float) or not math.isfinite(pct) or pct < 0):
            raise ValueError("invalid quota window")
        reset = _epoch_iso(window.get("resetsAt"))
        raw_windows.append((minutes, pct, reset))

    samples, windows = [], []
    minutes_set = {m for m, _, _ in raw_windows}
    if minutes_set == {300, 10080}:
        for minutes, pct, reset in raw_windows:
            label = "5h" if minutes == 300 else "weekly"
            samples.append((label, pct, reset))
            windows.append({"window": label, "used_pct": pct, "resets_at": reset})
    elif len(raw_windows) == 1 and raw_windows[0][0] > 10080:
        minutes, pct, reset = raw_windows[0]
        label = f"{minutes}m"
        samples.append((label, pct, reset))
        windows.append({"window": label, "used_pct": pct, "resets_at": reset})
    else:
        for minutes, pct, reset in raw_windows:
            label = {300: "5h", 10080: "weekly"}.get(minutes) or f"{minutes}m"
            windows.append({"window": label, "used_pct": pct, "resets_at": reset})
    credits = result.get("rateLimitResetCredits") or {}
    count = credits.get("availableCount")
    if count is not None and (type(count) is not int or count < 0):
        raise ValueError("invalid reset credit count")
    expiries = [_epoch_iso(c.get("expiresAt")) for c in credits.get("credits", [])
                if c.get("status") == "available"]
    metadata = {
        "windows": windows,
        "blocked": result.get("ordinaryUsageAllowed") is False,
        "reset_credits": count,
        "credit_expiries": sorted(e for e in expiries if e),
    }
    if keep_ids:
        # Transient, never persisted: opaque credit ids let the reset-spend
        # pass (mahler#557) target one expiring banked credit. A credit with a
        # known expiry is the banked kind; purchased resets are never spent.
        metadata["credit_rows"] = [
            {"id": c.get("id"), "status": c.get("status"),
             "expires_at": _epoch_iso(c.get("expiresAt"))}
            for c in credits.get("credits", []) if c.get("id")]
    return CodexUsage(samples, metadata)


def _codex_rpc(env, requests, timeout=15):
    """Initialize app-server over stdio, run [(id, method, params), ...],
    return the last request's result. One deadline covers initialization and
    every read; always reap the child. Raises on any protocol failure."""
    proc = subprocess.Popen([codex_exe(), "app-server"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
    try:
        deadline, pending = time.monotonic() + timeout, b""
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)

            def send(message):
                proc.stdin.write((json.dumps(message) + "\n").encode())
                proc.stdin.flush()

            def receive(wanted):
                nonlocal pending
                while time.monotonic() < deadline:
                    if b"\n" not in pending:
                        if not selector.select(max(0, deadline - time.monotonic())):
                            raise TimeoutError()
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        if not chunk:
                            raise ValueError("app-server closed")
                        pending += chunk
                        if len(pending) > 1048576:
                            raise ValueError("oversized response")
                        continue
                    line, pending = pending.split(b"\n", 1)
                    message = json.loads(line)
                    if message.get("id") == wanted:
                        return message["result"]
                raise TimeoutError()

            send({"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "mahler-probe", "version": "0.1.0"}}})
            receive(1)
            send({"method": "initialized"})
            result = None
            for rid, method, params in requests:
                send({"id": rid, "method": method, "params": params})
                result = receive(rid)
            return result
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        proc.wait()
        proc.stdin.close()
        proc.stdout.close()


def probe_codex(env=None, timeout=15, keep_ids=False):
    """Read account quota over newline JSON-RPC, without starting a model turn.

    stdio is app-server's default transport (older CLIs lack --stdio).
    No credentials, credit IDs, or server diagnostics are retained — pass
    keep_ids only for the transient read right before spending a banked
    reset credit (mahler#557).
    -> CodexUsage, or [] if unavailable.
    """
    if not codex_exe():
        return []
    try:
        return _codex_usage(_codex_rpc(
            env, [(2, "account/rateLimits/read", {})], timeout), keep_ids=keep_ids)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError,
            AttributeError, OverflowError):
        return []


def consume_codex_credit(env=None, credit_id=None, idempotency_key=None, timeout=15):
    """Spend one banked reset credit (mahler#557, D35).

    `credit_id` must name a credit the rate-limits read showed with an expiry —
    the banked kind. It is never omitted: letting the backend pick "the next
    available credit" could spend one we cannot prove is banked, so this fails
    closed instead. `idempotency_key` identifies the attempt; reuse it when
    retrying. -> 'reset', 'nothingToReset', 'noCredit', 'alreadyRedeemed',
    or None when the call could not be made.
    """
    if not codex_exe() or not credit_id or not idempotency_key:
        return None
    try:
        result = _codex_rpc(env, [(2, "account/rateLimitResetCredit/consume", {
            "creditId": credit_id, "idempotencyKey": idempotency_key})], timeout)
        outcome = result.get("outcome")
        return outcome if isinstance(outcome, str) else None
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError,
            AttributeError, OverflowError):
        return None


def codex_home(account=None, cfg=None, env=None, home=None):
    """Path to a Codex login's configuration directory."""
    if home:
        return os.path.expanduser(str(home))
    if env and env.get("CODEX_HOME"):
        return os.path.expanduser(str(env["CODEX_HOME"]))
    if cfg is not None:
        acct = account or "personal"
        own_env = (cfg.get("accounts", {}).get(acct, {}).get("env") or {})
        val = own_env.get("CODEX_HOME")
        if val:
            return os.path.expanduser(str(val))
    val = os.environ.get("CODEX_HOME")
    if val:
        return os.path.expanduser(str(val))
    return os.path.expanduser("~/.codex")


def codex_offered_models(account=None, cfg=None, env=None, home=None):
    """Read a Codex login's models_cache.json and return the set of offered model slugs.

    Returns None if models_cache.json does not exist or is invalid.
    """
    h = codex_home(account=account, cfg=cfg, env=env, home=home)
    if not h:
        return None
    path = os.path.join(h, "models_cache.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    models = data.get("models")
    if not isinstance(models, list):
        return None
    slugs = set()
    for m in models:
        if isinstance(m, dict):
            slug = m.get("slug") or m.get("id")
            if slug and isinstance(slug, str):
                slugs.add(slug.strip())
        elif isinstance(m, str) and m.strip():
            slugs.add(m.strip())
    return slugs

def codex_default_model(account=None, cfg=None, env=None, home=None):
    """Read the account's configured default Codex model from $CODEX_HOME/config.toml.

    If `profile` is set and `profiles.<profile>.model` is a non-empty string, return it.
    Otherwise return top-level `model` if it is a non-empty string.
    Return None if the file is missing, invalid TOML, or has no configured model
    (never guess).

    The `home`, `env`, and `cfg` parameters are routed through `codex_home` so that
    per-account CODEX_HOME settings are respected.
    """
    import tomllib

    h = codex_home(account=account, cfg=cfg, env=env, home=home)
    config_path = os.path.join(h, "config.toml")
    if not os.path.isfile(config_path):
        return None
    try:
        with open(config_path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, ValueError):
        return None

    # Check profile-specific model first
    profile = data.get("profile")
    if profile and isinstance(profile, str) and "profiles" in data:
        prof = data["profiles"].get(profile)
        if isinstance(prof, dict):
            pm = prof.get("model")
            if isinstance(pm, str) and pm:
                return pm

    # Fall back to top-level model
    model = data.get("model")
    if isinstance(model, str) and model:
        return model

    return None


def probe_claude(env=None):
    exe = claude_exe()
    if not exe:
        return []
    try:
        r = subprocess.run(
            [exe, "-p", "ok", "--model", "claude-haiku-4-5-20251001", "--tools", "",
             "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence",
             "--system-prompt", "Reply ok.", "--output-format", "stream-json", "--verbose"],
            capture_output=True, text=True, timeout=90, cwd=HOME, env=env)
    except (subprocess.SubprocessError, OSError):
        return []
    samples = []
    for line in r.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "rate_limit_event":
            samples = claude_samples_from_event(ev)
    return samples


def _agy_reset_time(value):
    """Unused Antigravity windows have no reset, sometimes encoded as epoch."""
    if value is None or value == "":
        return None
    try:
        if float(value) <= 0:
            return None
    except (TypeError, ValueError):
        try:
            reset = datetime.fromisoformat(value)
            if reset.tzinfo is None:
                reset = reset.replace(tzinfo=timezone.utc)
            if reset <= datetime(1970, 1, 1, tzinfo=timezone.utc):
                return None
        except (TypeError, ValueError):
            pass
    return value


class AgyUsage(dict):
    """Pool readings with an independent, sanitized transport/shape status."""

    def __init__(self, values=(), status="unavailable"):
        super().__init__(values)
        self.status = status


def parse_agy_usage(data):
    """Decode pool readings; malformed JSON shapes never supply partial samples."""
    try:
        groups = data["command"]["data"]["groups"]
        if not isinstance(groups, list):
            raise ValueError
        out = {}
        for g in groups:
            name, buckets = g["name"], g["buckets"]
            if not isinstance(name, str) or not name or name in out or not isinstance(buckets, list):
                raise ValueError
            rows, seen = [], set()
            for b in buckets:
                window = b["window"]
                fraction = b["remaining_fraction"]
                if (not isinstance(window, str) or not window or window in seen
                        or isinstance(fraction, bool) or not isinstance(fraction, (int, float))
                        or not math.isfinite(fraction) or not 0 <= fraction <= 1):
                    raise ValueError
                seen.add(window)
                reset = b.get("reset_time")
                if reset is not None:
                    if not isinstance(reset, (str, int, float)) or isinstance(reset, bool):
                        raise ValueError
                    if isinstance(reset, float) and not math.isfinite(reset):
                        raise ValueError
                    if isinstance(reset, str) and reset:
                        try:
                            number = float(reset)
                        except ValueError:
                            datetime.fromisoformat(reset)
                        else:
                            if not math.isfinite(number):
                                raise ValueError
                if window in ("5h", "weekly"):
                    rows.append((window, round(100 * (1 - fraction), 1),
                                 _agy_reset_time(reset)))
            out[name] = rows
        return AgyUsage(out, "ok")
    except (KeyError, TypeError, ValueError, OverflowError):
        return AgyUsage(status="drift")


def probe_agy(env=None, timeout=90, max_bytes=256 * 1024):
    exe = agy_exe()
    if not exe:
        return AgyUsage()
    try:
        proc = subprocess.Popen(
            [exe, "-p", "/usage", "--output-format", "json", "--print-timeout", "1m"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=HOME, env=env)
        try:
            deadline = time.monotonic() + timeout
            output = bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise subprocess.TimeoutExpired("agy", timeout)
                    chunk = os.read(proc.stdout.fileno(), min(65536, max_bytes + 1 - len(output)))
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > max_bytes:
                        raise ValueError("oversized output")
            if proc.wait(timeout=max(0, deadline - time.monotonic())) != 0:
                return AgyUsage()
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdout.close()
        data = json.loads(output)
        decoded = parse_agy_usage(data)
        if decoded.status == "drift" and isinstance(data, dict):
            command = data.get("command")
            errors = [data.get(key) for key in ("error", "message", "result")]
            if isinstance(command, dict):
                errors.extend(command.get(key) for key in ("error", "message", "result"))
            text = json.dumps(errors).lower()
            if any(s in text for s in ("signed out", "not signed in", "not logged in",
                                       "unauthenticated", "login required", "sign in",
                                       "log in", "authentication required")):
                return AgyUsage()
        return decoded
    except (subprocess.SubprocessError, OSError, ValueError, UnicodeDecodeError):
        return AgyUsage()


def _next_month_start(now):
    year, month = (now.year, now.month + 1) if now.month < 12 else (now.year + 1, 1)
    return datetime(year, month, 1, tzinfo=timezone.utc)


def _gh_login(env=None):
    try:
        r = subprocess.run(["gh", "api", "user", "--jq", ".login"],
                           capture_output=True, text=True, timeout=15, env=env)
        return (r.stdout.strip() or None) if r.returncode == 0 else None
    except (subprocess.SubprocessError, OSError):
        return None


class CopilotNoQuota(list):
    """An empty successful billing report, distinct from a failed probe.

    Org-assigned seats can return this from the personal credits endpoint.
    It is evidence of no usable meter, not proof of a particular seat type.
    """


def probe_copilot(monthly_cap_credits, env=None):
    """GitHub's AI-credits billing report (mahler#38): consumption only, no
    cap in the response, so `monthly_cap_credits` (plan-fixed, config) is what
    turns it into a percentage. Needs the `user` OAuth scope on the `gh` token.
    -> [("monthly", used_pct, resets_at_iso)] or [] if unavailable."""
    login = _gh_login(env)
    if not login:
        return []
    try:
        r = subprocess.run(["gh", "api", f"/users/{login}/settings/billing/ai_credit/usage"],
                           capture_output=True, text=True, timeout=20, env=env)
        data = json.loads(r.stdout)
    except (subprocess.SubprocessError, OSError, ValueError):
        return []
    if r.returncode != 0 or not isinstance(data, dict):
        return []
    items = data.get("usageItems")
    if not isinstance(items, list):
        return []
    if not items:
        return CopilotNoQuota()
    # A missing quantity is not a measured zero. Reject malformed reports.
    if any(not isinstance(item, dict)
           or isinstance(item.get("grossQuantity"), bool)
           or not isinstance(item.get("grossQuantity"), (int, float))
           or not math.isfinite(item["grossQuantity"])
           or item["grossQuantity"] < 0 for item in items):
        return []
    used = sum(item["grossQuantity"] for item in items)
    if not monthly_cap_credits or monthly_cap_credits < 0:
        return []
    pct = round(100 * used / monthly_cap_credits, 1)
    resets = _next_month_start(datetime.now(timezone.utc)).isoformat()
    return [("monthly", pct, resets)]


# Kiro's `/usage` probe response text (verified 2026-10-01 against kiro-cli 2.26.1,
# signed in with Google on the KIRO FREE plan):
#   "Estimated Usage | resets on 2026-11-01 | KIRO FREE\nCredits (0.23 of 50 covered
#    in plan), 0.5%\nManage your plan at https://app.kiro.dev/account/usage\n"
# The first line has the reset date; the second has used/total credits and percentage.
_KIRO_USAGE_RE = re.compile(
    r"resets on\s+(\d{4}-\d{2}-\d{2})", re.IGNORECASE)
_KIRO_CREDITS_RE = re.compile(
    r"credits?\s*\(([\d.]+)\s*of\s*(\d+)\s+covered", re.IGNORECASE)


_KIRO_SIGN_IN_RE = re.compile(
    r"signed out|not (?:signed|logged) in|unauthenticated|kiro-cli login"
    r"|(?:login|authentication|sign[- ]?in) (?:is )?required"
    r"|please (?:sign|log)[- ]?in", re.IGNORECASE)


class KiroUsage(QuotaRead):
    """Kiro routing samples with their read status (mahler#2347)."""


def parse_kiro_usage(text):
    """Parse a Kiro /usage probe's text response -> [("monthly", pct, resets_iso)].

    Kiro reports a monthly credit plan (KIRO FREE = 50 credits/month). The
    percentage is computed from used/total credits. An empty result carries
    status 'unavailable' (no text, or a sign-in message) or 'drift' (no usable
    credit line or reset date).
    """
    if not text or not text.strip():
        return KiroUsage()
    m = _KIRO_CREDITS_RE.search(text)
    if not m:
        return KiroUsage(status="unavailable" if _KIRO_SIGN_IN_RE.search(text) else "drift")
    try:
        used, total = float(m.group(1)), float(m.group(2))
        if not (math.isfinite(total) and total > 0 and 0 <= used <= total):
            return KiroUsage(status="drift")
        if re.search(r"resets on", text, re.IGNORECASE):
            resets = _KIRO_USAGE_RE.search(text)
            if not resets:
                return KiroUsage(status="drift")
            datetime.fromisoformat(resets.group(1))       # ValueError: no such day
            resets_iso = f"{resets.group(1)}T00:00:00+00:00"
        else:
            resets_iso = _next_month_start(datetime.now(timezone.utc)).isoformat()
    except ValueError:
        return KiroUsage(status="drift")
    return KiroUsage([("monthly", round(100 * used / total, 1), resets_iso)], "ok")


def probe_kiro(env=None, timeout=30):
    """Read Kiro's monthly credit usage without spending a build turn (mahler#622).

    Sends the prompt "/usage" to `kiro-cli chat --output-format stream-json` and
    parses the ACP JSONL events (runStarted, metadata, sessionUpdate, runFinished).
    -> KiroUsage [("monthly", pct, resets_iso)], or empty with status
    'unavailable' or 'drift' (mahler#2347).
    """
    exe = kiro_exe()
    if not exe:
        return KiroUsage()
    try:
        r = subprocess.run(
            [exe, "chat", "/usage", "--output-format", "stream-json",
             "--no-interactive", "--trust-tools", ""],
            capture_output=True, text=True, timeout=timeout, cwd=HOME, env=env)
    except (subprocess.SubprocessError, OSError, ValueError):
        return KiroUsage()
    if r.returncode != 0:
        return KiroUsage()
    text_parts = []
    for line in r.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        t = ev.get("type")
        if t == "runFinished":
            ft = (ev.get("data") or {}).get("finalText")
            if ft:
                text_parts.append(ft)
        elif t == "sessionUpdate":
            update = (ev.get("data") or {}).get("update") or {}
            if update.get("sessionUpdate") == "agent_message_chunk":
                content = update.get("content") or {}
                if content.get("text"):
                    text_parts.append(content["text"])
    return parse_kiro_usage("".join(text_parts))


# ---------- run logs ----------

def _collect_text(obj, keys=("text", "content", "message", "delta", "deltaContent")):
    """Recursively pull string values out from under any of `keys`, in
    document order — a schema-agnostic fallback for platforms (kilo) whose
    exact JSON event shape isn't verified yet."""
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys and isinstance(v, str):
                out.append(v)
            else:
                out.extend(_collect_text(v, keys))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_collect_text(v, keys))
    return out


# mahler#124: Cline's daily cap names its own reset time, e.g. "Try again in
# 9h 41m" / "Try again in 2h" / "try again in 45m" — matched case-insensitively.
_RETRY_AFTER_RE = re.compile(
    r"try\s+again\s+in\s+(?:(\d+)\s*h(?:\s*(\d+)\s*m)?|(\d+)\s*m)", re.IGNORECASE)


def retry_after_minutes(text):
    """Minutes until the reset time named by the last "try again in ..." in
    text, or None if text names none."""
    matches = list(_RETRY_AFTER_RE.finditer(text or ""))
    if not matches:
        return None
    m = matches[-1]
    hours = int(m.group(1)) if m.group(1) else 0
    minutes = m.group(2) or m.group(3)
    return hours * 60 + (int(minutes) if minutes else 0)


def _note_quota_hit(res, ev):
    """Record a quota hit and, if the event names a reset time, keep the
    largest retry_after minutes seen across the log (mahler#124)."""
    res["quota_hit"] = True
    ra = retry_after_minutes(json.dumps(ev))
    if ra is not None and (res["retry_after"] is None or ra > res["retry_after"]):
        res["retry_after"] = ra


def _note_credit_exhausted(res, ev):
    """Record an account balance failure, retaining a named reset time."""
    res["credit_exhausted"] = True
    _note_quota_hit(res, ev)


def _note_spend_limit(res, ev):
    """Record a workspace API spend-limit error and any named UTC reset time."""
    res["spend_limit"] = True
    until = regain_access_at(ev)
    if until is not None:
        iso_until = until.isoformat()
        if res.get("spend_limit_until") is None or iso_until > res["spend_limit_until"]:
            res["spend_limit_until"] = iso_until
    _note_quota_hit(res, ev)


def _classify_error(res, ev):
    """Classify an error before the broad quota vocabulary."""
    if is_model_unavailable(ev):
        return    # a request id containing "429" or "credit" is not a quota hit
    blob = json.dumps(ev).lower()
    if is_credit_exhausted(blob):
        _note_credit_exhausted(res, ev)
    elif is_workspace_spend_limit(blob):
        _note_spend_limit(res, ev)
    elif any(word in blob for word in QUOTA_WORDS) or CAPACITY_ERROR_PATTERN.search(blob):
        _note_quota_hit(res, ev)


def _extract_error_message(ev):
    """Extract a human-readable error message from an agent JSON event."""
    err = ev.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or (err.get("data") or {}).get("message")
        if msg:
            return msg
    elif err is not None:
        return str(err)
    if ev.get("message"):
        return ev["message"]
    if ev.get("text"):
        return ev["text"]
    return json.dumps(ev)


def _note_log_error(res, ev):
    """Classify structured failures shared by the non-Claude protocols."""
    _classify_error(res, ev)
    error = _extract_error_message(ev) if isinstance(ev, dict) else str(ev)
    if resume_rejected({"last_error": error}):
        res["last_error"] = error
    if is_auth_denied(ev):
        res["auth_denied"] = True
        res["last_error"] = error
    if is_model_unavailable(ev):
        res["model_unavailable"] = True
        res["model_diagnostic"] = error
        advertised = re.search(r"available models?[:\s]+(.+)", error, re.I | re.S)
        if advertised:
            res["available_models"] = advertised.group(1)


def _read_plaintext(res, line, texts):
    line_str = line.strip()
    if line_str:
        texts.append(line_str)
        if res.get("model_unavailable") and (res.get("available_models")
                or re.match(r"available models?\b", line_str, re.I)):
            res["available_models"] = (res.get("available_models", "") + "\n" + line_str)[-4096:]
        if is_credit_exhausted(line_str):
            _note_credit_exhausted(res, line_str)
        elif is_workspace_spend_limit(line_str):
            _note_spend_limit(res, line_str)
        if (is_network_error(line_str) or line_str.lower().startswith("error:")
                or resume_rejected({"last_error": line_str})):
            res["last_error"] = line_str
        if line_str.lower().startswith("error:") or is_auth_denied(line_str):
            _note_log_error(res, line_str)


def _note_session_id(res, value):
    if isinstance(value, str) and value.strip():
        res["session_id"] = value


def _note_result(res, text):
    if isinstance(text, str) and text.strip():
        res["results"].append(redact.redact(text)[-20000:])
        del res["results"][:-5]


def _note_verification_tools(res, ev, kind):
    """Track the latest tool batch and any acknowledged background tasks."""
    t = ev.get("type")
    if kind == "claude":
        message = ev.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        assistant, user = t == "assistant", t == "user"
    else:
        blocks = ev.get("content")
        assistant, user = t == "AssistantMessage", t == "UserMessage"
    if user and isinstance(blocks, str):
        blocks = [{"type": "text", "text": blocks}]
    if not isinstance(blocks, list):
        return
    uses = [b for b in blocks if isinstance(b, dict) and assistant
            and (b.get("type") == "tool_use" or kind == "agent-sdk" and "name" in b and "input" in b)]
    if uses:
        res["_verification_tools"] = {
            tid: state for tid, state in res.get("_verification_tools", {}).items()
            if state[2]
        }
        res["tool_wait_killed"] = False
        for b in uses:
            name, args = b.get("name"), b.get("input")
            if not isinstance(args, dict):
                continue
            command = args.get("command")
            command = command if isinstance(command, str) else ""
            poll = bool(re.search(r"(?:^|[/\s])tasks/[^\s;\"']+\.output\b", command)
                        or re.search(r"\buntil\b.*\bsleep\b", command, re.I | re.S))
            wait = bool(poll or re.search(
                r"\b(?:sleep|wait|unittest|pytest|verification|verify|run_random|run_strict)\b",
                command, re.I))
            background = name == "Monitor" or name == "Bash" and args.get("run_in_background") is True
            if name == "Bash" or name == "Monitor":
                res["_verification_tools"][b.get("id")] = (background or poll, wait or background, False, None)
        res["tool_wait_pending"] = any(pending for pending, _, _, _ in res["_verification_tools"].values())
        res["tool_wait_active"] = any(wait for _, wait, _, _ in res["_verification_tools"].values())
    if not user:
        return
    tracked = res.get("_verification_tools", {})
    for b in blocks:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text" and isinstance(b.get("text"), str) and "<task-notification>" in b["text"]:
            for done_id in re.findall(r"<task-notification>.*?<task-id>([^<\s]+)</task-id>", b["text"], re.S):
                for tid in [k for k, v in tracked.items() if v[3] == done_id]:
                    tracked.pop(tid, None)
            continue
        if not (b.get("type") == "tool_result" or kind == "agent-sdk" and "tool_use_id" in b):
            continue
        tool_id = b.get("tool_use_id")
        if tool_id not in tracked:
            continue
        pending, wait, _, _ = tracked.pop(tool_id)
        content = b.get("content")
        if isinstance(content, list):
            content = "\n".join(x.get("text", "") for x in content
                                if isinstance(x, dict) and isinstance(x.get("text"), str))
        content = content if isinstance(content, str) else ""
        if wait and re.search(r"\bexit code\s*[:=]?\s*137\b", content, re.I):
            res["tool_wait_killed"] = True
        elif pending and re.search(r"\b(?:running|started) (?:in (?:the )?background|with (?:task|monitor) id)\b",
                                   content, re.I):
            m = re.search(
                r"\b(?:running|started) (?:in (?:the )?background(?:\s+with\s+(?:task\s+)?id)?|with (?:task|monitor) id)[:\s]+([A-Za-z0-9_-]+)",
                content, re.I)
            tracked[tool_id] = (pending, wait, True, m.group(1) if m else None)
    res["tool_wait_pending"] = any(pending for pending, _, _, _ in tracked.values())
    res["tool_wait_active"] = any(wait for _, wait, _, _ in tracked.values())


def _read_claude_event(res, ev, texts, first_quota):
    t = ev.get("type")
    if (t == "system" and ev.get("subtype") == "init") or t in {"assistant", "user", "result"}:
        _note_session_id(res, ev.get("session_id"))
    if t == "rate_limit_event":
        res["usage"] = claude_samples_from_event(ev)
        for window, pct, resets in res["usage"]:
            first_quota.setdefault(window, pct)
            res["quota_used"][window] = round(pct - first_quota[window], 1)
        info = ev.get("rate_limit_info") or {}
        if info.get("status") == "rejected":
            _note_quota_hit(res, ev)
        if info.get("isUsingOverage"):    # paid extra usage: stop at once (mahler#136)
            res["overage"] = True
            _note_quota_hit(res, ev)
    elif t == "assistant":
        for block in (ev.get("message") or {}).get("content") or []:
            if block.get("type") == "text" and block.get("text"):
                texts.append(block["text"])
    elif t == "result":
        res["final"] = ev.get("result")
        _note_result(res, res["final"])
        if isinstance(ev.get("num_turns"), int) and not isinstance(ev["num_turns"], bool):
            res["num_turns"] = ev["num_turns"]
        res["ok"] = ev.get("subtype") == "success" and not ev.get("is_error")
        if not res["ok"]:
            _note_log_error(res, ev)
    elif t == "error":
        _note_log_error(res, ev)


def _read_cline_event(res, ev, texts, first_quota):
    if ev.get("type") == "run_result":
        res["final"] = ev.get("text")
        res["ok"] = ev.get("finishReason") == "completed"
        if not res["ok"]:
            _note_log_error(res, ev)
            if ev.get("text"):
                res["last_error"] = ev.get("text")
    elif ev.get("type") == "error" or ev.get("error"):
        _note_log_error(res, ev)
        res["last_error"] = _extract_error_message(ev)


def _read_copilot_event(res, ev, texts, first_quota):
    t = ev.get("type")
    if t == "assistant.message":
        c = (ev.get("data") or {}).get("content")
        if c:
            res["final"] = c
            texts.append(c)
    elif t == "result":
        res["ok"] = ev.get("exitCode") == 0
    elif t == "error" or "error" in (t or ""):
        _note_log_error(res, ev)


def _read_codex_event(res, ev, texts, first_quota):
    t = ev.get("type")
    if t == "thread.started":
        _note_session_id(res, ev.get("thread_id"))
    if t == "item.completed":
        item = ev.get("item") or {}
        if item.get("type") == "agent_message" and item.get("text"):
            res["final"] = item["text"]
            texts.append(item["text"])
    elif t == "turn.completed":
        res["ok"] = True
    elif t in {"turn.failed", "error"} or "error" in (t or ""):
        res["ok"] = False
        _note_log_error(res, ev)


def _read_agent_sdk_event(res, ev, texts, first_quota):
    t = ev.get("type")
    if t == "AssistantMessage":
        for block in ev.get("content") or []:
            if isinstance(block, dict) and block.get("text"):
                res["final"] = block["text"]
                _note_result(res, res["final"])
                texts.append(block["text"])
    elif t == "result":
        res["ok"] = not ev.get("is_error")
        if isinstance(ev.get("total_cost_usd"), (int, float)):
            res["cost_usd"] = float(ev["total_cost_usd"])
        credit = ev.get("credit_error")
        if credit:
            _note_credit_exhausted(res, credit)
            res["last_error"] = str(credit)
        elif ev.get("is_error"):
            errs = ev.get("errors") or []
            _note_log_error(res, {"error": "; ".join(map(str, errs)) or ev.get("result") or "error"})


def _read_kilo_event(res, ev, texts, first_quota):
    if ev.get("type") == "text" and (ev.get("part") or {}).get("type") == "text":
        res["terminal_report"] = ev["part"].get("text") or ""
    _note_session_id(res, ev.get("sessionID"))
    if ev.get("type") == "error":
        _note_log_error(res, ev)
        res["last_error"] = _extract_error_message(ev)
    elif ev.get("type") == "step_finish":
        # kilo-auto/free is stateless per invocation: each `kilo run`
        # is a fresh routing decision across the free pool, so the
        # model actually used is the signal for whether a quota hit
        # reflects one underlying free model being rate-limited
        # rather than the whole account/pool (mahler#141).
        model = ((ev.get("part") or {}).get("model") or {}).get("modelID")
        if model:
            res["model"] = model
    else:
        texts.extend(_collect_text(ev))


def _read_agy_event(res, ev, texts, first_quota):
    if ev.get("event") == "result":
        r = ev.get("result") or {}
        res["final"] = r.get("response")
        res["ok"] = r.get("status") == "SUCCESS"
        if not res["ok"]:
            _note_log_error(res, r)
    elif ev.get("event") == "step_update":
        su = ev.get("step_update") or {}
        if su.get("text_delta"):
            texts.append(su["text_delta"])


def _read_kiro_event(res, ev, texts, first_quota):
    # ACP v2 events (verified 2026-10-01): runStarted, metadata,
    # sessionUpdate (agent_message_chunk), runError, runFinished.
    data = ev.get("data") or {}
    if data.get("sessionId"):
        res["session_id"] = data["sessionId"]
    t = ev.get("type")
    if t == "sessionUpdate":
        update = data.get("update") or {}
        if update.get("sessionUpdate") == "agent_message_chunk":
            content = update.get("content") or {}
            if content.get("type") == "text" and content.get("text"):
                texts.append(content["text"])
    elif t == "runFinished":
        res["final"] = data.get("finalText")
        res["ok"] = data.get("status") == "success"
        if data.get("stopReason") == "error" or data.get("status") != "success":
            msg = data.get("stopReason") or data.get("message")
            if msg:
                res["last_error"] = msg
    elif t == "runError":
        res["ok"] = False
        msg = data.get("message") or json.dumps(data)
        res["last_error"] = msg
        _note_log_error(res, ev)


def _vibe_text(content):
    if isinstance(content, str):
        return [content] if content.strip() else []
    out = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, str) and b.strip():
                out.append(b)
            elif isinstance(b, dict) and b.get("type", "text") == "text" and b.get("text"):
                out.append(b["text"])
    return out


def _read_vibe_event(res, ev, texts, first_quota):
    # `--output streaming` is newline-delimited JSON; every record carries
    # sessionId (verified 2026-10-01, mahler#623). Tool "effect" records are
    # not text and are ignored. Exit codes are undocumented, so success is
    # left to the exit file rather than inferred here.
    _note_session_id(res, ev.get("sessionId"))
    t = ev.get("type")
    if t == "message" and ev.get("role") == "assistant":
        message = _vibe_text(ev.get("content"))
        res["terminal_report"] = "\n".join(message)
        texts.extend(message)
    elif t == "error":
        _note_log_error(res, ev)
        res["last_error"] = _extract_error_message(ev)


def _finish_log(res, texts, kind):
    joined = "".join(texts) if kind == "agy" else "\n".join(texts)
    # The last_text feeds handoff comments (GitHub) and the final text can land
    # in a NEEDS-YOU ping (ntfy), so credential-shaped strings that leaked into
    # the agent's own output are masked before anything sees them (issue #76).
    res["final"] = redact.redact(res["final"])
    res["results"] = [redact.redact(text) for text in res["results"]]
    res["last_text"] = redact.redact((res["final"] or joined)[-1500:])
    return res


_LOG_HANDLERS = {
    "claude": _read_claude_event,
    "agent-sdk": _read_agent_sdk_event,
    "cline": _read_cline_event,
    "copilot": _read_copilot_event,
    "codex": _read_codex_event,
    "kilo": _read_kilo_event,
    "agy": _read_agy_event,
    "kiro": _read_kiro_event,
    "vibe": _read_vibe_event,
}


def read_log(path, kind, model=None):
    """Summarise a run's stream-json log.

    Returns {'final': str|None, 'results': [str], 'ok': bool|None, 'usage': [(window, pct, resets)],
             'quota_hit': bool, 'credit_exhausted': bool, 'overage': bool,
             'retry_after': int|None,
             'last_text': str, 'terminal_report': str, 'model': str|None, 'session_id': str|None,
             'last_error': str|None, 'model_unavailable': bool,
             'auth_denied': bool,
             'num_turns': int|None,
             'tokens': {in, cached, out, reasoning},
             'cost_usd': float|None, 'credits': float|None, 'quota_used': dict,
             'requests': int|None, 'request_buckets': {day: {model: n}}|None,
             'request_coverage': 'complete'|'partial'|None, 'rate_limited': bool|None}
    Claude/SDK tool tails additionally expose tool_wait_pending, tool_wait_active,
    and tool_wait_killed when structured tool events provide verification evidence.
    Kilo/Cline only: `requests` counts step_start / iteration_start events
    (None = unknown or unsupported, never a fabricated zero); buckets key by UTC
    day and observed model, with "unknown" where timestamp/model are absent.
    Missing token usage is represented by None counts, never invented zeros.
    Results contain up to five redacted Claude CLI results or SDK assistant
    texts, each limited to its last 20,000 characters; final is unchanged.
    """
    res = {"final": None, "results": [], "ok": None, "usage": [], "quota_hit": False,
           "credit_exhausted": False, "overage": False,
           "retry_after": None, "last_text": "", "terminal_report": "",
           "model": model, "session_id": None,
           "last_error": None, "model_unavailable": False, "auth_denied": False,
           "tokens": dict.fromkeys(("in", "cached", "out", "reasoning")),
           "cost_usd": None, "credits": None, "quota_used": {}, "num_turns": None}
    from .run_usage import collect, finish_requests, new_requests, note_request
    res["_requests"] = new_requests()
    first_quota = {}
    if path is None:
        finish_requests(res, kind, False)
        return res
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        finish_requests(res, kind, False)
        return res
    handler = _LOG_HANDLERS.get(kind, _read_agy_event)
    texts = []
    tool_counts = {"calls": {}, "failed": 0}
    plain_report = []
    structured = False
    with fh:
        for line in fh:
            try:
                ev = json.loads(line)
            except ValueError:
                if line.lstrip().startswith("{"):
                    res["_requests"]["malformed"] += 1    # truncated JSON event
                plain_report.append(line)
                _read_plaintext(res, line, texts)
                continue
            structured = True
            if not isinstance(ev, dict):
                continue
            if kind in ("claude", "agent-sdk"):
                _note_verification_tools(res, ev, kind)
            if kind == "claude":
                message = ev.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, list) and ev.get("type") in ("assistant", "user"):
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        if ev["type"] == "assistant" and block.get("type") == "tool_use":
                            name = block.get("name")
                            if isinstance(name, str):
                                name = re.sub(r"[^A-Za-z0-9_.-]", "", name)[:40]
                                if name:
                                    calls = tool_counts["calls"]
                                    key = name if name in calls or len(calls) < 20 else "other"
                                    calls[key] = calls.get(key, 0) + 1
                        elif (ev["type"] == "user" and block.get("type") == "tool_result"
                              and block.get("is_error") is True):
                            tool_counts["failed"] += 1
            collect(res, ev, kind)
            note_request(res, ev, kind)
            handler(res, ev, texts, first_quota)
    finish_requests(res, kind, True)
    if kind == "claude" and (tool_counts["calls"] or tool_counts["failed"]):
        res["tool_counts"] = tool_counts
    res.pop("_verification_tools", None)
    res["terminal_report"] = redact.redact(
        res["final"] or res.get("terminal_report") or
        ("".join(plain_report) if not structured else ""))
    return _finish_log(res, texts, kind)


def resume_rejected(log):
    """Only explicit session lookup failures qualify, never generic agent errors."""
    error = log.get("last_error") or ""
    return bool(re.search(
        r"\b(?:session|conversation|thread)(?: (?:id|with id))?"
        r"(?: ['\"]?[a-zA-Z0-9_-]+['\"]?)? (?:was |has )?"
        r"(?:not found|expired|does not exist)\b|"
        r"\bno (?:conversation|session|thread) found\b",
        error, re.IGNORECASE))


MAX_LESSON_REPORT = 20


def lessons_report(text):
    """Optional `LESSONS: lesson-a, lesson-b` line (last wins) -> (names, ignored).
    Bounded and shape-checked; never changes the STATUS contract. Whether a name
    was really exposed is decided at finalization against the launch inventory."""
    import re
    for line in reversed((text or "").splitlines()):
        line = line.strip().strip("`*_~")
        if line.upper().startswith("LESSONS:"):
            parts = [p.strip().strip("`*_~ ") for p in line.split(":", 1)[1].split(",")]
            parts = [p for p in parts if p and p.lower() != "none"]
            names, ignored = [], 0
            for p in parts[:MAX_LESSON_REPORT]:
                if re.fullmatch(r"lesson-[a-z0-9-]{1,57}", p) and p not in names:
                    names.append(p)
                else:
                    ignored += 1
            return names, ignored + max(0, len(parts) - MAX_LESSON_REPORT)
    return [], 0


# A recipe's own STATUS template echoed back (#2218): a placeholder where the template
# puts it, or nothing but one. Angle brackets elsewhere are real text (#2387).
_TEMPLATE_REST = re.compile(
    r"\[<category>\]"
    r"|(?:\[credentials\] )?<the (?:single )?question\b[^<>]*>"
    r"|(?:desktop gate: GATE-DENIED |CI-RETRY |two failed approaches: )?"
    r"<(?:one-line summary\b[^<>]*|handoff summary|reason|evidence)>")
_BARE_PLACEHOLDER = re.compile(r"<(?!redacted>)[^<>]{2,}>")


def status_line(text):
    """Last `STATUS: ...` line an agent printed -> (verb, rest) or (None, None)."""
    for line in reversed((text or "").splitlines()):
        line = line.strip().strip("`*_~")
        if line.upper().startswith("STATUS:"):
            body = line.split(":", 1)[1].strip()
            verb, _, rest = body.partition(" ")
            rest = rest.strip()
            bare = rest.strip("`*_~. ")
            if _TEMPLATE_REST.match(rest.lstrip("`*_~ ")) or _BARE_PLACEHOLDER.fullmatch(bare):
                continue
            return verb.strip("`*_~").upper(), rest
    return None, None
