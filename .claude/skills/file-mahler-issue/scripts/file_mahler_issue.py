#!/usr/bin/env python3
"""File one correctly-formed Mahler issue (standard library only).

Resolves repo, scope label and GitHub identity from Mahler's own config.toml
(local, or over SSH), checks access, duplicates, labels, body format and
public-repo hygiene, then files via `mahler add` or `gh issue create`.

Exit codes: 0 filed / existing issue returned, 1 error (nothing filed),
2 likely duplicates found, 3 public-repo content check failed.
"""
import argparse
import difflib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_ACCOUNT = "personal"
GH_IDENTITY_VARS = ("GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN", "GH_HOST")
WRITE_PERMS = {"WRITE", "MAINTAIN", "ADMIN", "TRIAGE", "READ"}  # READ may file on public repos
ALLOWED_SPECIAL = {"type:goal", "size:m"}
RECENT_DAYS = 90


class Stop(Exception):
    def __init__(self, msg, code=1):
        super().__init__(msg)
        self.code = code


def run(cmd, env=None, input=None):
    return subprocess.run(cmd, capture_output=True, text=True, env=env, input=input)


# ---- configuration -------------------------------------------------------

def load_config(path, ssh_host):
    p = Path(path or os.environ.get("MAHLER_CONFIG")
             or Path.home() / ".mahler" / "config.toml").expanduser()
    if p.is_file():
        return tomllib.loads(p.read_text())
    ssh_host = ssh_host or os.environ.get("MAHLER_SSH_HOST")
    if ssh_host:
        r = run(["ssh", ssh_host, "cat ~/.mahler/config.toml"])
        if r.returncode == 0 and r.stdout.strip():
            return tomllib.loads(r.stdout)
        raise Stop(f"could not read Mahler config over ssh from {ssh_host}")
    raise Stop("no Mahler config found (set MAHLER_CONFIG, --config or --ssh-host)")


def project_policy(cfg, name):
    pol = {**(cfg.get("defaults") or {}), **cfg.get("projects", {}).get(name, {})}
    if not pol.get("repo"):
        known = ", ".join(sorted(cfg.get("projects", {}))) or "none"
        raise Stop(f"unknown project {name!r} (known: {known}); nothing filed")
    return pol


def gh_account(pol):
    if pol.get("gh_account"):
        return pol["gh_account"]
    accts = pol.get("accounts")
    if accts:
        return accts[0]
    return pol.get("account") or DEFAULT_ACCOUNT


def gh_env(cfg, pol):
    env = dict(os.environ)
    acct = gh_account(pol)
    acct_env = (cfg.get("accounts", {}).get(acct) or {}).get("env") or {}
    for var in GH_IDENTITY_VARS:
        env.pop(var, None)
        if var in acct_env:
            env[var] = os.path.expanduser(str(acct_env[var]))
    return env


# ---- gh helpers ----------------------------------------------------------

def gh_json(args, env, what):
    r = run(["gh", *args], env=env)
    if r.returncode != 0:
        raise Stop(f"{what} failed: {r.stderr.strip() or r.stdout.strip()}")
    try:
        return json.loads(r.stdout or "null")
    except ValueError:
        raise Stop(f"{what} returned unreadable output")


def check_repo(repo, env, account):
    r = run(["gh", "repo", "view", repo, "--json",
             "nameWithOwner,isPrivate,viewerPermission"], env=env)
    if r.returncode != 0:
        raise Stop(f"identity {account!r} cannot access {repo}: "
                   f"{r.stderr.strip()}; nothing filed")
    info = json.loads(r.stdout)
    perm = (info.get("viewerPermission") or "").upper()
    if perm not in WRITE_PERMS or (info.get("isPrivate") and perm == "READ"):
        raise Stop(f"identity {account!r} has {perm or 'no'} permission on {repo} "
                   "and cannot file issues; nothing filed")
    return info


def find_duplicates(repo, title, env):
    rows = gh_json(["issue", "list", "-R", repo, "--state", "all", "--search", title,
                    "--limit", "30", "--json", "number,title,state,url,closedAt"],
                   env, "duplicate search") or []
    cutoff = datetime.now(timezone.utc) - timedelta(days=RECENT_DAYS)
    want = set(re.findall(r"\w+", title.lower()))
    out = []
    for row in rows:
        if str(row.get("state", "")).upper() == "CLOSED":
            closed = row.get("closedAt")
            try:
                when = datetime.fromisoformat(closed.replace("Z", "+00:00"))
            except (AttributeError, ValueError):
                when = None
            if when and when < cutoff:
                continue
        have = set(re.findall(r"\w+", row["title"].lower()))
        jac = len(want & have) / max(1, len(want | have))
        ratio = difflib.SequenceMatcher(None, title.lower(), row["title"].lower()).ratio()
        if jac >= 0.5 or ratio >= 0.7:
            out.append(row)
    return out


