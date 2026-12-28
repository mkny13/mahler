"""Watchdog: stuck starts and runs that outlive their shell (mahler#12)."""

import copy
import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

# Imported first: it repoints config.RUNS_DIR, so a later import (from a setUp,
# say) would undo setUpModule's patch for the rest of the module (mahler#2345).
import tests
from mahler import config, finalize, janitor, router, runner, scheduler, usage, watchdog
from mahler.ledger import Ledger, iso

NOW = datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)



def setUpModule():
    # Synthetic ledger ids must never select real host processes.
    tmp = unittest.enterModuleContext(tempfile.TemporaryDirectory())
    unittest.enterModuleContext(mock.patch.object(config, "RUNS_DIR", tmp))
    unittest.enterModuleContext(mock.patch.object(runner, "find_run_processes",
                                                 return_value=[]))


def read(path):
    with open(path) as fh:
        return fh.read().strip()


def ctx_for():
    led = Ledger(":memory:", clock=lambda: NOW)
    return scheduler.Ctx(config.DEFAULTS, led, dry_run=False)


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.ctx = ctx_for()
        self.pol = config.project_policy(config.DEFAULTS, "x")
        self.log = tempfile.NamedTemporaryFile(delete=False)
        self.log.close()
        self.addCleanup(os.unlink, self.log.name)

    def health(self, minutes_ago, content=b""):
        with open(self.log.name, "wb") as fh:
            fh.write(content)
        t = (NOW - timedelta(minutes=minutes_ago)).timestamp()
        os.utime(self.log.name, (t, t))
        run = {"started_at": iso(NOW - timedelta(minutes=minutes_ago)),
               "log_path": self.log.name, "platform": "cline-free", "number": 1}
        return watchdog._health(self.ctx, run, self.pol, NOW)

    def test_empty_log_past_the_startup_limit_is_silent(self):
        self.assertEqual(self.health(11), "silent")

    def test_empty_log_inside_the_startup_limit_is_fine(self):
        self.assertIsNone(self.health(5))

    def test_output_means_the_startup_check_is_over(self):
        self.assertIsNone(self.health(11, b'{"type":"agent_event"}\n'))
        self.assertEqual(self.health(21, b'{"type":"agent_event"}\n'), "hung")

    def test_silent_is_not_the_items_fault(self):
        self.assertIn("silent", finalize.NO_ATTEMPT)

    def test_overage_stops_the_run_and_holds_all_claude_platforms(self):
        # mahler#136: isUsingOverage true means paid extra usage — stop at once,
        # and because usage is mirrored across claude platforms, both claude and
        # claude-opus (kind: claude) must read hard afterwards.
        ev = json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed_warning", "rateLimitType": "seven_day", "utilization": 0.75,
            "isUsingOverage": True, "resetsAt": 1789462800, "unifiedWindows": {
                "five_hour": {"utilization": 0.25, "resetsAt": 1789257600},
                "seven_day": {"utilization": 0.75, "resetsAt": 1789462800}}}}).encode() + b"\n"
        with open(self.log.name, "wb") as fh:
            fh.write(ev)
        run = {"id": 42, "started_at": iso(NOW - timedelta(minutes=1)),
               "log_path": self.log.name, "platform": "claude", "project": "x", "number": 1}
        with mock.patch.object(self.ctx, "ping") as ping:
            reason = watchdog._health(self.ctx, run, self.pol, NOW)
        self.assertEqual(reason, "quota")
        ping.assert_called_once()
        for pname in ("claude", "claude-opus"):
            state, _ = router.usage_state(self.ctx.led, pname, config.DEFAULTS["platforms"][pname])
            self.assertEqual(state, "hard")
        # a second watchdog pass for the same run must not ping again
        with mock.patch.object(self.ctx, "ping") as ping2:
            watchdog._health(self.ctx, run, self.pol, NOW)
        ping2.assert_not_called()


class WallClockTests(unittest.TestCase):
    """The 60-minute wall clock stops a run however chatty it is (mahler#91)."""

    def setUp(self):
        self.ctx = ctx_for()
        self.pol = config.project_policy(config.DEFAULTS, "x")
        self.log = tempfile.NamedTemporaryFile(delete=False)
        self.log.close()
        self.addCleanup(os.unlink, self.log.name)

    def health(self, minutes_ago, log_age=None):
        with open(self.log.name, "wb") as fh:
            fh.write(b'{"type":"agent_event"}\n')    # chatty to the very end
        t = (NOW - timedelta(minutes=log_age if log_age is not None else minutes_ago)).timestamp()
        os.utime(self.log.name, (t, t))
        run = {"started_at": iso(NOW - timedelta(minutes=minutes_ago)),
               "log_path": self.log.name, "platform": "cline-free", "number": 1}
        return watchdog._health(self.ctx, run, self.pol, NOW)

    def test_a_chatty_run_inside_the_limit_is_fine(self):
        self.assertIsNone(self.health(55, log_age=0))

    def test_past_the_wall_clock_is_timeout_even_with_fresh_output(self):
        self.assertEqual(self.health(61, log_age=0), "timeout")

    def test_the_wall_clock_beats_the_progress_check(self):
        # stale output past both limits reads as timeout, not hung
        self.assertEqual(self.health(61), "timeout")


