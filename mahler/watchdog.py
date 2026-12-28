"""Process health and lease heartbeats for the runs that are already going.

Every tick looks at each active run: is its process still there, does it
still hold the lease, is it making progress, is it still inside its quota
(DESIGN D8). A run that fails any of those is asked to stop; when its
process is gone, finalize.py turns what it left into a handoff.
"""

import os
import json
from datetime import timedelta
from time import sleep

from . import config, platforms, router, runner
from .finalize import finalize, cancel_fallback_verify
from .ledger import iso, parse
from .usage import record_claude_usage

STOP_NOW = ("parked", "handoff")                     # no grace period
KILL_POLL_SECONDS = 0.1
KILL_POLLS = 20                                      # 2 seconds in total


def watchdog(ctx):
    led, now = ctx.led, ctx.led.now()
    for run in led.active_runs():
        try:
            _watch_one(ctx, run, now)
        except Exception as e:      # one bad row must not disarm the watchdog
            try:
                ref = f"{run['project']}#{run['number']} run {run['id']}"
            except Exception:
                ref = "<unreadable run row>"
            ctx.say(f"watchdog: skipped {ref} — {e!r}")


def _watch_one(ctx, run, now):
    led = ctx.led
    pol = ctx.policy(run["project"])
    if led.get_kv(f"fallback_verify:{run['id']}"):
        if ctx.dry_run:
            return
        ours = led.resume_lease(run["project"], run["number"], f"run:{run['id']}",
                                run["epoch"], pol["auto_lease_minutes"],
                                max_parallel=pol.get("max_parallel"))
        record = json.loads(led.get_kv(f"fallback_verify:{run['id']}"))
        if (not ours or run["yield_at"] != record.get("yield_at")
                or run["stop_reason"] != record.get("stop_reason")
                or run["status"] == "stopping" and record.get("status") != "stopping"):
            cancel_fallback_verify(ctx, run)
        else:
            result = runner.poll_verify_in_worktree(record)
            if result is None and now.timestamp() < record["deadline"]:
                return
            if result is not True:
                cancel_fallback_verify(ctx, run)
        finalize(ctx, run)
        return
    # A crash can leave the initial row without the launch result. Give an
    # in-progress launch its normal startup grace, then reclaim its slot.
    incomplete = any(key in run.keys() and not run[key]
                     for key in ("pid", "log_path", "status_path"))
    if incomplete:
        if now - parse(run["started_at"]) <= timedelta(minutes=pol["startup_timeout_minutes"]):
            return
        if not ctx.dry_run:
            runner.kill(run["pid"])
            runner.reap_run(run["id"])
            runner.reap_run_worktree(ctx, run)
            runner.cleanup_cli_state(ctx, run["project"], run["id"])
        finalize(ctx, run)
        return
    if not runner.alive(run["pid"]):
        _finish_dead(ctx, run)
        return
    if run["status"] == "stopping":
        if not ctx.dry_run:
            runner.kill(run["pid"])              # asked nicely last tick
            if _wait_gone(run["pid"]):
                _finish_dead(ctx, run)           # don't hold the slot a tick longer
                return
            runner.reap_run(run["id"])
            runner.reap_run_worktree(ctx, run)
            runner.cleanup_cli_state(ctx, run["project"], run["id"])
        return
    holder = f"run:{run['id']}"
    still_ours = led.resume_lease(run["project"], run["number"], holder, run["epoch"],
                                  pol["auto_lease_minutes"],
                                  max_parallel=pol.get("max_parallel"))
    reason = None
    if run["yield_at"]:
        if ctx.cfg["platforms"][run["platform"]]["kind"] == "claude":
            yield_file = os.path.join(config.RUNS_DIR, str(run["id"]), "yield")
            if not os.path.exists(yield_file):
                config.ensure_private_dir(os.path.dirname(yield_file))
                with open(yield_file, "w") as fh:
                    fh.write("")
                os.chmod(yield_file, 0o600)
        preset = run["stop_reason"]
        grace = timedelta(seconds=0 if preset in STOP_NOW else pol["yield_grace_seconds"])
        if now >= parse(run["yield_at"]) + grace:
            reason = preset or "preempted"
    elif not still_ours:
        reason = "lost-lease"
    if not reason:
        reason = _health(ctx, run, pol, now)
    if reason:
        stop(ctx, run, reason)


def _wait_gone(pid):
    """Whether a killed process disappears within a short, bounded wait."""
    for _ in range(KILL_POLLS):
        if not runner.alive(pid):
            return True
        sleep(KILL_POLL_SECONDS)
    return not runner.alive(pid)