# ---- validation ----------------------------------------------------------

def check_labels(requested, pol):
    labels = []
    if pol.get("scope") == "label" and pol.get("scope_label"):
        labels.append(pol["scope_label"])
    for label in requested:
        if label.startswith("mahler:"):
            raise Stop(f"label {label!r} is reserved for Mahler-managed state")
        if re.match(r"(size|type):", label) and label not in ALLOWED_SPECIAL:
            raise Stop(f"label {label!r} is not allowed: leave size and type off "
                       "(only type:goal and size:m are allowed)")
        if label not in labels:
            labels.append(label)
    return labels


def verify_labels_exist(repo, labels, env):
    rows = gh_json(["label", "list", "-R", repo, "--limit", "500", "--json", "name"],
                   env, "label lookup") or []
    have = {r["name"] for r in rows}
    missing = [x for x in labels if x not in have]
    if missing:
        raise Stop(f"label(s) not found on {repo}: {', '.join(missing)}; nothing filed")


def check_body(body):
    problems = []
    if not re.search(r"^## Problem\b", body, re.M):
        problems.append("missing '## Problem' section")
    m = re.search(r"^## Done when\b(.*?)(?=^## |\Z)", body, re.M | re.S)
    if not m or not re.search(r"^\s*- \[[ xX]\] \S", m.group(1), re.M):
        problems.append("'## Done when' needs checkable '- [ ]' items")
    if not re.search(r"^## (What is already known|Notes)\b", body, re.M):
        problems.append("missing '## What is already known' (or '## Notes') section")
    if problems:
        raise Stop("issue body not in the required format: " + "; ".join(problems))


PUBLIC_PATTERNS = [
    # Conservative candidates, not a claim to recognize every person's name.
    ("personal name", r"\b[A-Z][a-z]+(?:[’'−-][A-Z]?[a-z]+)*(?:[ \t]+[A-Z][a-z]+(?:[’'−-][A-Z]?[a-z]+)*)+\b"),
    ("street address", r"(?i:\b\d{1,6}[ \t]+(?:[\w.-]+[ \t]+){1,6}"
                       r"(?:street|st|avenue|ave|road|rd|lane|ln|drive|dr|court|ct|"
                       r"boulevard|blvd|way|place|pl|terrace|ter|circle|cir)\b\.?)"),
    ("credential", r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|sk-[A-Za-z0-9_-]{20,}"
                   r"|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}"
                   r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
                   r"|(?i:\b(?:token|secret|password|passwd|api[_-]?key)\b\s*[:=]\s*\S{6,})"),
    ("private address", r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}"
                        r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
                        r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3})\b"),
    ("private host", r"\b[\w-]+(?:\.[\w-]+)*\.(?:local|internal|lan|ts\.net|home\.arpa)\b"),
    ("local path", r"(?:/Users/|/home/)[\w.-]+|~/\.(?:ssh|aws|gnupg|config/gh)\b"),
    ("personal contact", r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b|\b\+?\d{1,2}[ -.]?\(?\d{3}\)?[ -.]\d{3}[ -.]\d{4}\b"),
]


def scan_public(text):
    hits = []
    for kind, pat in PUBLIC_PATTERNS:
        for m in re.finditer(pat, text):
            hits.append((kind, m.group(0)[:4] + "…" if kind == "credential" else m.group(0)))
    return hits


# ---- filing --------------------------------------------------------------

def state_path(arg):
    return Path(arg or os.environ.get("MAHLER_FILE_ISSUE_STATE")
                or Path.home() / ".cache" / "file-mahler-issue" / "state.json").expanduser()


def load_state(p):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return {}


def save_state(p, state):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state))


def mahler_runner(project_ssh, config_path=None):
    """Return a callable that runs `mahler ...`, or None when unavailable."""
    if shutil.which("mahler"):
        def local(args, env):
            # The CLI has no --config option: it reads MAHLER_HOME/config.toml.
            # Isolate its state too, without changing HOME (account paths use it).
            source = Path(config_path or os.environ.get("MAHLER_CONFIG")
                          or Path.home() / ".mahler/config.toml").expanduser()
            with tempfile.TemporaryDirectory(prefix="file-mahler-issue-") as home:
                target = Path(home) / "config.toml"
                target.touch(mode=0o600)
                target.write_bytes(source.read_bytes())
                return run(["mahler", *args], env={**env, "MAHLER_HOME": home})
        return local
    host = project_ssh or os.environ.get("MAHLER_SSH_HOST")
    if host and run(["ssh", host, "command -v mahler"]).returncode == 0:
        return lambda args, env: run(["ssh", host, shlex.join(["mahler", *args])])
    return None


