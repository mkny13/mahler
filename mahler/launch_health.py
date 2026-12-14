"""Persistent launch circuit breakers; canaries use the normal routing/lease gates."""

import json
import os
import re
import tempfile
import subprocess
from datetime import timedelta
from pathlib import Path

from . import config, version, runner, waits
from .ledger import iso, parse
from .redact import redact

CANARY_INTERVAL = timedelta(minutes=30)
AWAITING_SELF_UPDATE = object()


def exact_live(sha, *, timeout=5, env=None):
    """Return a live artifact, AWAITING_SELF_UPDATE, or None.

    Observe $MAHLER_HOME/app, never the task checkout or known_good alone.
    launch_ok and the installed HEAD must agree on one full lowercase SHA,
    which must equal the requested merge SHA or contain it (git merge-base
    --is-ancestor exits zero). The installed bin/mahler version must exit zero,
    with launch_ok unchanged afterwards. Descendants count because the daemon
    pins a known-good commit and advances in jumps.
    """
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        return None
    home = Path(config.STATE)
    app = home / "app"
    marker = home / "launch_ok"
    try:
        proven = marker.read_text().strip()
        if not re.fullmatch(r"[0-9a-f]{40}", proven):
            return None
        child_env = dict(os.environ if env is None else env)
        child_env.pop("PYTHONPATH", None)
        child_env["MAHLER_HOME"] = str(home)
        child_env["MAHLER_VERSION_NO_FETCH"] = "1"
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=app,
                              env=child_env, capture_output=True, text=True, timeout=timeout)
        if head.returncode:
            return None
        head = head.stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            return None
        awaiting = False
        if head != proven:
            # The daemon checks out the next commit before _record_launch_ok
            # rewrites launch_ok atomically after a successful canary, so HEAD
            # and launch_ok briefly disagree during the swap. Updates can jump
            # past the requested merge, so a descendant also means to defer.
            if head != sha:
                contains = subprocess.run(["git", "merge-base", "--is-ancestor", sha, head],
                                          cwd=app, env=child_env, capture_output=True,
                                          timeout=timeout)
                if contains.returncode:
                    return None
            awaiting = True
        elif proven != sha:
            contains = subprocess.run(["git", "merge-base", "--is-ancestor", sha, proven],
                                      cwd=app, env=child_env, capture_output=True,
                                      timeout=timeout)
            if contains.returncode:
                if contains.returncode != 1:
                    return None
                ahead = subprocess.run(["git", "merge-base", "--is-ancestor", proven, sha],
                                       cwd=app, env=child_env, capture_output=True,
                                       timeout=timeout)
                if ahead.returncode:
                    return None
                awaiting = True
        health = subprocess.run([str(app / "bin" / "mahler"), "version"], cwd=app,
                                env=child_env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=timeout)
        if health.returncode == 0 and marker.read_text().strip() == proven:
            return AWAITING_SELF_UPDATE if awaiting else f"mahler:{proven}"
    except (OSError, subprocess.SubprocessError):
        pass
    return None


BLOCKER_CODES = ("self_update_bad_sha", "self_update_launch_breaker",
                 "self_update_ci_failed", "self_update_gate_rejected")
