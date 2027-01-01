"""One tick: watchdog → GitHub sync → lease expiry → usage → schedule → labels.

Run every 60s by launchd (through launcher/mahler-launcher). An exclusive
flock makes overlapping ticks exit at once — agents outlive the tick that
launched them, exactly as in dispatch.

This module is the entry only: each pass it calls lives in its own module
(mahler#70) — watchdog.py, sync.py, finalize.py, ship.py, tick.py, usage.py.
"""

import contextlib
import errno
import json
import fcntl
import os
import re
import subprocess
import sys
import signal
import threading
import time
import uuid

from . import atlas, backup, capacity, ci_duration, config, digest, failures, handoff, host_pressure, janitor, notify, platform_audit, practices_audit, review_stall
from .console import outbox
from . import board_events, trello_poll
from .gh import project_client, GHError
from .ledger import iso, parse
from datetime import timedelta
from .finalize import ensure_needs_you_comments, recheck_blocked
from .ship import ship
from .sync import close_finished_parents, inspect_dependency_cycles, mirror_labels, sync
from .tick import expire, notice_burst_override_expiry, notify_closed_blockers, queue_maintenance, retry_unpushed_work, reconcile_priority_boost, schedule
from .usage import compute_burst, refresh_usage
from .watchdog import watchdog
from .warmup import relearn, relearn_due, warmup_pass
from . import plan_check, post_merge, resets, ship_reserve, tick_health


class Ctx:
    def __init__(self, cfg, led, dry_run=False, hot_hold=True):
        self.cfg, self.led, self.dry_run, self.hot_hold = cfg, led, dry_run, hot_hold
        self.lines = []
        self.unreadable_projects = set()   # mahler#2085: skipped this tick (TCC / unmounted)
        self.holds = []
        self.passes_filed = set()  # projects with a pass filed (or dry-run queued) this tick
        self._gh = {}
        self._labels = {}          # (project, number) -> labels from this tick's sync
        self._scorecard_rows = None
        self.burst_lines = None    # D23: set by compute_burst during this tick
        self.capacity = capacity.Observer(self)   # mahler#734: this tick's waiting work
        self.ship_reservation = None   # D63: what `schedule` held back for `ship`
        self.tick_health = None
        self.merge_requested = False   # the current project already asked for a merge

    @property
    def scorecard_rows(self):
        from . import scorecard
        if self._scorecard_rows is None:
            self._scorecard_rows = scorecard.table(self.led, self.cfg)
        return self._scorecard_rows

    def policy(self, project):
        return config.project_policy(self.cfg, project)

    def gh(self, project):
        pol = self.policy(project)
        repo = pol["repo"]
        if repo not in self._gh:
            self._gh[repo] = project_client(self.cfg, pol)
            self._gh[repo].rate_ledger = self.led
        return self._gh[repo]

    def say(self, msg):
        if "GitHub API backoff until " in msg:
            msg = "GitHub API backoff until " + msg.split("GitHub API backoff until ", 1)[1]
            if msg in self.lines:
                return
        self.lines.append(msg)

    def hold(self, kind, **data):
        self.holds.append({"kind": kind, **data})

    def url(self, project, number):
        return f"https://github.com/{self.policy(project)['repo']}/issues/{number}"

    def _console_url(self, project, number):
        """The deep link into the console for one item (mahler#257): when
        `serve.public_url` is set, a needs-you ping opens the console on that
        item in Triage; otherwise the click stays the GitHub issue."""
        base = (self.cfg.get("serve") or {}).get("public_url") or ""
        if base:
            return f"{base.rstrip('/')}/#needs/{project}/{number}"
        return self.url(project, number)

    def card_boundary(self):
        """True when item transitions are announced by the Handoff board instead."""
        try:
            return config.trello_policy(self.cfg) is not None
        except Exception:  # noqa: BLE001 — a bad Trello table must not silence nothing else
            return False

    def ping(self, title, message="", project=None, number=None, priority="default",
             tags="", console=False, card=False):
        if self.dry_run:
            return False
        if card and self.card_boundary():
            return False      # #1878: the Handoff pass pings on entry to Stuck / Your move
        click = self._console_url(project, number) if (console and project) else \
            (self.url(project, number) if project else None)
        return notify.send(self.cfg, title, message,
                           click=click,
                           priority=priority, tags=tags)