def _finish_dead(ctx, run):
    """Account for a run whose process is gone."""
    # The shell is gone, but a child can outlive it: a SIGTERM that lands
    # while the agent is blocked in a syscall is only acted on later, if
    # at all (mahler#12). Nothing of a run may outlive the run.
    if not ctx.dry_run:
        runner.kill(run["pid"])
        runner.reap_run(run["id"])
        try:
            runner.reap_run_worktree(ctx, run)
        except Exception as e:
            ctx.say(f"{run['project']}#{run['number']}: run {run['id']}: "
                    f"worktree process cleanup failed (deferred to janitor) — {e!r}")
    try:
        finalize(ctx, run)
    finally:
        # Only after finalize, which may still read the CLI state.
        if not ctx.dry_run:
            runner.cleanup_cli_state(ctx, run["project"], run["id"])


def _log_idle(run, now):
    """(idle seconds, log size) for a run's own output.

    The agent log exists once the agent command starts (after any setup step).
    While a build's setup step runs it doesn't exist yet; setup.log is then the
    progress signal, so a slow dependency install isn't mistaken for a hung
    run. When not even setup.log exists, nothing has started: return
    (None, None) and let the caller apply the startup rule to the run's age.
    """
    if not run["log_path"]:
        return None, None
    try:
        st = os.stat(run["log_path"])
        return now.timestamp() - st.st_mtime, st.st_size
    except OSError:
        setup = os.path.join(os.path.dirname(run["log_path"]), "setup.log")
        try:
            return now.timestamp() - os.stat(setup).st_mtime, None
        except OSError:
            return None, None


def _health(ctx, run, pol, now):
    pconf = ctx.cfg["platforms"].get(run["platform"])
    if now - parse(run["started_at"]) > timedelta(minutes=pol["run_timeout_minutes"]):
        return "timeout"
    idle, size = _log_idle(run, now)
    if idle is None:
        # Nothing was ever written — the run never got going. Seen when a
        # macOS permission dialog blocks the agent at startup (mahler#12).
        idle = (now - parse(run["started_at"])).total_seconds()
        if idle > pol["startup_timeout_minutes"] * 60:
            return "silent"
    else:
        if size == 0 and idle > pol["startup_timeout_minutes"] * 60:
            # The log exists but is empty long after the agent command started.
            return "silent"
        if idle > pol["progress_timeout_minutes"] * 60:
            return "hung"
    if not pconf:
        return None                 # no config left to read quota from
    if pconf["kind"] == "claude":
        log = platforms.read_log(run["log_path"], "claude")
        record_claude_usage(ctx, log["usage"], platform=run["platform"])
        if log["overage"]:
            ctx.say(f"#{run['number']}: {run['platform']} started drawing paid extra usage — stopping")
            kv_key = f"overage:{run['id']}"
            if not ctx.led.get_kv(kv_key):
                ctx.led.set_kv(kv_key, "1")
                ctx.ping(f"Mahler: {run['platform']} run drawing paid extra usage",
                         f"Run {run['id']} on {run['platform']} reported isUsingOverage — stopped "
                         "at once so nothing autonomous eats into paid overage (DESIGN D8).",
                         run["project"], run["number"], priority="high", tags="warning")
            return "quota"
        if log["quota_hit"]:
            return "quota"
    claude_lines = ctx.burst_lines if pconf.get("kind") == "claude" else None
    stamped = run["burst_lines"] if "burst_lines" in run.keys() else None
    if pconf.get("kind") == "claude" and stamped:
        # Only windows lifted at launch are retained; a session burst must
        # never lift the weekly reserve. Current lines may be higher still.
        retained = {}
        for window, launch_lines in json.loads(stamped).items():
            current = router.effective_lines(ctx.led, run["platform"], pconf,
                                             window, claude_lines)
            retained[window] = tuple(max(a, b) for a, b in zip(current, launch_lines))
        group = pconf.get("quota_group", run["platform"])
        current_burst = router.platform_burst(run["platform"], pconf, claude_lines) or {}
        claude_lines = {group: {**current_burst, **retained}}
    state, detail = router.usage_state(ctx.led, run["platform"], pconf,
                                        burst_lines=claude_lines)
    if state == "hard":
        ctx.say(f"#{run['number']}: {run['platform']} over its hard line ({detail})")
        return "quota"
    return None


def stop(ctx, run, reason):
    ctx.say(f"{run['project']}#{run['number']}: stopping run {run['id']} ({reason})")
    if ctx.dry_run:
        return
    cancel_fallback_verify(ctx, run)
    ctx.led.update_run(run["id"], status="stopping", stop_reason=reason)
    runner.terminate(run["pid"])
    runner.reap_run(run["id"])
    runner.reap_run_worktree(ctx, run)


def request_stop(ctx, run, reason):
    """Ask a run to stop at the next watchdog pass (sync uses this)."""
    if not ctx.dry_run:
        ctx.led.update_run(run["id"], yield_at=iso(ctx.led.now()), stop_reason=reason)