_GATE_REJECTIONS = (("rejected", "tests_failed"), ("blocked", "tests_failed_restore_failed"))
_LOG_TAIL_BYTES = 65536
_FAILED = {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR"}
_OK = {"SUCCESS", "SKIPPED", "NEUTRAL"}


class Observation:
    """kind: proof | pending | blocker | unavailable; codes are fixed tokens."""

    def __init__(self, kind, code, summary, artifact=""):
        self.kind, self.code, self.summary, self.artifact = kind, code, summary, artifact

    def __repr__(self):
        return f"Observation({self.kind}, {self.code})"


def _full(value):
    return bool(re.fullmatch(r"[0-9a-f]{40}", value or ""))


def _ancestor(app, sha, other, timeout):
    try:
        return subprocess.run(["git", "merge-base", "--is-ancestor", sha, other], cwd=app,
                              capture_output=True, timeout=timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _relevant(app, sha, candidate, timeout):
    return _full(candidate) and (candidate == sha or _ancestor(app, sha, candidate, timeout))


def _ci_candidate(app, sha, timeout):
    """Pin CI to a containing installed/fetched candidate, never a moving ref."""
    if not app.is_dir():
        return sha
    candidate = sha
    for ref in ("HEAD", "refs/remotes/origin/main"):
        try:
            result = subprocess.run(
                ["git", "rev-parse", "--verify", ref + "^{commit}"], cwd=app,
                capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            continue
        observed = result.stdout.strip() if result.returncode == 0 else ""
        if _relevant(app, candidate, observed, timeout):
            candidate = observed
    return candidate


def ci_state(checks):
    """Classify rollup-style checks: 'pending', 'failure', 'success' or 'unavailable'."""
    names = {}
    for c in checks or []:
        if not isinstance(c, dict):
            return "unavailable"
        name = c.get("name") or c.get("context") or ""
        if "context" in c and "name" not in c:
            state = str(c.get("state") or "").upper()
            outcome = ("PENDING" if state in ("PENDING", "EXPECTED", "") else
                       "SUCCESS" if state == "SUCCESS" else "ERROR")
        elif str(c.get("status") or "").upper() != "COMPLETED":
            outcome = "PENDING"
        else:
            outcome = str(c.get("conclusion") or "").upper()
            outcome = outcome if outcome in _OK or outcome in _FAILED else "PENDING"
        names.setdefault(name, []).append(outcome)
    if not names:
        return "pending"  # checks not yet registered for the commit
    if any("PENDING" in o for o in names.values()):
        return "pending"
    # A same-named success supersedes an earlier failed attempt.
    if any(not any(x in _OK for x in o) for o in names.values()):
        return "failure"
    return "success"


def _gate_rejection(home, app, sha, timeout):
    """Candidate of the newest launcher decision about sha, if it is a gate rejection."""
    try:
        with open(home / "logs" / "update.log", "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - _LOG_TAIL_BYTES))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        fields = dict(f.split("=", 1) for f in line.split()[1:] if "=" in f)
        if not {"candidate", "outcome", "reason"} <= fields.keys():
            continue
        if _relevant(app, sha, fields["candidate"], timeout):
            return ((fields["outcome"], fields["reason"]) in _GATE_REJECTIONS
                    and (fields["candidate"], fields["reason"]))
    return None


def observe_self_update(led, sha, *, project=None, timeout=5, env=None, ci=None):
    """One decision rule for self-host live/smoke observation (DESIGN D11).

    Elapsed time never fails a check. Returns an Observation: 'proof' only when
    exact_live proves launch; 'blocker' only for confirmed current causes
    (rollback exclusion, relevant open breaker, launcher gate rejection, red CI
    for a verified containing candidate); otherwise 'pending'/'unavailable'.
    `ci` optionally accepts a pinned full candidate SHA and returns its checks.
    """
    if not _full(sha):
        return Observation("unavailable", "observation_unavailable", "merge SHA malformed")
    home = Path(config.STATE)
    app = home / "app"
    short = sha[:7]
    try:
        try:
            bad = (home / "bad_sha").read_text().strip()
        except OSError:
            bad = ""
        if bad == sha:
            return Observation("blocker", "self_update_bad_sha",
                               f"rollback excluded {short}: self-update skips it")
        for scope in [None] + ([project] if project else []):
            try:
                state = _read(led, _key(scope), None)
            except ValueError:
                state = None
            # Persisted records survive expiry to schedule recovery canaries;
            # only the retry hold used by allowed() is a current blocker.
            if state and led.now() < parse(state["retry_at"]):
                sig = redact(str(state.get("signature", "")) if isinstance(state, dict) else "")[:120]
                return Observation(
                    "blocker", "self_update_launch_breaker",
                    f"launch breaker open ({'global' if scope is None else 'project'}): {sig}")
        rejected = _gate_rejection(home, app, sha, timeout)
        if rejected:
            return Observation("blocker", "self_update_gate_rejected",
                               f"launcher gate rejected candidate {rejected[0][:7]} ({rejected[1]})")
        artifact = exact_live(sha, timeout=timeout, env=env)
        awaiting = artifact is AWAITING_SELF_UPDATE
        state = None
        if ci is not None:
            candidate = _ci_candidate(app, sha, timeout)
            short = candidate[:7]
            try:
                state = ci_state(ci(candidate))
            except Exception as exc:
                return Observation("unavailable", "observation_unavailable",
                                   f"CI observation unavailable: {type(exc).__name__}")
            if state == "failure":
                return Observation("blocker", "self_update_ci_failed", f"CI failed for {short}")
            if state == "unavailable":
                return Observation("unavailable", "observation_unavailable",
                                   "CI observation unavailable: malformed")
        if isinstance(artifact, str) and artifact:
            return Observation("proof", "launch_proven", "launch proven", artifact)
        if state == "pending":
            return Observation("pending", "ci_pending", f"awaiting CI for {short}")
        return Observation("pending", "awaiting_launch_proof" if awaiting else "awaiting_update",
                           "awaiting daemon self-update" if awaiting else "daemon not yet updated")
    except Exception as exc:
        return Observation("unavailable", "observation_unavailable",
                           f"observation unavailable: {type(exc).__name__}")


def self_update_blocker(led, sha, *, timeout=5):
    """Short, secret-free reason the daemon has not yet proven launch at `sha`.

    Diagnostic only: names which state keeps exact_live at AWAITING_SELF_UPDATE
    (installed checkout not yet proven by a launch, skipped bad_sha, open launch
    breaker). It never grants live proof.
    """
    home = Path(config.STATE)

    def short(v):
        return (v or "unknown")[:7]

    def read(name):
        try:
            v = (home / name).read_text().strip()
            return v if re.fullmatch(r"[0-9a-f]{40}", v) else None
        except OSError:
            return None
    head = None
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=home / "app",
                           capture_output=True, text=True, timeout=timeout)
        head = r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        pass
    proven, bad = read("launch_ok"), read("bad_sha")
    parts = []
    if bad == sha:
        parts.append("merge SHA is in bad_sha; self-update skips it")
    if head and head != proven:
        parts.append(f"installed {short(head)} but launch_ok {short(proven)}: "
                     "no launch has proven the new checkout")
    elif head and head != sha:
        parts.append(f"installed {short(head)} has not advanced to the merge")
    try:
        rows = led.con.execute("SELECT key, value FROM kv WHERE key LIKE 'launch_broken%'").fetchall()
        open_keys = [r[0] for r in rows if r[1] and r[1] != "null"]
    except Exception:
        open_keys = []
    if open_keys:
        parts.append("launch breaker open: " + ", ".join(sorted(open_keys)))
    return "; ".join(parts) or "daemon not yet updated"


def _head():
    ok, sha = version._git(["rev-parse", "HEAD"], config.REPO_ROOT)
    if not ok or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("could not read the running app's full HEAD SHA")
    return sha


def _record_launch_ok(ctx):
    """Persist launch evidence without turning a successful launch into a failure."""
    try:
        # Only the daemon's own checkout may vouch for a launch; a task
        # worktree running the tests must never become "launch-proven".
        if Path(config.REPO_ROOT).resolve() != (Path(config.STATE) / "app").resolve():
            return
        sha = _head()
        path = Path(config.STATE) / "launch_ok"
        try:
            if path.read_text().strip() == sha:
                return
        except FileNotFoundError:
            pass
        with tempfile.NamedTemporaryFile(mode="w", dir=config.STATE,
                                         prefix=".launch_ok.", delete=False) as fh:
            tmp = fh.name
            try:
                fh.write(sha + "\n")
                fh.flush()
                os.fsync(fh.fileno())
                os.replace(tmp, path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
    except Exception as e:
        ctx.say(f"Could not record launch_ok: {redact(str(e))}")


def tick_exit_code(led):
    """Ask the stable launcher to restore a different, launch-proven commit."""
    if not _read(led, _key(), None):
        return 0
    try:
        good = (Path(config.STATE) / "launch_ok").read_text().strip()
        if re.fullmatch(r"[0-9a-f]{40}", good) and good != _head():
            return 3
    except (OSError, ValueError):
        pass
    return 0


def signature(error):
    line = redact(str(error)).splitlines()[0] if str(error) else ""
    line = re.sub(r"(?:[A-Za-z]:[\\/]|[~/]|\.{1,2}/|(?:[\w.-]+/)+)[^\s'\"<>]+", "<path>", line)
    line = re.sub(r"\b[0-9a-fA-F]{7,40}\b", "<sha>", line)
    line = re.sub(r"\d+", "#", line)
    return f"{type(error).__name__}: {line}"[:500]


def _read(led, key, default):
    return json.loads(led.get_kv(key) or json.dumps(default))


def _key(project=None):
    return "launch_broken" + (f":{project}" if project else "")


def allowed(ctx, project, number, consume=False):
    """Reserve at most one canary per scope, only immediately before an attempt."""
    led = ctx.led
    states = [(key, _read(led, key, None)) for key in (_key(), _key(project))]
    for key, state in states:
        if state and led.now() < parse(state["retry_at"]):
            ctx.hold("launch_broken", project=project, number=number,
                     signature=state["signature"], until=state["retry_at"],
                     scope="global" if key == _key() else "project")
            return False
    if consume and not ctx.dry_run:
        for key, state in states:
            if state:
                state["retry_at"] = iso(led.now() + CANARY_INTERVAL)
                led.set_kv(key, json.dumps(state))
    return True


def is_transient(error):
    """Host flakiness (EINTR on a loaded external volume): never a launch incident."""
    return (isinstance(error, (runner.TransientGitError, runner.TransientClonePreflightError))
            or getattr(error, "transient", False) is True
            or "interrupted system call" in str(error).lower())


def failed(ctx, project, number, run_id, error):
    led = ctx.led
    if is_transient(error):
        return False
    sig = signature(error)
    failures = _read(led, "launch_failures", [])
    clone = isinstance(error, runner.ClonePreflightError) or (
        isinstance(error, runner.GitError)
        and str(error).startswith("git fetch ")
        and any(message in str(error).lower() for message in
                ("fatal: invalid path", "fatal: not a git repository",
                 "fatal: bad config", "fatal: unable to read config")))
    transient_fetch = (isinstance(error, runner.GitError)
                       and str(error).startswith("git fetch ")
                       and runner.is_transient_git_error(error))
    failures.append(dict(signature=sig, project=project, number=number, clone=clone,
                         at=iso(led.now()), run=run_id))
    failures = failures[-50:]
    led.set_kv("launch_failures", json.dumps(failures))
    successes = _read(led, "launch_successes", {})
    global_matches = [f for f in failures if f["signature"] == sig
                      and f["run"] > successes.get("global", 0)]
    local_matches = [f for f in failures if f["signature"] == sig
                     and f["project"] == project
                     and f["run"] > successes.get(f"project:{project}", 0)]
    incident = _read(led, _key(project), None)
    clone_incident = clone and (
        isinstance(error, runner.ClonePreflightError)
        or (incident and incident.get("clone"))
        or len({f["number"] for f in local_matches if f.get("clone")}) >= 2)
    if clone_incident:
        # Discount only provisional counts belonging to this matching incident.
        for match in local_matches:
            item_key = f"launch_fails:{project}#{match['number']}"
            count = _read(led, item_key, None)
            if count and count.get("sig") == sig:
                led.set_kv(item_key, "")
                waiting = waits.load(led, project, match["number"])
                item = led.item(project, match["number"])
                if waiting and waiting["cause"] == "launch" and item["state"] == "waiting":
                    led.set_state(project, match["number"], waiting["resume"], "clone incident")
                    waits.clear(led, project, match["number"])
        scope, matches = project, local_matches
    elif clone or transient_fetch:
        return False  # provisional item failure; never trip the global breaker
    elif len({(f["project"], f["number"]) for f in global_matches if not f.get("clone")}) >= 2:
        scope, matches = None, global_matches
    elif len(local_matches) >= 3:
        scope, matches = project, local_matches
    else:
        return
    key = _key(scope)
    if _read(led, key, None):
        return bool(clone_incident)  # failed canary retains incident and notification dedupe
    state = dict(signature=sig, since=matches[0]["at"], clone=bool(clone_incident),
                 sha=version._short_head(config.REPO_ROOT),
                 retry_at=iso(led.now() + CANARY_INTERVAL))
    led.set_kv(key, json.dumps(state))
    led.event("launch_broken", scope, detail=state)
    ctx.ping(f"Mahler can't launch any runs: {sig}" if scope is None else
             f"Mahler can't launch runs in {project}: {sig}",
             "Launches paused; one canary will be tried every 30 minutes.",
             priority="high" if scope is None else "default")
    ctx.hold("launch_broken", project=project, number=number, signature=sig,
             until=state["retry_at"], scope="global" if scope is None else "project")
    return bool(clone_incident)


def _resume_parked(ctx, project, sig):
    """Resume items this project's launch incident parked (same signature), by ledger state."""
    from . import sync
    led = ctx.led
    for row in led.items(project, ["parked"]):
        number = row["number"]
        try:
            rec = json.loads(led.get_kv(f"launch_fails:{project}#{number}") or "null")
        except ValueError:
            rec = None
        last = led.q1("SELECT detail FROM events WHERE project=? AND number=? AND kind='state' "
                      "ORDER BY id DESC LIMIT 1", (project, number))
        if not (isinstance(rec, dict) and rec.get("sig") == sig
                and "launch failed" in ((last and last["detail"]) or "")):
            continue
        sync.resume_item(led, project, number, f"launch recovered: {sig}"[:200])
        led.event("launch_item_recovered", project, number,
                  json.dumps(dict(project=project, number=number, signature=sig)))


def succeeded(ctx, project, run_id):
    _record_launch_ok(ctx)
    led = ctx.led
    successes = _read(led, "launch_successes", {})
    successes.update({"global": run_id, f"project:{project}": run_id})
    led.set_kv("launch_successes", json.dumps(successes))
    for scope in (None, project):
        key = _key(scope)
        state = _read(led, key, None)
        if state:
            led.set_kv(key, "null")
            led.event("launch_recovered", scope, detail=state)
            if scope is not None and state.get("signature"):
                _resume_parked(ctx, project, state["signature"])
            ctx.ping("Mahler launches recovered" if scope is None else
                     f"Mahler launches recovered in {project}", state["signature"])