def take_lock(path=None):
    path = path or config.LOCK_PATH
    config.ensure_private_dir(config.STATE)   # 0700, even if created loose earlier (#75)
    fh = open(path, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.chmod(path, 0o600)                 # creation is umask-masked (#75)
    except BlockingIOError:
        fh.close()
        return None
    except BaseException:
        fh.close()
        raise
    return fh


def take_trello_poll_lock():
    """Own lock so the 15 s poller never contends with a running tick."""
    return take_lock(config.TRELLO_POLL_LOCK_PATH)


def take_outbox_lock():
    """Held for one outbox drain. The kernel drops it when the process dies, so
    whoever holds it knows a row still marked `sending` was interrupted."""
    return take_lock(config.OUTBOX_LOCK_PATH)


class PassBudgetExceeded(BaseException):
    """Escape per-item Exception handlers so an exhausted pass really yields."""

    def __init__(self, operation=""):
        self.operation = operation
        super().__init__(
            f"pass budget exhausted in {operation}" if operation
            else "pass budget exhausted"
        )


# mahler#2073: SIGALRM only unwinds a pass whose syscall returns. A call parked
# in the kernel (a blocked open() on a stuck path) never does, and the tick then
# holds tick.lock forever. This guard thread watches the innermost pass deadline
# and, HARD_STALL_GRACE seconds past it, pings the owner and exits the process so
# the kernel drops the lock and launchd starts a fresh tick.
HARD_STALL_GRACE = 120
STALL_EXIT_CODE = 75            # EX_TEMPFAIL: the launcher treats it as a host fault (host_stall), not a failed tick
_hard = {"deadline": None, "name": None}


def _stall_guard(cfg, stop, *, poll=5.0, exit_fn=os._exit, clock=time.monotonic):
    while not stop.wait(poll):
        deadline, name = _hard["deadline"], _hard["name"]
        if deadline is None or clock() < deadline:
            continue
        msg = (f"tick stalled past its budget in pass={name}; exiting so launchd "
               f"restarts the tick and tick.lock is released (mahler#2073)")
        try:
            print(msg, flush=True)
            print(msg, file=sys.stderr, flush=True)
        except Exception:               # noqa: BLE001 — the exit must still happen
            pass
        try:
            notify.send(cfg, "Mahler tick was stuck — restarted it",
                        f"Pass {name} never returned; the tick exited to free its lock.",
                        tags="warning")
        except Exception:               # noqa: BLE001
            pass
        exit_fn(STALL_EXIT_CODE)
        return


def start_stall_guard(cfg, **kw):
    """Start the guard; returns the Event that stops it."""
    stop = threading.Event()
    threading.Thread(target=_stall_guard, args=(cfg, stop), kwargs=kw,
                     name="mahler-stall-guard", daemon=True).start()
    return stop


SKIPPED = object()
# Passes still admitted once the whole-tick budget is spent (record_holds and
# capacity flush are not passes; health finalization runs in main_tick).
ESSENTIAL_PASSES = frozenset({"watchdog", "ship", "handoff.reconcile", "dependency_cycles"})


def _skip_over_budget(ctx, name):
    health = getattr(ctx, "tick_health", None)
    if not isinstance(health, tick_health.TickHealth) or name.split(":")[0] in ESSENTIAL_PASSES:
        return False
    if not health.over_budget(ctx.cfg):
        return False
    health.skipped.append(name)
    return True


@contextlib.contextmanager
def _timed(ctx, name):
    """Charge the block's wall-clock seconds to `name`, even when it raises."""
    health = getattr(ctx, "tick_health", None)
    if not isinstance(health, tick_health.TickHealth):
        yield
        return
    started = tick_health.pass_now()
    try:
        yield
    finally:
        try:
            health.timed(name, tick_health.pass_now() - started)
        except Exception as exc:        # noqa: BLE001 — telemetry must not break a tick
            tick_health.log_failure(exc)


def run_pass(ctx, name, action, *, budget=300, reap=True, propagate=False):
    """Run one conductor pass under its budget and record how long it took.

    Seconds are summed by pass name, failed and timed-out calls included.
    A nested watchdog call counts under `watchdog` and also inside its caller,
    so the per-pass figures can add up to more than the tick total.
    """
    if _skip_over_budget(ctx, name):
        return SKIPPED
    with _timed(ctx, name):
        return _bounded_pass(ctx, name, action, budget, reap, propagate)


def _bounded_pass(ctx, name, action, budget, reap, propagate):
    """Bound a main-thread conductor pass without a competing ledger thread.

    SIGALRM unwinds the pass (including subprocess.run's child cleanup), then
    restores the caller's timer. The handler reports stack locations only,
    never argv, frame locals or credentials.
    """
    started = time.monotonic()
    if reap and started - getattr(ctx, '_last_watchdog', started) >= 60:
        run_pass(ctx, 'watchdog', lambda: watchdog(ctx), reap=False)
    previous = signal.getsignal(signal.SIGALRM)
    def stalled(signum, frame):
        operation = f"{frame.f_code.co_name}:{frame.f_lineno}" if frame else 'unknown'
        caller = frame
        while caller:
            if caller.f_globals.get('__name__', '').startswith('mahler.'):
                operation += f" via {caller.f_globals['__name__']}.{caller.f_code.co_name}:{caller.f_lineno}"
            caller = caller.f_back
            if caller and caller.f_code.co_name == '_bounded_pass':
                break
        msg = f"tick stalled: pass={name} elapsed={time.monotonic() - started:.1f}s operation={operation}"
        ctx.say(msg)
        print(msg, flush=True)
        raise PassBudgetExceeded(operation)
    signal.signal(signal.SIGALRM, stalled)
    old_timer = signal.setitimer(signal.ITIMER_REAL, budget)
    outer_hard = dict(_hard)
    _hard.update(deadline=started + budget + HARD_STALL_GRACE, name=name)
    failed = False
    try:
        return action()
    except PassBudgetExceeded as exc:
        failed = True
        health = getattr(ctx, "tick_health", None)
        if isinstance(health, tick_health.TickHealth):
            try:
                health.stalled(name, exc.operation)
            except Exception as telemetry_exc:
                health.valid = False
                tick_health.log_failure(telemetry_exc)
        if propagate:
            raise GHError(f"{name}: pass budget exhausted") from None
    except Exception as exc:
        failed = True
        if propagate:
            raise
        ctx.say(f"{name}: pass failed — {exc}")
    finally:
        _hard.update(outer_hard)
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if old_timer[0]:
            signal.setitimer(signal.ITIMER_REAL,
                            max(.001, old_timer[0] - (time.monotonic() - started)),
                            old_timer[1])
        if name == 'watchdog':
            ctx._last_watchdog = time.monotonic()
        if failed and reap:
            run_pass(ctx, 'watchdog', lambda: watchdog(ctx), reap=False)


def trello_poll_fallback(ctx):
    if ctx.dry_run or not ctx.cfg.get("trello"):
        return
    now = ctx.led.now()
    due = ctx.led.get_kv("trello_poll_fallback_due")
    if due and parse(due) > now:
        return
    ctx.led.set_kv("trello_poll_fallback_due", iso(now + timedelta(minutes=10)))
    trello_poll.poll(ctx)


def tick(ctx):
    started = time.monotonic()
    try:
        return _tick(ctx)
    finally:
        if not ctx.dry_run:
            try:
                ctx.led.set_kv("last_tick_seconds", str(time.monotonic() - started))
            except Exception as e:  # noqa: BLE001 — telemetry must not break a tick
                ctx.say(f"couldn't record tick duration: {e}")


def _tick(ctx):
    notice_burst_override_expiry(ctx)
    if ctx.dry_run:
        ctx.tick_id = None
    else:
        try:
            ctx.tick_id = int(ctx.led.get_kv("host_problem_tick") or 0) + 1
            ctx.led.set_kv("host_problem_tick", str(ctx.tick_id))
        except Exception as e:                 # noqa: BLE001 — telemetry must not stop a tick
            ctx.tick_id = f"unpersisted:{uuid.uuid4().hex}"
            ctx.say(f"couldn't record host-problem tick: {e}")
    ctx.holds = []
    ctx._scorecard_rows = None
    ctx._volume_probe_seconds = 0
    ctx._volume_failed = False
    with _timed(ctx, "project_access"):
        projects = [p for p in config.enabled_projects(ctx.cfg) if _project_ok(ctx, p)]
    run_pass(ctx, "host_pressure", lambda: host_pressure.evaluate(
        ctx, ctx._volume_probe_seconds, ctx._volume_failed))
    run_pass(ctx, "reconcile_priority_boost", lambda: reconcile_priority_boost(ctx))
    run_pass(ctx, "trello_poll", lambda: trello_poll_fallback(ctx))
    run_pass(ctx, "board_events.route_pending", lambda: board_events.route_pending(ctx))
    run_pass(ctx, "outbox.drain", lambda: outbox.drain(ctx))
    # D23: compute burst lines before the watchdog examines running runs.
    run_pass(ctx, "compute_burst", lambda: compute_burst(ctx, projects))
    run_pass(ctx, "watchdog", lambda: watchdog(ctx), reap=False)
    for p in projects:
        try:
            if run_pass(ctx, f"sync:{p['name']}", lambda: sync(ctx, p["name"]),
                        propagate=True) is SKIPPED:
                continue
        except Exception as e:
            ctx.say(f"{p['name']}: GitHub sync failed — {e}")
            _sync_access_result(ctx, p, e)
        else:
            _sync_access_result(ctx, p)
    run_pass(ctx, "watchdog", lambda: watchdog(ctx), reap=False)
    run_pass(ctx, "failures.backfill", lambda: failures.backfill(ctx, projects))
    run_pass(ctx, "needs_you.backfill", lambda: ensure_needs_you_comments(ctx, projects))
    for p in projects:
        run_pass(ctx, f"plan_check.comments:{p['name']}",
                 lambda name=p["name"]: plan_check.flush_project(ctx, name))
    run_pass(ctx, "expire", lambda: expire(ctx))
    run_pass(ctx, "recheck_blocked", lambda: recheck_blocked(ctx, projects))
    run_pass(ctx, "close_finished_parents", lambda: close_finished_parents(ctx, projects))
    run_pass(ctx, "dependency_cycles",
             lambda: inspect_dependency_cycles(ctx, config.enabled_projects(ctx.cfg)))
    run_pass(ctx, "closed_blockers", lambda: notify_closed_blockers(ctx))
    if ctx.led.paused():
        ctx.say("paused — not starting anything (mahler resume)")
        ctx.hold("paused")
        capacity.of(ctx).observe_paused(projects)
    else:
        run_pass(ctx, "refresh_usage", lambda: refresh_usage(ctx, projects))
        run_pass(ctx, "resets.spend_banked", lambda: resets.spend_banked(ctx, projects))
        try:
            if relearn_due(ctx.led):
                run_pass(ctx, "relearn", lambda: relearn(ctx))          # mahler#536: daily learned-warm-up data pass
        except Exception as e:
            ctx.say(f"warmup relearn failed — {e}")
        run_pass(ctx, "warmup_pass", lambda: warmup_pass(ctx))
        run_pass(ctx, "queue_maintenance", lambda: queue_maintenance(ctx, projects))
        run_pass(ctx, "platform_audit.queue", lambda: platform_audit.queue(ctx, projects))
        run_pass(ctx, "practices_audit.queue", lambda: practices_audit.queue(ctx, projects))
        run_pass(ctx, "ci_duration.check", lambda: ci_duration.check(ctx, projects))
        run_pass(ctx, "retry_unpushed_work", lambda: retry_unpushed_work(ctx, projects))
        run_pass(ctx, "schedule", lambda: schedule(ctx, projects))
    with _timed(ctx, "record_holds"):
        record_holds(ctx)
    # The durable timer represents a continuous scheduler stall.  Shipping also
    # refreshes it after creating a new capacity wait, but paused ticks skip
    # shipping and must still clear an episode once their non-slot hold is
    # recorded.  Doing this at the scheduler boundary also covers project pauses
    # and any other tick where the in-flight conjunction disappears.
    for p in projects:
        run_pass(ctx, f"review_stall.refresh:{p['name']}",
                 lambda name=p["name"]: review_stall.refresh(ctx, name))
    if not ctx.led.paused():
        run_pass(ctx, "ship", lambda: ship(ctx, projects))
        # D63: slots held for a fix or review that `ship` didn't start go back
        # to the sorts and plan-checks that waited for them, this same tick.
        if run_pass(ctx, "schedule.backfill", lambda: ship_reserve.backfill(ctx)) is True:
            record_holds(ctx)
        run_pass(ctx, "post_merge.advance", lambda: post_merge.advance(ctx, projects))
    run_pass(ctx, "handoff.reconcile", lambda: handoff.reconcile(ctx, projects))
    with _timed(ctx, "capacity.flush"):
        capacity.of(ctx).flush()
    from . import github_wait_status
    for p in projects:
        run_pass(ctx, f"github_wait_status:{p['name']}",
                 lambda: github_wait_status.reconcile(ctx, p["name"]))
    for p in projects:
        run_pass(ctx, f"mirror_labels:{p['name']}", lambda: mirror_labels(ctx, p["name"]))
    if not ctx.dry_run:
        for p in config.enabled_projects(ctx.cfg):     # backups run even while paused
            for spec in p.get("backups") or []:
                try:
                    run_pass(ctx, "backup.run", lambda: backup.run(ctx, p["name"], spec))
                except Exception as e:
                    ctx.say(f"{p['name']}: backup failed — {e}")
        try:
            run_pass(ctx, "backup.run_ledger", lambda: backup.run_ledger(ctx))                     # mahler#533: also while paused
        except Exception as e:
            ctx.say(f"mahler: ledger backup failed — {e}")
    run_pass(ctx, "digest.maybe_send", lambda: digest.maybe_send(ctx))                  # informational: also runs while paused
    run_pass(ctx, "atlas.maybe_scan", lambda: atlas.maybe_scan(ctx), budget=30)   # mahler#1532: hourly, also while paused
    run_pass(ctx, "janitor.maybe_run", lambda: janitor.maybe_run(ctx))                  # daily sweep (mahler#7): also while paused
    run_pass(ctx, "watchdog", lambda: watchdog(ctx), reap=False)
    health = getattr(ctx, "tick_health", None)
    if isinstance(health, tick_health.TickHealth) and health.skipped:
        ctx.say("tick over budget: skipped " + ", ".join(health.skipped))
    return ctx.lines


def _sync_access_result(ctx, project, error=None):
    """Alert once per repository-access outage, surviving ticks and restarts."""
    if ctx.dry_run:
        return
    name = project["name"]
    key = f"sync_access:{name}"
    try:
        previous = ctx.led.get_kv(key)
        if error is None:
            if previous:
                ctx.led.set_kv(key, "")
            return
        state = json.loads(previous) if previous else {"failures": 0, "notified": False}
        matching = re.search(
            r"\bHTTP\s+404\b|\bnot found\b|\bcould not resolve to a repository\b",
            str(error), re.IGNORECASE)
        state["failures"] = min(2, state["failures"] + 1) if matching else 0
        alert = state["failures"] == 2 and not state["notified"]
        if alert:
            state["notified"] = True
        # Latch before attempting delivery, so a failed notification cannot
        # repeatedly ping on each tick. Only successful sync re-arms it.
        ctx.led.set_kv(key, json.dumps(state))
        if alert:
            ctx.ping(f"{name}: GitHub repository unreachable",
                     f"Cannot sync {project['repo']} for two consecutive ticks. "
                     "Check the project's GitHub login and repository access.",
                     tags="warning")
    except Exception:  # diagnostics must never block another project's sync
        ctx.say(f"{name}: could not record or notify GitHub access outage")


def record_holds(ctx):
    """Diagnostic writes must never prevent shipping or the rest of a tick."""
    if ctx.dry_run:
        return
    try:
        ctx.led.set_kv("schedule_holds", json.dumps({
            "at": iso(ctx.led.now()), "holds": ctx.holds[:200]}))
    except Exception as e:
        ctx.say(f"couldn't record schedule holds — {e}")


_ACCESS_ERRNOS = (errno.EPERM, errno.EACCES, errno.EINTR)
_ACCESS_TEXT = re.compile(r"operation not permitted|permission denied|interrupted system call",
                          re.IGNORECASE)
GIT_PROBE_TIMEOUT = 5


def _unmounted_volume(path):
    parts = os.path.abspath(path).split(os.sep)
    if len(parts) > 2 and parts[1] == "Volumes" and parts[2]:
        return not os.path.exists("/Volumes/" + parts[2])
    return False


def _check_dir(path):
    """Return (reason, detail) or None when `path` is readable."""
    if _unmounted_volume(path):
        return "unmounted", "volume not mounted"
    probe = path
    while probe and not os.path.exists(probe) and os.path.dirname(probe) != probe:
        probe = os.path.dirname(probe)
    try:
        os.listdir(probe)
    except OSError as e:
        if e.errno in _ACCESS_ERRNOS:
            return "permission_denied", e.strerror or str(e)
        return "unmounted", str(e)
    return None


def _check_git(path):
    try:
        r = subprocess.run(["git", "-C", path, "rev-parse", "--git-dir"],
                           capture_output=True, text=True, timeout=GIT_PROBE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return "timeout", f"git timed out after {GIT_PROBE_TIMEOUT}s"
    except OSError as e:
        if e.errno in _ACCESS_ERRNOS:
            return "permission_denied", e.strerror or str(e)
        return None
    if r.returncode != 0 and _ACCESS_TEXT.search(r.stderr or ""):
        return "permission_denied", (r.stderr or "").strip()
    return None


def _access_failures(p):
    from .runner import worktree_root
    failures = []
    for path in (p["path"], worktree_root(p)):
        bad = _check_dir(path)
        if bad is None and path == p["path"]:
            bad = _check_git(path)
        if bad:
            failures.append((path, *bad))
    return failures


_CAUSE_TEXT = {
    "unmounted": "volume not mounted",
    "permission_denied": "permission denied",
    "timeout": "timed out",
}


def _path_access_result(ctx, p, failures):
    """Latch one alert per outage and one on recovery (KV `path_access:<name>`)."""
    if ctx.dry_run:
        return
    name = p["name"]
    key = f"path_access:{name}"
    try:
        previous = ctx.led.get_kv(key)
        if not failures:
            if previous:
                ctx.led.set_kv(key, "")
                ctx.ping(f"{name}: paths readable again",
                         "Project path and worktree root are accessible again.",
                         priority="default", tags="white_check_mark")
            return
        if previous:
            return
        ctx.led.set_kv(key, json.dumps({"paths": [f[0] for f in failures]}))
        lines = [f"{path}: {_CAUSE_TEXT.get(reason, reason)}" for path, reason, _ in failures]
        hints = []
        if any(f[1] == "unmounted" for f in failures):
            hints.append("A drive appears to be unmounted.")
        if any(f[1] != "unmounted" for f in failures):
            hints.append("This usually means macOS Full Disk Access / removable-volume "
                         "permission was revoked for the daemon (launcher's /bin/sh).")
        ctx.ping(f"{name}: project paths unreadable",
                 "; ".join(lines) + ". " + " ".join(hints) + " Skipping this project until fixed.",
                 priority="high", tags="warning")
    except Exception:  # diagnostics must never block another project
        ctx.say(f"{name}: could not record or notify path access outage")


def _project_ok(ctx, p):
    if not p.get("repo") or not p.get("path"):
        ctx.say(f"{p['name']}: needs both repo and path in config")
        return False
    started = time.monotonic()
    try:
        failures = _access_failures(p)
    except Exception as e:  # noqa: BLE001 — one project's probe must not break the tick
        ctx._volume_failed = True
        ctx.say(f"{p['name']}: access check failed ({e}) — skipping")
        ctx.unreadable_projects.add(p["name"])
        return False
    finally:
        ctx._volume_probe_seconds = max(getattr(ctx, "_volume_probe_seconds", 0),
                                        time.monotonic() - started)
    if failures:
        ctx._volume_failed = True
    _path_access_result(ctx, p, failures)
    if failures:
        ctx.unreadable_projects.add(p["name"])
        ctx.say(f"{p['name']}: " + "; ".join(
            f"{path} {_CAUSE_TEXT.get(r, r)} ({d})" for path, r, d in failures) + " — skipping")
        return False
    if not os.path.isdir(os.path.join(p["path"], ".git")):
        ctx.say(f"{p['name']}: {p['path']} not reachable (drive unmounted?) — skipping")
        return False
    return True


def main_tick(cfg, led, dry_run=False, hot_hold=True):
    lock = take_lock()
    if lock is None:
        print("mahler: another tick is running; exiting")
        return 0
    guard = start_stall_guard(cfg)
    try:
        health = None
        if not dry_run:
            try:
                health = tick_health.TickHealth()
                health.start(led)
            except Exception as exc:
                tick_health.log_failure(exc)
        completed = False
        try:
            ctx = Ctx(cfg, led, dry_run=dry_run, hot_hold=hot_hold)
            ctx.tick_health = health
            tick(ctx)
            # Inspect the breaker before closing the ledger. CLI returns this code
            # to the stable launcher even when all tick passes survived.
            from .launch_health import tick_exit_code
            rc = tick_exit_code(led)
            completed = True
        finally:
            if health is not None and health.valid:
                try:
                    health.finish(cfg, led, completed)
                except Exception as exc:
                    tick_health.log_failure(exc)
            led.close()
        for line in ctx.lines:
            print(line)
        sys.stdout.flush()
        return rc
    finally:
        guard.set()
        lock.close()