def parse_url(out):
    m = re.search(r"https://\S+/issues/\d+", out)
    return m.group(0) if m else None


def file_issue(args, cfg, pol):
    repo, account = pol["repo"], gh_account(pol)
    env = gh_env(cfg, pol)
    info = check_repo(repo, env, account)
    body = Path(args.body_file).read_text() if args.body_file else args.body or ""
    check_body(body)
    labels = check_labels(args.label or [], pol)
    verify_labels_exist(repo, labels, env)

    if not info.get("isPrivate"):
        print(f"WARNING: {repo} is PUBLIC; issue text will be world-readable.",
              file=sys.stderr)
        hits = scan_public(args.title + "\n" + body)
        if hits and not args.acknowledge_public:
            for kind, text in hits:
                print(f"  possible {kind}: {text}", file=sys.stderr)
            raise Stop("public-repo content check failed; remove the above or, after "
                       "review, pass --acknowledge-public", 3)

    key = hashlib.sha256("\0".join([repo, args.title, body]).encode()).hexdigest()
    sp = state_path(args.state_file)
    state = load_state(sp)
    if state.get(key, {}).get("url"):
        print(state[key]["url"])
        return 0

    dups = find_duplicates(repo, args.title, env)
    pending = state.get(key, {}).get("pending")
    if pending:  # retry after a partial failure: adopt the issue if it landed
        for d in dups:
            if d["title"] == args.title and str(d["state"]).upper() == "OPEN":
                state[key] = {"url": d["url"]}
                save_state(sp, state)
                print(d["url"])
                return 0
    elif dups and not args.allow_duplicate:
        print("Likely duplicates:", file=sys.stderr)
        for d in dups:
            print(f"  #{d['number']} [{d['state']}] {d['title']} {d['url']}", file=sys.stderr)
        raise Stop("rerun with --allow-duplicate if filing anyway is intended", 2)
    if args.check_only:
        print("no duplicates found" if not dups else "duplicates listed above")
        return 0

    state[key] = {"pending": True}
    save_state(sp, state)
    mahler = mahler_runner(args.ssh_host, args.config)
    if mahler:
        cmd = ["add", args.project, args.title, "--body", body]
        for lab in args.label or []:
            cmd += ["--label", lab]
        r = mahler(cmd, env)
    else:
        cmd = ["gh", "issue", "create", "-R", repo, "--title", args.title,
               "--body", body]
        for lab in labels:
            cmd += ["--label", lab]
        r = run(cmd, env=env)
    url = parse_url(r.stdout) if r.returncode == 0 else None
    if not url:
        raise Stop(f"filing failed ({r.stderr.strip() or r.stdout.strip() or 'no URL'}); "
                   "a retry will not create a second issue")
    state[key] = {"url": url}
    save_state(sp, state)
    print(url)
    return 0


def remote_file(args, host):
    """Run the same helper beside its config and credentials, never copy them here.

    Pass source and request on stdin so neither secrets from config nor issue
    text become SSH command arguments. Retry state also belongs to that host.
    """
    request = vars(args).copy()
    request["body"] = (Path(args.body_file).read_text()
                       if args.body_file else args.body)
    request.update(body_file=None, config=None, ssh_host=None, state_file=None)
    source = Path(__file__).read_text().rsplit('if __name__ == "__main__":', 1)[0]
    source += "\nargs = argparse.Namespace(**" + repr(request) + ")\n"
    source += """
try:
    cfg = load_config(None, None)
    sys.exit(file_issue(args, cfg, project_policy(cfg, args.project)))
except Stop as e:
    print(f"file-mahler-issue: {e}", file=sys.stderr)
    sys.exit(e.code)
"""
    result = run(["ssh", host, "python3 -"], input=source)
    print(result.stdout, end="")
    print(result.stderr, end="", file=sys.stderr)
    return result.returncode


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--project", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--body")
    ap.add_argument("--body-file")
    ap.add_argument("--label", action="append")
    ap.add_argument("--config")
    ap.add_argument("--ssh-host")
    ap.add_argument("--state-file")
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--allow-duplicate", action="store_true")
    ap.add_argument("--acknowledge-public", action="store_true")
    args = ap.parse_args(argv)
    try:
        config_path = Path(args.config or os.environ.get("MAHLER_CONFIG")
                           or Path.home() / ".mahler/config.toml").expanduser()
        host = args.ssh_host or os.environ.get("MAHLER_SSH_HOST")
        if not config_path.is_file() and host:
            return remote_file(args, host)
        cfg = load_config(args.config, args.ssh_host)
        pol = project_policy(cfg, args.project)
        return file_issue(args, cfg, pol)
    except Stop as e:
        print(f"file-mahler-issue: {e}", file=sys.stderr)
        return e.code


if __name__ == "__main__":
    sys.exit(main())