class SetupPhaseTests(unittest.TestCase):
    """While a build's setup step runs, agent.log doesn't exist yet; setup.log
    is then the progress signal — a slow dependency install is not a hung run
    (mahler#91). A never-started run with no log at all is the silent case."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.agent_log = os.path.join(self.dir, "agent.log")   # never created
        self.setup_log = os.path.join(self.dir, "setup.log")
        self.ctx = ctx_for()
        self.pol = config.project_policy(config.DEFAULTS, "x")

    def health(self, setup_age=None, started_ago=5):
        if setup_age is not None:
            with open(self.setup_log, "wb") as fh:
                fh.write(b"installing dependencies\n")
            t = (NOW - timedelta(minutes=setup_age)).timestamp()
            os.utime(self.setup_log, (t, t))
        run = {"started_at": iso(NOW - timedelta(minutes=started_ago)),
               "log_path": self.agent_log, "platform": "cline-free", "number": 1}
        return watchdog._health(self.ctx, run, self.pol, NOW)

    def test_an_active_setup_is_not_a_hung_run(self):
        self.assertIsNone(self.health(setup_age=0, started_ago=25))

    def test_a_stale_setup_is_hung(self):
        self.assertEqual(self.health(setup_age=25, started_ago=25), "hung")

    def test_no_log_at_all_is_silent_after_the_startup_limit(self):
        self.assertEqual(self.health(started_ago=11), "silent")

    def test_no_log_shortly_after_start_is_fine(self):
        self.assertIsNone(self.health(started_ago=5))


class YieldStopNowTests(unittest.TestCase):
    """A yielding run stops at once for a STOP_NOW reason ('parked'); any
    other reason (e.g. a preemption) gets the full yield_grace_seconds first,
    so it can wrap up (D6)."""

    def setUp(self):
        self.ctx = ctx_for()
        self.led = self.ctx.led
        self.pol = config.project_policy(config.DEFAULTS, "x")
        self.led.upsert_item("x", 1, state="working", sorted_at=iso(NOW))
        self.led.claim("x", 1, "run:1", "auto", 10)
        self.led.create_run(id=1, project="x", number=1, role="build",
                            platform="cline-free", epoch=self.led.lease("x", 1)["epoch"],
                            pid=999, worktree="/tmp/wt1", branch="b1", base_ref="main",
                            log_path="/nonexistent/1/agent.log",
                            status_path="/nonexistent/1/exit",
                            started_at=iso(NOW - timedelta(minutes=5)))

    def watch(self, stop_reason, yield_seconds_ago):
        run = dict(self.led.run(1))
        run["yield_at"] = iso(NOW - timedelta(seconds=yield_seconds_ago))
        run["stop_reason"] = stop_reason
        with mock.patch.object(runner, "alive", return_value=True), \
                mock.patch.object(runner, "terminate") as term:
            watchdog._watch_one(self.ctx, run, NOW)
        return term

    def test_parked_stops_at_once_with_no_grace(self):
        term = self.watch("parked", yield_seconds_ago=1)
        term.assert_called_once_with(999)
        self.assertEqual(self.led.run(1)["stop_reason"], "parked")

    def test_console_handoff_stops_at_once_with_no_grace(self):
        """Stop & hand off (mahler#252) must land within about a minute — one
        tick to queue it, one to act — so it skips the yield grace period
        like a park does."""
        term = self.watch("handoff", yield_seconds_ago=1)
        term.assert_called_once_with(999)
        self.assertEqual(self.led.run(1)["stop_reason"], "handoff")

    def test_another_reason_waits_out_the_grace_period(self):
        term = self.watch("preempted", yield_seconds_ago=1)
        term.assert_not_called()

    def test_another_reason_stops_once_the_grace_period_elapses(self):
        term = self.watch("preempted", yield_seconds_ago=self.pol["yield_grace_seconds"])
        term.assert_called_once_with(999)
        self.assertEqual(self.led.run(1)["stop_reason"], "preempted")


class HoldTests(unittest.TestCase):
    cfg = config.DEFAULTS

    def test_hold_stops_new_runs_until_it_lifts(self):
        ctx = ctx_for()
        run = {"id": 7, "platform": "cline-free", "project": "x", "number": 1}
        with mock.patch.object(ctx, "ping") as ping:
            finalize._hold_platform(ctx, run)
        ping.assert_called_once()
        state, detail = router.usage_state(ctx.led, "cline-free", self.cfg["platforms"]["cline-free"])
        self.assertEqual(state, "soft")          # stop starting; don't kill live runs
        self.assertIn("on hold", detail)
        name, _ = router.pick(self.cfg, ctx.led, "build", size="s")
        self.assertNotEqual(name, "cline-free")

    def test_lapsed_hold_is_ignored(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        led.record_usage("cline-free", router.HOLD, 100.0, iso(NOW - timedelta(minutes=1)))
        self.assertEqual(router.usage_state(led, "cline-free",
                                            self.cfg["platforms"]["cline-free"])[0], "ok")

    def test_model_unavailable_block_has_no_countdown(self):
        """Model configuration failures have repair guidance and no expiry."""
        ctx = ctx_for()
        run = {"id": 7, "platform": "cline-free", "project": "x", "number": 1}
        with mock.patch.object(ctx, "ping") as ping:
            finalize._hold_model_unavailable(ctx, run)
        ping.assert_called_once()
        state, detail = router.usage_state(ctx.led, "cline-free", self.cfg["platforms"]["cline-free"])
        self.assertEqual(state, "soft")
        self.assertIn("rejected its model", detail)
        self.assertNotIn("never started", detail)
        self.assertNotIn("until", detail)
        self.assertNotIn(router.HOLD, ctx.led.usage("cline-free"))
        name, _ = router.pick(self.cfg, ctx.led, "build", size="s")
        self.assertNotEqual(name, "cline-free")

    def test_silent_and_model_unavailable_holds_do_not_bleed_labels(self):
        """A later startup hold cannot overwrite a persistent rejection."""
        ctx = ctx_for()
        run = {"id": 7, "platform": "cline-free", "project": "x", "number": 1}
        with mock.patch.object(ctx, "ping"):
            finalize._hold_model_unavailable(ctx, run)
            finalize._hold_platform(ctx, run)
        _, detail = router.usage_state(ctx.led, "cline-free", self.cfg["platforms"]["cline-free"])
        self.assertIn("rejected its model", detail)
        self.assertIn(router.HOLD, ctx.led.usage("cline-free"))


class HumanClaudeTests(unittest.TestCase):
    cfg = config.DEFAULTS

    def _led_ctx(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        return scheduler.Ctx(self.cfg, led, dry_run=True), led

    def _preseed(self, led, pct):
        reset = iso(NOW + timedelta(minutes=30))
        for name in ("claude", "claude-opus"):
            led.record_usage(name, "5h", pct, reset)
            led.record_usage(name, "weekly", pct, reset)

    def test_5h_usage_rise_with_no_live_run_sets_flag(self):
        """A 5h usage increase spotted by the probe, with no Claude run live,
        is treated as human use of the account elsewhere (D23 suppression)."""
        ctx, led = self._led_ctx()
        self._preseed(led, 30.0)
        reset = iso(NOW + timedelta(minutes=30))
        usage.record_claude_usage(ctx, [("5h", 40.0, None), ("weekly", 50.0, reset)],
                                       check_human=True)
        self.assertIsNotNone(led.get_kv("human:claude"))

    def test_5h_usage_rise_with_live_claude_run_does_not_set_flag(self):
        """The rise is from Mahler's own run, not a human."""
        ctx, led = self._led_ctx()
        self._preseed(led, 30.0)
        led.create_run(project="x", number=1, role="build", platform="claude", epoch=1)
        reset = iso(NOW + timedelta(minutes=30))
        usage.record_claude_usage(ctx, [("5h", 40.0, None), ("weekly", 50.0, reset)],
                                       check_human=True)
        self.assertIsNone(led.get_kv("human:claude"))

    def test_5h_usage_rise_with_live_other_run_does_not_set_flag(self):
        """A free-tier run doesn't explain a 5h rise on the Claude account."""
        ctx, led = self._led_ctx()
        self._preseed(led, 30.0)
        led.create_run(project="x", number=1, role="build", platform="agy-claude", epoch=1)
        reset = iso(NOW + timedelta(minutes=30))
        usage.record_claude_usage(ctx, [("5h", 40.0, None), ("weekly", 50.0, reset)],
                                       check_human=True)
        self.assertIsNotNone(led.get_kv("human:claude"))

    def test_no_5h_rise_does_not_set_flag(self):
        ctx, led = self._led_ctx()
        self._preseed(led, 40.0)
        reset = iso(NOW + timedelta(minutes=30))
        usage.record_claude_usage(ctx, [("5h", 40.0, None), ("weekly", 50.0, reset)],
                                       check_human=True)
        self.assertIsNone(led.get_kv("human:claude"))

    def test_check_human_false_does_not_set_flag(self):
        """The run's own log should not trigger human detection."""
        ctx, led = self._led_ctx()
        self._preseed(led, 30.0)
        reset = iso(NOW + timedelta(minutes=30))
        usage.record_claude_usage(ctx, [("5h", 40.0, None), ("weekly", 50.0, reset)],
                                       check_human=False)
        self.assertIsNone(led.get_kv("human:claude"))


class HumanClaudePresenceTests(unittest.TestCase):
    """D23: presence.human_claude_active walks managed project paths for
    recent Claude Code transcripts."""

    def test_no_path_no_activity(self):
        from mahler import presence
        self.assertFalse(presence.human_claude_active([{"path": "/nonexistent/xyz"}]))

    def test_no_projects_no_activity(self):
        from mahler import presence
        self.assertFalse(presence.human_claude_active([]))

    def test_recent_transcript_is_human_activity(self):
        from datetime import timezone
        from mahler import presence
        now = datetime.now(timezone.utc)
        with mock.patch.object(presence, "last_claude_activity", return_value=now):
            self.assertTrue(presence.human_claude_active([{"path": "/some/path"}]))

    def test_old_transcript_is_not_human_activity(self):
        from mahler import presence
        old = datetime.now(timezone.utc) - timedelta(minutes=25)
        with mock.patch.object(presence, "last_claude_activity", return_value=old):
            self.assertFalse(presence.human_claude_active([{"path": "/some/path"}]))

    def test_a_projects_own_window_wins_over_the_default(self):
        """D6: hot_hold_minutes is per project — burst suppression and the
        schedule's hot hold must agree on how long activity counts."""
        from mahler import presence
        old = datetime.now(timezone.utc) - timedelta(minutes=25)
        with mock.patch.object(presence, "last_claude_activity", return_value=old):
            self.assertTrue(presence.human_claude_active(
                [{"path": "/some/path", "hot_hold_minutes": 30}]))
            self.assertFalse(presence.human_claude_active(
                [{"path": "/some/path", "hot_hold_minutes": 10}]))


class PresenceTranscriptMatchingTests(unittest.TestCase):
    """mahler#933: presence.transcripts matches transcript directories on disk
    (temp dirs only): primary and nested checkouts count; sister directories
    with a similar prefix and autonomous worktrees do not."""

    PRIMARY = "/home/u/Mahler"

    def _root(self, *project_paths):
        from mahler import presence
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        for p in project_paths:
            sub = os.path.join(d.name, presence.encode(p))
            os.makedirs(sub)
            with open(os.path.join(sub, "s.jsonl"), "w") as f:
                f.write("{}\n")
        return d.name

    def _matched_dirs(self, root):
        from mahler import presence
        return {os.path.basename(os.path.dirname(f))
                for f in presence.transcripts(self.PRIMARY, root=root)}

    def test_primary_checkout_counts(self):
        from mahler import presence
        root = self._root(self.PRIMARY)
        self.assertEqual(self._matched_dirs(root), {presence.encode(self.PRIMARY)})

    def test_nested_checkout_counts(self):
        from mahler import presence
        nested = self.PRIMARY + "/sub/checkout"
        root = self._root(nested)
        self.assertEqual(self._matched_dirs(root), {presence.encode(nested)})

    def test_sister_directory_with_similar_prefix_does_not_count(self):
        root = self._root(self.PRIMARY + "X", self.PRIMARY + "2")
        self.assertEqual(self._matched_dirs(root), set())

    def test_autonomous_worktree_does_not_count(self):
        root = self._root("/home/u/.mahler/worktrees/mahler-933")
        self.assertEqual(self._matched_dirs(root), set())


class ReapTests(unittest.TestCase):
    def test_dead_shell_still_gets_its_group_killed_before_finalize(self):
        ctx = ctx_for()
        order = []
        run = {"id": 987654321, "pid": 4242, "project": "x"}
        with mock.patch.object(ctx.led, "active_runs", return_value=[run]), \
                mock.patch.object(runner, "alive", return_value=False), \
                mock.patch.object(runner, "kill", side_effect=lambda p: order.append(("kill", p))), \
                mock.patch.object(runner, "reap_run"), \
                mock.patch.object(runner, "reap_run_worktree"), \
                mock.patch.object(runner, "cleanup_cli_state"), \
                mock.patch.object(watchdog, "finalize", side_effect=lambda c, r: order.append(("finalize",))), \
                mock.patch.object(ctx, "policy", return_value={}):
            watchdog.watchdog(ctx)
        self.assertEqual(order, [("kill", 4242), ("finalize",)])

    def test_killing_the_group_reaches_a_child_that_outlived_its_shell(self):
        """What mahler#12 hit: SIGTERM kills the shell, a child shrugs it off,
        and only a group SIGKILL after the leader is gone gets it."""
        with tempfile.TemporaryDirectory() as d:
            pidfile = os.path.join(d, "child")
            proc = subprocess.Popen(
                ["/bin/sh", "-c", f"(trap '' TERM; exec sleep 60) & echo $! > {pidfile}; wait"],
                start_new_session=True)
            for _ in range(50):
                if os.path.exists(pidfile) and read(pidfile):
                    break
                time.sleep(0.05)
            child = int(read(pidfile))
            runner.terminate(proc.pid)
            proc.wait(timeout=5)
            time.sleep(0.2)
            self.assertTrue(runner.alive(child), "child should have ignored SIGTERM")
            runner.kill(proc.pid)
            for _ in range(50):
                try:
                    if os.waitpid(child, os.WNOHANG) != (0, 0):
                        break
                except ChildProcessError:       # not our child: poll instead
                    if not runner.alive(child):
                        break
                time.sleep(0.05)
            self.assertFalse(runner.alive(child))


class EscalationTests(unittest.TestCase):
    """A live run past a limit: stopped at once (SIGTERM), SIGKILLed a tick
    later if it ignored SIGTERM, finalized only once the process is gone."""

    def setUp(self):
        self.ctx = ctx_for()
        self.led = self.ctx.led
        for n, holder in ((1, "run:9"), (2, "run:8")):
            self.led.upsert_item("x", n, state="working", sorted_at=iso(NOW))
            self.led.claim("x", n, holder, "auto", 10)
        self.led.create_run(id=9, project="x", number=1, role="build",
                            platform="cline-free", epoch=self.led.lease("x", 1)["epoch"],
                            pid=4242, worktree="/tmp/wt9", branch="b9", base_ref="main",
                            log_path="/nonexistent/9/agent.log",
                            status_path="/nonexistent/9/exit",
                            started_at=iso(NOW - timedelta(minutes=61)))
        # a poisoned row: its platform was dropped from the config
        self.led.create_run(id=8, project="x", number=2, role="build",
                            platform="ghost", epoch=self.led.lease("x", 2)["epoch"],
                            pid=1111, worktree="/tmp/wt8", branch="b8", base_ref="main",
                            log_path="/nonexistent/8/agent.log",
                            status_path="/nonexistent/8/exit",
                            started_at=iso(NOW - timedelta(minutes=1)))

    def test_a_live_run_past_the_wall_clock_is_stopped_at_once(self):
        with mock.patch.object(runner, "alive", return_value=True), \
                mock.patch.object(runner, "terminate") as term:
            watchdog.watchdog(self.ctx)
        term.assert_called_once_with(4242)
        row = self.led.run(9)
        self.assertEqual((row["status"], row["stop_reason"]), ("stopping", "timeout"))

    def test_a_stopping_run_that_ignored_sigterm_is_killed_the_next_tick(self):
        self.led.update_run(9, status="stopping")
        with mock.patch.object(runner, "alive", return_value=True), \
                mock.patch.object(runner, "kill") as kill, \
                mock.patch.object(runner, "terminate") as term, \
                mock.patch.object(watchdog, "finalize") as fin:
            watchdog.watchdog(self.ctx)
        kill.assert_called_once_with(4242)
        term.assert_not_called()
        fin.assert_not_called()

    def test_one_poisoned_run_does_not_disarm_the_watchdog(self):
        real_health = watchdog._health

        def flaky(ctx, run, pol, now):
            if run["platform"] == "ghost":
                raise RuntimeError("poisoned run row")
            return real_health(ctx, run, pol, now)

        with mock.patch.object(runner, "alive", return_value=True), \
                mock.patch.object(watchdog, "_health", side_effect=flaky), \
                mock.patch.object(runner, "terminate") as term:
            watchdog.watchdog(self.ctx)
        term.assert_called_once_with(4242)   # the healthy run was still stopped
        self.assertTrue(any("run 8" in line for line in self.ctx.lines))


class FakeGH:
    def __init__(self, state="OPEN"):
        self.state, self.comments = state, []
        self.close_reason = "completed"

    def issue_state(self, number):
        return self.state

    def issue_close_reason(self, number):
        return self.close_reason

    def comment(self, number, body):
        self.comments.append(body)


class LeaseLossTests(unittest.TestCase):
    """A run whose lease no longer matches its holder/epoch — taken over or
    reaped elsewhere — is stopped with reason 'lost-lease' (D6) rather than
    left to keep working past its authority."""

    def test_a_run_that_lost_its_lease_is_stopped(self):
        ctx = ctx_for()
        led = ctx.led
        led.upsert_item("x", 1, state="working", sorted_at=iso(NOW))
        led.claim("x", 1, "run:11", "auto", 10)
        epoch = led.lease("x", 1)["epoch"]
        led.create_run(id=11, project="x", number=1, role="build",
                       platform="cline-free", epoch=epoch,
                       pid=5151, worktree="/tmp/wt11", branch="b11", base_ref="main",
                       log_path="/nonexistent/11/agent.log",
                       status_path="/nonexistent/11/exit",
                       started_at=iso(NOW - timedelta(minutes=1)))
        # Someone else now holds the lease: heartbeat("run:11", epoch) can no
        # longer land, exactly as if the lease were stolen or reaped.
        led.release("x", 1, holder="run:11", epoch=epoch, to_state=None)
        led.claim("x", 1, "run:99", "auto", 10)
        with mock.patch.object(runner, "alive", return_value=True), \
                mock.patch.object(runner, "terminate") as term:
            watchdog.watchdog(ctx)
        term.assert_called_once_with(5151)
        row = led.run(11)
        self.assertEqual((row["status"], row["stop_reason"]), ("stopping", "lost-lease"))


class LapsedLeaseTests(unittest.TestCase):
    """A lease that expired while its run stayed alive (host sleep, slow tick)."""

    def run_watchdog(self, slot_taken):
        clock = [NOW - timedelta(minutes=30)]
        led = Ledger(":memory:", clock=lambda: clock[0])
        self.addCleanup(led.close)
        ctx = scheduler.Ctx(config.DEFAULTS, led, dry_run=False)
        led.upsert_item("x", 1, state="working", sorted_at=iso(NOW))
        lease, _ = led.claim("x", 1, "run:11", "auto", 10)
        led.create_run(id=11, project="x", number=1, role="build",
                       platform="cline-free", epoch=lease["epoch"],
                       pid=5151, worktree="/tmp/wt11", branch="b11", base_ref="main",
                       log_path="/nonexistent/11/agent.log",
                       status_path="/nonexistent/11/exit",
                       started_at=iso(NOW - timedelta(minutes=1)))
        clock[0] = NOW
        if slot_taken:
            led.claim("x", 2, "interactive:you", "interactive", 30, max_parallel=1)
        with mock.patch.object(runner, "alive", return_value=True), \
                mock.patch.object(runner, "terminate") as term, \
                mock.patch.object(watchdog, "_health", return_value=None):
            watchdog.watchdog(ctx)
        return led, lease, term

    def test_run_keeps_its_lease_when_the_slot_is_still_free(self):
        led, lease, term = self.run_watchdog(slot_taken=False)
        term.assert_not_called()
        self.assertTrue(led.lease_check("x", 1, lease["epoch"]))

    def test_run_is_stopped_when_its_slot_was_taken(self):
        led, _, term = self.run_watchdog(slot_taken=True)
        term.assert_called_once_with(5151)
        self.assertIsNone(led.lease("x", 1))
        self.assertEqual(led.run(11)["stop_reason"], "lost-lease")


class SamePassFinalizeTests(unittest.TestCase):
    """A forced kill that works is finalized in the same pass (mahler#2512)."""

    def setUp(self):
        self.ctx = ctx_for()
        self.led = self.ctx.led
        self.addCleanup(self.led.close)
        self.led.upsert_item("x", 1, state="working", sorted_at=iso(NOW))
        self.led.claim("x", 1, "run:9", "auto", 10)
        self.led.create_run(id=9, project="x", number=1, role="build",
                            platform="cline-free", epoch=self.led.lease("x", 1)["epoch"],
                            pid=4242, worktree="/tmp/wt9", branch="b9", base_ref="main",
                            log_path="/nonexistent/9/agent.log",
                            status_path="/nonexistent/9/exit",
                            started_at=iso(NOW - timedelta(minutes=61)))
        self.led.update_run(9, status="stopping", stop_reason="timeout")
        self.order = []
        self.killed = False
        self.slept = []

    def watch(self, dies, finalize_error=None):
        def kill(pid):
            self.killed = True
            self.order.append("kill")

        def fin(ctx, run):
            self.order.append("finalize")
            if finalize_error:
                raise finalize_error
            self.led.update_run(run["id"], status="ended")
            self.led.release("x", 1, holder=f"run:{run['id']}")

        def record(name):
            return lambda *a, **k: self.order.append(name)

        with mock.patch.object(runner, "alive",
                               side_effect=lambda pid: not (dies and self.killed)), \
                mock.patch.object(runner, "kill", side_effect=kill) as self.kill, \
                mock.patch.object(runner, "terminate") as self.term, \
                mock.patch.object(runner, "reap_run", side_effect=record("reap")), \
                mock.patch.object(runner, "reap_run_worktree", side_effect=record("worktree")), \
                mock.patch.object(runner, "cleanup_cli_state", side_effect=record("cleanup")), \
                mock.patch.object(watchdog, "sleep", create=True,
                                  side_effect=self.slept.append), \
                mock.patch.object(watchdog, "finalize", side_effect=fin):
            watchdog.watchdog(self.ctx)

    def test_a_killed_run_is_finalized_once_in_the_same_pass(self):
        self.watch(dies=True)
        self.assertEqual(self.order.count("finalize"), 1)
        self.assertEqual(self.order[-2:], ["finalize", "cleanup"])
        self.assertEqual(self.order.count("cleanup"), 1)
        self.assertIsNone(self.led.lease("x", 1))
        self.assertEqual(self.led.active_runs(), [])

    def assert_reap_failure_finalizes_and_retries(self, *, already_dead):
        with tempfile.TemporaryDirectory() as root:
            wt = os.path.join(root, "x", "1-run9")
            os.makedirs(wt)
            self.led.update_run(9, worktree=wt)
            order = []

            def fin(ctx, run):
                order.append("finalize")
                self.led.update_run(run["id"], status="ended")
                self.led.release("x", 1, holder=f"run:{run['id']}")

            with mock.patch.object(runner, "alive",
                                   side_effect=[False] if already_dead else [True, False]), \
                    mock.patch.object(runner, "kill"), \
                    mock.patch.object(runner, "reap_run"), \
                    mock.patch.object(runner, "reap_run_worktree",
                                      side_effect=OSError("worktree unavailable")), \
                    mock.patch.object(runner, "cleanup_cli_state",
                                      side_effect=lambda *a: order.append("cleanup")), \
                    mock.patch.object(watchdog, "finalize", side_effect=fin):
                watchdog.watchdog(self.ctx)

            self.assertEqual(order, ["finalize", "cleanup"])
            self.assertIsNone(self.led.lease("x", 1))
            self.assertEqual(self.led.active_runs(), [])
            self.assertEqual(self.led.run(9)["worktree"], wt)
            self.assertTrue(any("worktree unavailable" in line for line in self.ctx.lines))

            process = {"pid": 123, "exe": os.path.join(wt, "helper")}
            reaped = {**process, "signal": "SIGKILL"}
            with mock.patch.object(config, "enabled_projects",
                                   return_value=[{"name": "x", "worktree_root": root}]), \
                    mock.patch.object(runner, "find_worktree_processes",
                                      return_value=[process]), \
                    mock.patch.object(runner, "reap_worktree_processes",
                                      return_value=[reaped]) as reap:
                janitor.reap_orphan_processes(self.ctx)
            reap.assert_called_once_with(wt)
            event = self.led.q1("SELECT * FROM events WHERE kind='reaped_worktree_process'")
            self.assertEqual(json.loads(event["detail"])["run_id"], 9)

    def test_already_dead_run_finalizes_when_worktree_reaping_fails(self):
        self.assert_reap_failure_finalizes_and_retries(already_dead=True)

    def test_killed_run_finalizes_when_worktree_reaping_fails(self):
        self.assert_reap_failure_finalizes_and_retries(already_dead=False)

    def test_cli_state_is_cleaned_after_finalize_even_when_it_raises(self):
        self.watch(dies=True, finalize_error=RuntimeError("boom"))
        self.assertEqual(self.order[-2:], ["finalize", "cleanup"])
        self.assertEqual(self.order.count("cleanup"), 1)

    def test_a_survivor_of_the_bounded_wait_stays_stopping(self):
        self.watch(dies=False)
        self.assertEqual(self.order, ["kill", "reap", "worktree", "cleanup"])
        self.assertEqual(self.led.run(9)["status"], "stopping")
        self.assertIsNotNone(self.led.lease("x", 1))
        self.assertGreater(len(self.slept), 1)
        self.assertLessEqual(sum(self.slept), 2.0 + 1e-9)

    def test_a_dry_run_neither_signals_sleeps_nor_finalizes(self):
        self.ctx.dry_run = True
        self.watch(dies=True)
        self.kill.assert_not_called()
        self.term.assert_not_called()
        self.assertEqual((self.order, self.slept), ([], []))

    def test_a_newly_stopped_run_only_gets_the_polite_signal(self):
        self.led.update_run(9, status="running", stop_reason=None)
        self.watch(dies=False)
        self.term.assert_called_once_with(4242)
        self.kill.assert_not_called()
        self.assertNotIn("finalize", self.order)
        self.assertEqual(self.slept, [])


class TimeoutHandoffTests(unittest.TestCase):
    """A run stopped past a duration limit is snapshotted and handed off with
    an automatic comment on the issue (mahler#91)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["x"] = {"path": self.tmp, "repo": "x/y"}
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.led.upsert_item("x", 5, state="working", priority=2, sorted_at=iso(NOW))
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh = FakeGH()
        self.run_id = self.led.create_run(project="x", number=5, role="build",
                                          platform="agy-claude", epoch=1, status="running")
        self.led.claim("x", 5, f"run:{self.run_id}", "auto",
                       self.cfg["defaults"]["auto_lease_minutes"],
                       platform="agy-claude", run_id=self.run_id)
        self.log = os.path.join(self.tmp, "agent.log")
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"event": "result", "result": {"status": "SUCCESS",
                                 "response": "mid-task output, no STATUS line"}}) + "\n")
        wt = os.path.join(self.tmp, "wt")
        os.makedirs(wt, exist_ok=True)
        self.run = {"id": self.run_id, "project": "x", "number": 5, "role": "build",
                    "platform": "agy-claude", "epoch": 1, "pid": None, "nudged": 0,
                    "worktree": wt, "branch": "mahler/5-x",
                    "log_path": self.log, "status_path": os.path.join(self.tmp, "exit"),
                    "started_at": iso(NOW), "stop_reason": None}

    def finalize(self, reason):
        self.run["stop_reason"] = reason
        saved = {"ref": "mahler/snapshot/5-run7", "sha": "abc123", "ahead": 2, "stat": None}
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=saved) as snap, \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(self.ctx, "ping"):
            finalize.finalize(self.ctx, self.run)
        return snap

    def test_a_timed_out_run_is_snapshotted_and_handed_off(self):
        snap = self.finalize("timeout")
        snap.assert_called_once()
        self.assertEqual(len(self.gh.comments), 1)
        comment = self.gh.comments[0]
        self.assertTrue(comment.startswith("<!-- mahler:agent handoff"))
        self.assertIn("reason=timeout", comment)
        self.assertIn("hit the time limit", comment)
        self.assertIn("mahler/snapshot/5-run7", comment)

    def test_a_hung_run_is_snapshotted_and_handed_off(self):
        self.finalize("hung")
        self.assertEqual(len(self.gh.comments), 1)
        comment = self.gh.comments[0]
        self.assertIn("reason=hung", comment)
        self.assertIn("no progress for too long", comment)

    def test_a_timed_out_run_counts_as_a_failed_attempt(self):
        self.finalize("timeout")
        item = self.led.item("x", 5)
        self.assertEqual(item["attempts"], 1)
        self.assertEqual(item["state"], "ready")     # back in the queue for a retry


class YieldGraceTests(unittest.TestCase):
    """D6 pre-emption: a run told to yield gets its grace period to commit,
    push its branch and post a handoff; once it passes, the watchdog stops
    it and finalize turns the exit into a handoff (D9)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runs_dir = os.path.join(tmp.name, "runs")
        os.makedirs(self.runs_dir)
        runs_patch = mock.patch.object(config, "RUNS_DIR", self.runs_dir)
        runs_patch.start()
        self.addCleanup(runs_patch.stop)
        self.ctx = ctx_for()

    def yield_run(self, platform="cline-free", yield_age=10):
        led = self.ctx.led
        led.upsert_item("x", 1, state="working")
        led.claim("x", 1, "run:10", "auto", 10)
        led.create_run(id=10, project="x", number=1, role="build", platform=platform,
                       epoch=1, pid=9999, worktree="wt", branch="br", base_ref="main",
                       log_path="log", status_path="exit", status="running")
        led.update_run(10, yield_at=iso(NOW - timedelta(seconds=yield_age)))
        return [r for r in led.active_runs() if r["id"] == 10][0]

    def watched(self):
        with mock.patch.object(runner, "alive", return_value=True), \
                mock.patch.object(router, "usage_state", return_value=("soft", "")), \
                mock.patch.object(runner, "terminate") as term:
            watchdog.watchdog(self.ctx)
        return term

    def test_a_fresh_yield_is_inside_the_grace_and_left_alone(self):
        self.yield_run(yield_age=10)                  # grace is 120s
        term = self.watched()
        term.assert_not_called()
        self.assertEqual(self.ctx.led.run(10)["status"], "running")

    def test_a_yield_past_the_grace_is_stopped(self):
        self.yield_run(yield_age=180)
        term = self.watched()
        term.assert_called_once()
        self.assertEqual(self.ctx.led.run(10)["status"], "stopping")
        self.assertEqual(self.ctx.led.run(10)["stop_reason"], "preempted")

    def test_a_parked_run_gets_no_grace(self):
        self.yield_run(yield_age=1)
        self.ctx.led.update_run(10, stop_reason="parked")
        run = [r for r in self.ctx.led.active_runs() if r["id"] == 10][0]
        term = self.watched()
        term.assert_called_once()
        self.assertEqual(run["stop_reason"], "parked")

    def test_a_non_claude_run_gets_no_yield_file(self):
        self.yield_run(platform="cline-free", yield_age=180)
        self.watched()
        self.assertFalse(os.path.exists(os.path.join(self.runs_dir, "10", "yield")))


if __name__ == "__main__":
    unittest.main()
class DetachedCleanupTests(unittest.TestCase):
    def test_exit_reaps_marker_before_finalizing(self):
        ctx = ctx_for()
        self.addCleanup(ctx.led.close)
        run = dict(id=876543210, pid=4242, project="x", number=1)
        order = []
        with mock.patch.object(runner, "alive", return_value=False), \
                mock.patch.object(runner, "kill"), \
                mock.patch.object(runner, "reap_run", create=True,
                                  side_effect=lambda rid: order.append(rid)), \
                mock.patch.object(watchdog, "finalize",
                                  side_effect=lambda *a: order.append("finalize")):
            watchdog._watch_one(ctx, run, NOW)
        self.assertEqual(order, [run["id"], "finalize"])

    def test_incomplete_and_stopping_runs_reap_and_dry_run_does_not(self):
        ctx = ctx_for()
        self.addCleanup(ctx.led.close)
        for incomplete in (False, True):
            for dry in (False, True):
                with self.subTest(incomplete=incomplete, dry=dry):
                    ctx.dry_run = dry
                    run = dict(id=876543210, pid=4242, project="x", number=1,
                               status="stopping", log_path=None if incomplete else "log",
                               status_path="exit", started_at=iso(NOW-timedelta(hours=1)))
                    with mock.patch.object(runner, "alive", return_value=True), \
                            mock.patch.object(runner, "kill") as kill, \
                            mock.patch.object(runner, "reap_run") as reap, \
                            mock.patch.object(watchdog, "finalize"):
                        watchdog._watch_one(ctx, run, NOW)
                    self.assertEqual(reap.call_count, 0 if dry else 1)
                    self.assertEqual(kill.call_count, 0 if dry else 1)

    def test_timeout_stop_reaps_marker(self):
        ctx = ctx_for()
        self.addCleanup(ctx.led.close)
        run = dict(id=876543210, pid=4242, project="x", number=1)
        with mock.patch.object(ctx.led, "update_run"), \
                mock.patch.object(runner, "terminate") as terminate, \
                mock.patch.object(runner, "reap_run") as reap:
            watchdog.stop(ctx, run, "timeout")
        terminate.assert_called_once_with(4242)
        reap.assert_called_once_with(run["id"])


class FallbackVerificationTests(unittest.TestCase):
    """Real verifier processes must not monopolize the watchdog pass (#1617)."""

    # Room for a busy host's real process scans, yet far below the `sleep 30`
    # verifiers: a watchdog that waited for one would still exhaust the pass.
    PASS_BUDGET = 5
    FINISH_WAIT = 15        # several slow passes, still shorter than `sleep 30`

    def setUp(self):
        from tests.test_verify_fallback import VerifyFallbackTests
        fixture = VerifyFallbackTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture
        self.ctx, self.led = fixture.ctx, fixture.led
        fixture._write_log_no_status()
        self.led.update_run(fixture.run_id, pid=99999999,
                            log_path=fixture.log, status_path=fixture.run["status_path"],
                            worktree=fixture.run["worktree"], branch=fixture.run["branch"])
        self.enterContext(mock.patch.object(self.ctx, "gh", return_value=fixture.gh))
        self.enterContext(mock.patch.object(self.ctx, "ping"))
        self.enterContext(mock.patch.object(runner, "snapshot",
                                            return_value=fixture.real_snapshot()))
        self.enterContext(mock.patch.object(runner, "commits_ahead", return_value=1))
        self.enterContext(mock.patch.object(runner, "reap_run"))
        self.addCleanup(finalize.cancel_fallback_verify, self.ctx, fixture.run)

    def tick(self):
        completed = []
        def action():
            watchdog.watchdog(self.ctx)
            completed.append(True)
        scheduler.run_pass(self.ctx, "watchdog", action, budget=self.PASS_BUDGET, reap=False)
        self.assertEqual(completed, [True], "watchdog exhausted its pass budget")

    def assert_checkout_removed(self):
        self.assertFalse(os.path.exists(runner.verify_checkout_path(self.f.run["worktree"])))

    def finish(self):
        deadline = time.monotonic() + self.FINISH_WAIT
        while self.led.run(self.f.run_id)["status"] != "ended" and time.monotonic() < deadline:
            time.sleep(.02)
            self.tick()
        self.assertEqual(self.led.run(self.f.run_id)["status"], "ended")
        self.assert_checkout_removed()

    def test_timeout_does_not_block_other_project_and_never_restarts(self):
        self.f.cfg["projects"]["x"].update(verify="sleep 30", verify_timeout=.15)
        self.f.cfg["projects"]["y"] = {"path": self.f.tmp, "repo": "y/z"}
        self.led.upsert_item("y", 6, state="working", sorted_at=iso(NOW))
        second = self.led.create_run(project="y", number=6, role="build",
                                     platform="agy-claude", epoch=1, status="running")
        self.led.claim("y", 6, f"run:{second}", "auto", 30, run_id=second)
        log = os.path.join(self.f.tmp, "second.log")
        with open(log, "w") as stream:
            stream.write(json.dumps({"event": "result", "result": {
                "status": "SUCCESS", "response": "STATUS: DONE finished"}}))
        self.led.update_run(second, pid=99999998, log_path=log,
                            status_path=log + ".exit", worktree=self.f.run["worktree"])
        with mock.patch.object(runner, "start_verify_in_worktree",
                               wraps=runner.start_verify_in_worktree) as start:
            self.tick()
            self.assertEqual(self.led.run(second)["status"], "ended")
            self.assertEqual(self.led.item("y", 6)["state"], "verifying")
            self.assertEqual(self.led.item("x", 5)["state"], "working")
            self.finish()
            self.tick()
            start.assert_called_once()
        self.assertEqual(self.led.get_kv(f"verify_failed:{self.f.run_id}"), "1")
        self.assertEqual(self.led.item("x", 5)["attempts"], 1)
        self.assertEqual(self.led.item("x", 5)["state"], "ready")
        self.assertIsNone(self.led.get_kv(f"fallback_verify:{self.f.run_id}"))
        self.assertFalse(runner._verify_children)

    def test_success_across_ticks(self):
        self.f.cfg["projects"]["x"].update(verify="exit 0", verify_timeout=2)
        self.tick()
        self.finish()
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        self.assertEqual(self.led.get_kv("unconfirmed:x#5"), "1")
        self.assertIsNone(self.led.get_kv(f"verify_failed:{self.f.run_id}"))
        self.assertEqual(
            len([c for c in self.f.gh.comments if "mahler:agent handoff" in c]), 1)

    def test_original_timeout_stop_still_allows_successful_fallback(self):
        self.f.cfg["projects"]["x"].update(verify="sleep .05; exit 0", verify_timeout=2)
        self.led.update_run(self.f.run_id, status="stopping", stop_reason="timeout")
        self.tick()
        self.finish()
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        self.assertEqual(self.led.get_kv("unconfirmed:x#5"), "1")

    def test_nonzero_across_ticks(self):
        self.f.cfg["projects"]["x"].update(verify="exit 7", verify_timeout=2)
        self.tick()
        self.finish()
        self.assertEqual(self.led.item("x", 5)["attempts"], 1)
        self.assertEqual(self.led.get_kv(f"verify_failed:{self.f.run_id}"), "1")

    def test_watchdog_deadline_kills_verifier(self):
        self.f.cfg["projects"]["x"].update(verify="sleep 30", verify_timeout=60)
        self.tick()
        key = f"fallback_verify:{self.f.run_id}"
        record = json.loads(self.led.get_kv(key))
        record["deadline"] = NOW.timestamp() - 1
        self.led.set_kv(key, json.dumps(record))
        self.tick()
        self.assertFalse(runner.alive(record["pid"]))
        self.assertEqual(self.led.run(self.f.run_id)["status"], "ended")
        self.assertEqual(self.led.item("x", 5)["attempts"], 1)
        self.assert_checkout_removed()

    def test_stop_cleans_verifier(self):
        self.f.cfg["projects"]["x"].update(verify="sleep 30", verify_timeout=60)
        self.tick()
        record = json.loads(self.led.get_kv(f"fallback_verify:{self.f.run_id}"))
        watchdog.stop(self.ctx, self.led.run(self.f.run_id), "parked")
        self.tick()
        self.assertFalse(runner.alive(record["pid"]))
        self.assertEqual(self.led.item("x", 5)["state"], "parked")
        self.assertEqual(self.led.run(self.f.run_id)["status"], "ended")
        self.assert_checkout_removed()

    def test_interrupted_launch_is_failed_once(self):
        self.f.cfg["projects"]["x"].update(verify="sleep 30", verify_timeout=60)
        with mock.patch.object(runner, "start_verify_in_worktree",
                               side_effect=scheduler.PassBudgetExceeded) as start:
            self.tick_after_interruption(start)
        self.assertEqual(self.led.item("x", 5)["attempts"], 1)

    def tick_after_interruption(self, start):
        scheduler.run_pass(self.ctx, "watchdog", lambda: watchdog.watchdog(self.ctx),
                           budget=self.PASS_BUDGET, reap=False)
        self.tick()
        self.tick()
        start.assert_called_once()
        self.assertEqual(self.led.run(self.f.run_id)["status"], "ended")
