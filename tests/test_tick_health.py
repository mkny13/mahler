"""Completed tick health and durable notification episodes."""
import copy
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import tests
from mahler import cli, config, scheduler, tick_health
from mahler.ledger import Ledger, iso


PASS_FUNCS = ("host_pressure.evaluate", "reconcile_priority_boost", "trello_poll_fallback",
              "board_events.route_pending", "outbox.drain", "compute_burst", "watchdog",
              "sync", "failures.backfill", "ensure_needs_you_comments", "plan_check.flush_project",
              "expire", "recheck_blocked", "close_finished_parents", "refresh_usage",
              "resets.spend_banked", "relearn_due", "warmup_pass", "queue_maintenance",
              "platform_audit.queue", "practices_audit.queue", "ci_duration.check", "schedule",
              "review_stall.refresh", "ship", "post_merge.advance", "handoff.reconcile",
              "mirror_labels", "backup.run_ledger", "digest.maybe_send", "atlas.maybe_scan",
              "janitor.maybe_run", "backup.run")


def stored_ticks(led):
    """Every retained tick row, oldest first, with its JSON columns decoded."""
    rows = [dict(r) for r in led.q("SELECT * FROM tick_health ORDER BY id")]
    for row in rows:
        for column in ("stalls", "skipped_passes", "passes"):
            row[column] = json.loads(row[column])
    return rows


class OverBudgetTests(unittest.TestCase):
    """Whole-tick ceiling driven through the real _tick with a fake clock."""
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(self.tmp) / "ledger.db")
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.now = 0.0
        self.calls = []
        self.send = self.enterContext(mock.patch("mahler.notify.send", return_value=True))
        self.enterContext(mock.patch.object(scheduler, "take_lock", return_value=mock.Mock()))
        self.enterContext(mock.patch.object(scheduler, "start_stall_guard", return_value=mock.Mock()))
        self.enterContext(mock.patch("mahler.launch_health.tick_exit_code", return_value=0))
        self.enterContext(mock.patch("mahler.tick_health.budget_now", lambda: self.now))
        self.enterContext(mock.patch("mahler.tick_health.monotonic", lambda: self.now))
        self.enterContext(mock.patch.object(scheduler, "_project_ok", return_value=True))
        self.enterContext(mock.patch.object(scheduler, "record_holds",
                                            lambda ctx: self.calls.append("record_holds")))
        self.enterContext(mock.patch.object(scheduler.capacity, "of"))
        self.project = {"name": "proj", "backups": [{"x": 1}]}
        self.enterContext(mock.patch.object(config, "enabled_projects", return_value=[self.project]))
        self.slow = set()
        for dotted in PASS_FUNCS:
            self.enterContext(mock.patch(f"mahler.scheduler.{dotted}",
                                         side_effect=self.make(dotted)))
        self.enterContext(mock.patch("mahler.github_wait_status.reconcile",
                                     side_effect=self.make("github_wait_status.reconcile")))

    def make(self, dotted):
        def fn(*a, **k):
            self.calls.append(dotted)
            if dotted in self.slow:        # a returning 300 s pass timeout
                self.now += 300
            return False if dotted == "relearn_due" else None
        return fn

    def tick(self, paused=False, dry_run=False):
        led = Ledger(self.path)
        with mock.patch.object(Ledger, "paused", return_value=paused):
            scheduler.main_tick(self.cfg, led, dry_run=dry_run)

    def records(self):
        with closing(Ledger(self.path)) as led:
            return led.tick_health_state(), stored_ticks(led)

    def test_crossing_skips_optional_passes_but_keeps_essential_tail(self):
        self.slow = {"outbox.drain", "compute_burst", "trello_poll_fallback"}     # 900 s > 600 s
        self.tick()
        self.assertNotIn("schedule", self.calls)
        self.assertNotIn("backup.run_ledger", self.calls)
        self.assertNotIn("post_merge.advance", self.calls)
        self.assertNotIn("digest.maybe_send", self.calls)
        self.assertEqual(self.calls.count("ship"), 1)
        self.assertIn("handoff.reconcile", self.calls)
        self.assertIn("record_holds", self.calls)
        self.assertEqual(self.calls[-1], "watchdog")
        skipped = self.records()[1][-1]["skipped_passes"]
        self.assertIn("schedule", skipped)
        self.assertIn("sync:proj", skipped)
        self.assertIn("backup.run", skipped)
        self.assertNotIn("ship", skipped)
        self.assertNotIn("watchdog", skipped)

    def test_paused_over_budget_never_ships(self):
        self.slow = {"outbox.drain", "compute_burst", "watchdog"}
        self.tick(paused=True)
        self.assertNotIn("ship", self.calls)
        self.assertNotIn("schedule", self.calls)
        self.assertIn("handoff.reconcile", self.calls)

    def test_below_budget_runs_everything(self):
        self.slow = {"outbox.drain"}                              # 300 s only
        self.tick()
        for name in ("schedule", "ship", "post_merge.advance", "backup.run",
                     "backup.run_ledger", "digest.maybe_send", "janitor.maybe_run"):
            self.assertIn(name, self.calls)
        self.assertEqual(self.records()[1][-1]["skipped_passes"], [])

    def test_degraded_ticks_alert_then_normal_tick_recovers(self):
        self.slow = {"outbox.drain", "compute_burst", "trello_poll_fallback"}
        for _ in range(3):
            self.tick()
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.args[1], "Mahler ticks are slow")
        self.slow = set()
        self.tick()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.args[1], "Mahler tick health recovered")

    def test_dry_run_records_nothing(self):
        self.slow = {"outbox.drain", "compute_burst", "trello_poll_fallback"}
        self.tick(dry_run=True)
        self.assertIn("schedule", self.calls)
        self.assertEqual(self.records()[1], [])


class TickHealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(self.tmp) / "ledger.db")
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.lock = mock.Mock()
        self.guard = mock.Mock()
        self.enterContext(mock.patch.object(scheduler, "take_lock", return_value=self.lock))
        self.enterContext(mock.patch.object(scheduler, "start_stall_guard", return_value=self.guard))
        self.enterContext(mock.patch("mahler.launch_health.tick_exit_code", return_value=0))
        self.send = self.enterContext(mock.patch("mahler.notify.send", return_value=True))

    def run_tick(self, elapsed, action=None, dry_run=False, load=(1.25, 0, 0)):
        with mock.patch("mahler.tick_health.monotonic", side_effect=[100, 100 + elapsed]), \
                mock.patch("mahler.tick_health.os.getloadavg", return_value=load), \
                mock.patch.object(scheduler, "tick", side_effect=action or (lambda ctx: None)):
            return scheduler.main_tick(self.cfg, Ledger(self.path), dry_run=dry_run)

    def state(self):
        with closing(Ledger(self.path)) as led:
            return led.tick_health_state(), stored_ticks(led)

    def test_slow_episode_survives_reopen_and_recovers_once(self):
        for duration in (601, 602, 603, 604):
            self.run_tick(duration)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.kwargs.get("priority", "default"), "default")
        message = self.send.call_args.args[2]
        for duration in ("601", "602", "603"):
            self.assertIn(duration, message)
        self.run_tick(600)
        self.run_tick(20)
        self.assertEqual(self.send.call_count, 2)
        state, rows = self.state()
        self.assertFalse(state["alerted"])
        self.assertEqual(rows[-1]["elapsed_seconds"], 20)
        self.assertEqual(rows[-1]["loadavg"], 1.25)
        self.assertEqual(rows[-1]["skipped_passes"], [])
        self.assertEqual(state["last_completed"], rows[-1]["completed_at"])

    def test_stalls_trigger_alert_and_capture_locations_once_per_invocation(self):
        def action(ctx):
            for name in ("sync", "ship", "watchdog"):
                scheduler.run_pass(ctx, name,
                                   lambda: (_ for _ in ()).throw(
                                       scheduler.PassBudgetExceeded("worker:42")),
                                   reap=False)
        for _ in range(3):
            self.run_tick(10, action)
        self.assertEqual(self.send.call_count, 1)
        self.assertIn("sync", self.send.call_args.args[2])
        self.assertIn("worker:42", self.send.call_args.args[2])
        _, rows = self.state()
        self.assertEqual([s["pass"] for s in rows[-1]["stalls"]],
                         ["sync", "ship", "watchdog"])

    def test_interruption_breaks_streak_without_advancing_freshness(self):
        self.run_tick(601)
        self.run_tick(601)
        before, _ = self.state()
        with self.assertRaisesRegex(RuntimeError, "original"):
            self.run_tick(5, lambda ctx: (_ for _ in ()).throw(RuntimeError("original")))
        state, rows = self.state()
        self.assertEqual(state["last_completed"], before["last_completed"])
        self.assertEqual(rows[-1]["status"], "interrupted")
        self.run_tick(601)
        self.assertEqual(self.send.call_count, 0)

    def test_failure_to_send_latches_and_dry_run_does_not_record(self):
        self.send.side_effect = OSError("offline")
        for _ in range(4):
            self.run_tick(601)
        self.assertEqual(self.send.call_count, 1)
        self.run_tick(10, dry_run=True)
        self.assertEqual(len(self.state()[1]), 4)
        self.run_tick(10)
        self.assertEqual(self.send.call_count, 2)

    def test_telemetry_failure_does_not_mask_original_exception(self):
        with mock.patch.object(Ledger, "record_tick_health", side_effect=OSError("disk")):
            with self.assertRaisesRegex(RuntimeError, "original"):
                self.run_tick(1, lambda ctx: (_ for _ in ()).throw(RuntimeError("original")))
            self.assertEqual(self.run_tick(1), 0)

    def test_unavailable_load_and_lock_contention(self):
        with mock.patch("mahler.tick_health.monotonic", side_effect=[1, 2]), \
                mock.patch("mahler.tick_health.os.getloadavg", side_effect=OSError), \
                mock.patch.object(scheduler, "tick"):
            scheduler.main_tick(self.cfg, Ledger(self.path))
        self.assertIsNone(self.state()[1][0]["loadavg"])
        with mock.patch.object(scheduler, "take_lock", return_value=None):
            with closing(Ledger(self.path)) as led:
                scheduler.main_tick(self.cfg, led)
        self.assertEqual(len(self.state()[1]), 1)

    def test_exact_threshold_and_two_stalls_are_healthy(self):
        def action(ctx):
            for _ in range(2):
                scheduler.run_pass(ctx, "sync", lambda: (_ for _ in ()).throw(
                    scheduler.PassBudgetExceeded("worker:42")), reap=False)
            scheduler.run_pass(ctx, "ordinary", lambda: 1 / 0, reap=False)
        for _ in range(3):
            self.run_tick(600, action)
        state, rows = self.state()
        self.assertEqual(self.send.call_count, 0)
        self.assertEqual(len(rows[-1]["stalls"]), 2)
        self.assertEqual(state["unhealthy"], [])

    def test_propagated_timeout_and_nested_watchdog_count_once_each(self):
        def action(ctx):
            def nested():
                scheduler.run_pass(ctx, "watchdog", lambda: (_ for _ in ()).throw(
                    scheduler.PassBudgetExceeded("worker:9")), reap=False)
                raise scheduler.PassBudgetExceeded("other:10")
            scheduler.run_pass(ctx, "outer", nested, reap=False)
            with self.assertRaises(scheduler.GHError):
                scheduler.run_pass(ctx, "sync", lambda: (_ for _ in ()).throw(
                    scheduler.PassBudgetExceeded("sync:11")), reap=False, propagate=True)
        self.run_tick(1, action)
        self.assertEqual([s["pass"] for s in self.state()[1][0]["stalls"]],
                         ["watchdog", "outer", "sync"])

    def test_tick_timestamps_use_utc_wall_clock_not_monotonic(self):
        start = datetime(2026, 12, 1, 0, tzinfo=timezone.utc)
        with mock.patch("mahler.tick_health.utcnow", side_effect=[start, start + timedelta(seconds=12)]):
            self.run_tick(9)
        row = self.state()[1][0]
        self.assertEqual(row["started_at"], start.isoformat())
        self.assertEqual(row["completed_at"], (start + timedelta(seconds=12)).isoformat())
        self.assertEqual(row["elapsed_seconds"], 9)

    def test_stall_telemetry_failure_does_not_change_pass_behavior(self):
        from mahler import tick_health
        def action(ctx):
            with mock.patch.object(tick_health.TickHealth, "stalled", side_effect=OSError("disk")):
                scheduler.run_pass(ctx, "sync", lambda: (_ for _ in ()).throw(
                    scheduler.PassBudgetExceeded("sync:11")), reap=False)
        self.assertEqual(self.run_tick(1, action), 0)

    def test_hard_exit_leaves_freshness_stale_in_console_state(self):
        import os
        import subprocess
        import sys
        import textwrap
        from mahler.console import state as console_state

        root = str(Path(__file__).resolve().parent.parent)
        script = textwrap.dedent(f"""
            import os, sys
            sys.path.insert(0, {root!r})
            from mahler import config, scheduler
            from mahler.ledger import Ledger
            config.STATE = {self.tmp!r}
            config.LOCK_PATH = {self.tmp!r} + "/tick.lock"
            scheduler.tick = lambda ctx: os._exit(75)
            cfg = {{"projects": {{}}, "platforms": {{}}, "tick": {{"max_minutes": 10}}}}
            scheduler.main_tick(cfg, Ledger({self.path!r}))
        """)
        proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 75)

        with closing(Ledger(self.path)) as led:
            th_state = led.tick_health_state()
            self.assertIsNone(th_state["last_completed"])
            self.assertIsNotNone(th_state["in_progress"])
            built = console_state.build(self.cfg, led)
            th = built["tick_health"]
            self.assertFalse(th["fresh"])
            self.assertTrue(th["stale"])
            self.assertEqual(th["freshness"], "missing")
            self.assertIsNotNone(th["in_progress"])

        # A subsequent normal tick completes, clears in_progress, and makes console state fresh.
        self.run_tick(5)
        with closing(Ledger(self.path)) as led:
            built = console_state.build(self.cfg, led)
            th = built["tick_health"]
            self.assertTrue(th["fresh"])
            self.assertFalse(th["stale"])
            self.assertEqual(th["freshness"], "fresh")
            self.assertIsNone(th["in_progress"])
            self.assertIsNotNone(th["last_completed"])

    def test_console_tick_health_freshness_expires_after_budget(self):
        from mahler.console import state as console_state

        start = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        with mock.patch("mahler.tick_health.utcnow", side_effect=[start, start + timedelta(seconds=5)]):
            self.run_tick(5)

        # Within 10-minute budget -> fresh
        with closing(Ledger(self.path, clock=lambda: start + timedelta(minutes=5))) as led:
            th = console_state.build(self.cfg, led)["tick_health"]
            self.assertTrue(th["fresh"])
            self.assertFalse(th["stale"])
            self.assertEqual(th["freshness"], "fresh")

        # Past 10-minute budget (e.g. subsequent tick hard-exited) -> stale
        with closing(Ledger(self.path, clock=lambda: start + timedelta(minutes=11))) as led:
            built = console_state.build(self.cfg, led)
            th = built["tick_health"]
            self.assertFalse(th["fresh"])
            self.assertTrue(th["stale"])
            self.assertEqual(th["freshness"], "stale")
            self.assertGreater(th["age_seconds"], 600)
            self.assertTrue(any(b["kind"] == "TICK HEALTH STALE" for b in built["banners"]))

    def test_stale_bootstrap_latch_restart_failure_rollback_and_rearm(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        with closing(Ledger(self.path)) as led:
            def check(seconds):
                return tick_health.check_stale(led, self.cfg, start + timedelta(seconds=seconds))
            check(0)
            check(-100)
            check(900)
            self.send.assert_not_called()
            self.send.side_effect = OSError("offline")
            with self.assertRaises(OSError):
                check(901)
            self.send.side_effect = None
            check(902)
            self.assertEqual(self.send.call_count, 1)
        with closing(Ledger(self.path)) as led:
            tick_health.check_stale(led, self.cfg, start + timedelta(seconds=903))
            self.assertEqual(self.send.call_count, 1)
            record = {"started_at": iso(start), "completed_at": iso(start + timedelta(seconds=904)),
                      "elapsed_seconds": 10, "status": "completed", "stalls": [],
                      "skipped_passes": [], "loadavg": None}
            led.record_tick_health(record, 600)
            tick_health.check_stale(led, self.cfg, start + timedelta(seconds=904))
            tick_health.check_stale(led, self.cfg, start + timedelta(seconds=1804))
            self.assertEqual(self.send.call_count, 1)
            tick_health.check_stale(led, self.cfg, start + timedelta(seconds=1805))
            self.assertEqual(self.send.call_count, 2)
            self.assertEqual(self.send.call_args.kwargs["priority"], "default")

    def test_competing_checks_claim_only_once_and_release_lock_before_send(self):
        import threading
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        with closing(Ledger(self.path)) as led:
            tick_health.check_stale(led, self.cfg, start)
        barrier = threading.Barrier(2)
        errors = []
        def send(*args, **kwargs):
            with closing(Ledger(self.path)) as other:
                other.set_kv("notification_lock_test", "ok")
        self.send.side_effect = send
        def check():
            try:
                with closing(Ledger(self.path)) as led:
                    barrier.wait(timeout=5)
                    tick_health.check_stale(led, self.cfg, start + timedelta(seconds=901))
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=check) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.send.call_count, 1)

    def test_busy_ledger_is_unavailable_not_an_alert(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        with closing(Ledger(self.path)) as owner, closing(Ledger(self.path)) as checker:
            tick_health.check_stale(owner, self.cfg, start)
            checker.con.execute("PRAGMA busy_timeout=10")
            owner.con.execute("BEGIN IMMEDIATE")
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    tick_health.check_stale(checker, self.cfg, start + timedelta(seconds=901))
                self.send.assert_not_called()
            finally:
                owner.con.execute("ROLLBACK")
            tick_health.check_stale(checker, self.cfg, start + timedelta(seconds=901))
            self.assertEqual(self.send.call_count, 1)

    def test_stale_episode_rearms_even_when_fresh_completion_was_not_polled(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        with closing(Ledger(self.path)) as led:
            tick_health.check_stale(led, self.cfg, start)
            tick_health.check_stale(led, self.cfg, start + timedelta(seconds=901))
            record = {"started_at": iso(start), "completed_at": iso(start + timedelta(seconds=902)),
                      "elapsed_seconds": 2, "status": "completed", "stalls": [],
                      "skipped_passes": [], "loadavg": None}
            led.record_tick_health(record, 600)
            tick_health.check_stale(led, self.cfg, start + timedelta(seconds=1803))
            self.assertEqual(self.send.call_count, 2)

    def test_stale_thresholds_escalate_once_per_episode_and_rearm(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        with closing(Ledger(self.path)) as led:
            def check(seconds):
                return tick_health.check_stale(led, self.cfg, start + timedelta(seconds=seconds))

            check(0)
            check(900)
            self.send.assert_not_called()
            check(901)
            check(3600)
            self.assertEqual(self.send.call_count, 1)
            self.assertEqual(self.send.call_args.kwargs["priority"], "default")
            self.assertIn("15", self.send.call_args.args[2])
            check(3601)
            check(4000)
            self.assertEqual(self.send.call_count, 2)
            self.assertEqual(self.send.call_args.kwargs["priority"], "high")
            self.assertIn("60", self.send.call_args.args[2])

            record = {"started_at": iso(start), "completed_at": iso(start + timedelta(seconds=4001)),
                      "elapsed_seconds": 1, "status": "completed", "stalls": [],
                      "skipped_passes": [], "loadavg": None}
            led.record_tick_health(record, 600)
            check(4001)
            check(4902)
            check(7602)
            self.assertEqual([call.kwargs["priority"] for call in self.send.call_args_list],
                             ["default", "high", "default", "high"])

    def test_first_check_after_hour_sends_both_thresholds_once(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        with closing(Ledger(self.path)) as led:
            tick_health.check_stale(led, self.cfg, start)
            tick_health.check_stale(led, self.cfg, start + timedelta(seconds=3601))
            tick_health.check_stale(led, self.cfg, start + timedelta(seconds=3602))
        self.assertEqual([call.kwargs["priority"] for call in self.send.call_args_list],
                         ["default", "high"])


class PassTimingTests(unittest.TestCase):
    """Per-pass seconds recorded by the real _tick with a fake clock (mahler#2331)."""
    tick = OverBudgetTests.tick
    records = OverBudgetTests.records

    def setUp(self):
        self.durations = {}
        self.errors = {}
        OverBudgetTests.setUp(self)
        self.enterContext(mock.patch("mahler.tick_health.pass_now", lambda: self.now))
        self.project["backups"] = [{"x": 1}, {"x": 2}]
        self.enterContext(mock.patch.object(scheduler, "_project_ok",
                                            side_effect=self.make("project_access", True)))
        self.enterContext(mock.patch.object(scheduler, "record_holds",
                                            side_effect=self.make("record_holds")))
        of = self.enterContext(mock.patch.object(scheduler.capacity, "of"))
        of.return_value.flush.side_effect = self.make("capacity.flush")

    def make(self, dotted, result=None):
        def fn(*a, **k):
            self.calls.append(dotted)
            self.now += self.durations.get(dotted, 0)
            if dotted in self.errors:
                raise self.errors[dotted]
            return False if dotted == "relearn_due" else result
        return fn

    def passes(self):
        return self.records()[1][-1]["passes"]

    def test_durations_recorded_and_summed_by_pass_name(self):
        self.durations = {"sync": 4, "backup.run": 5, "watchdog": 2, "project_access": 11,
                          "record_holds": 13, "capacity.flush": 17, "schedule": 19}
        self.tick()
        passes = self.passes()
        self.assertEqual(passes["sync:proj"], 4)
        self.assertEqual(passes["backup.run"], 10)          # two specs
        self.assertEqual(passes["watchdog"], 6)             # three calls
        self.assertEqual(passes["project_access"], 11)
        self.assertEqual(passes["record_holds"], 13)
        self.assertEqual(passes["capacity.flush"], 17)
        self.assertEqual(passes["schedule"], 19)
        self.assertEqual(self.records()[1][-1]["elapsed_seconds"], 80)

    def test_failed_and_timed_out_passes_are_counted_with_nested_watchdog(self):
        self.durations = {"outbox.drain": 7, "compute_burst": 9, "sync": 3, "watchdog": 2}
        self.errors = {"outbox.drain": RuntimeError("boom"),
                       "compute_burst": scheduler.PassBudgetExceeded("worker:1"),
                       "sync": RuntimeError("sync down")}
        self.tick()
        passes = self.passes()
        # A failed pass reaps through a nested watchdog: counted under both.
        self.assertEqual(passes["outbox.drain"], 9)
        self.assertEqual(passes["compute_burst"], 11)
        self.assertEqual(passes["sync:proj"], 5)
        self.assertEqual(passes["watchdog"], 12)

    def test_skipped_passes_have_no_timing(self):
        self.durations = {"outbox.drain": 900}
        self.tick()
        self.assertNotIn("schedule", self.passes())
        self.assertEqual(self.passes()["outbox.drain"], 900)

    def test_timing_errors_never_break_a_tick(self):
        with mock.patch.object(tick_health.TickHealth, "timed", side_effect=OSError("disk")):
            self.tick()
        self.assertIn("schedule", self.calls)
        self.assertEqual(self.records()[1][-1]["status"], "completed")
        self.assertEqual(self.passes(), {})


def pass_record(at, passes=None, status="completed"):
    record = {"started_at": iso(at), "completed_at": iso(at), "elapsed_seconds": 1,
              "status": status, "stalls": [], "skipped_passes": [], "loadavg": None}
    if passes is not None:
        record["passes"] = passes
    return record


class SustainedSlowdownTests(unittest.TestCase):
    """Alert on ticks well above their recent normal, under the absolute limit (mahler#2332)."""
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def setUp(self):
        self.now = self.start
        self.led = Ledger(":memory:", clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.send = self.enterContext(mock.patch("mahler.notify.send", return_value=True))

    def history(self, count, seconds=360, status="completed"):
        """Seed ticks that are all more than 6 hours old by the time the test starts."""
        for n in range(count):
            at = self.start - timedelta(hours=20) + timedelta(minutes=5 * n)
            self.led.record_tick_health(
                {**pass_record(at, status=status), "elapsed_seconds": seconds}, 600)

    def tick(self, seconds, times=1, stalls=0):
        for _ in range(times):
            self.now += timedelta(seconds=seconds)
            with mock.patch("mahler.tick_health.monotonic", side_effect=[0, seconds]), \
                    mock.patch("mahler.tick_health.utcnow", return_value=self.now):
                health = tick_health.TickHealth()
                health.timed("sync:proj", seconds / 2)
                health.timed("ship", 5)
                for _ in range(stalls):
                    health.stalled("sync", "worker:1")
                health.finish(self.cfg, self.led, True)

    def titles(self):
        return [call.args[1] for call in self.send.call_args_list]

    def test_sustained_rise_alerts_once_with_minutes_and_slowest_passes(self):
        self.history(100)
        self.tick(540, 3)
        self.send.assert_not_called()           # median of the last 6 is not yet slow
        self.tick(540)
        self.assertEqual(self.titles(), ["Mahler ticks are slow"])
        self.assertEqual(self.send.call_args.kwargs.get("priority", "default"), "default")
        message = self.send.call_args.args[2]
        for expected in ("9.0 min", "6.0 min", "sync:proj"):
            self.assertIn(expected, message)
        self.tick(540, 20)
        self.assertEqual(self.send.call_count, 1)

    def test_single_spike_sends_nothing(self):
        self.history(100)
        self.tick(360, 5)
        self.tick(590)
        self.tick(360, 6)
        self.send.assert_not_called()

    def test_small_rise_within_margin_sends_nothing(self):
        self.history(100)
        self.tick(465, 10)                      # under both 1.3x and +90 s of 360 s
        self.send.assert_not_called()

    def test_fewer_than_100_completed_samples_sends_nothing(self):
        self.history(99)
        self.history(50, status="interrupted")  # only completed ticks are samples
        self.tick(540, 10)
        self.send.assert_not_called()

    def test_recent_ticks_are_not_part_of_the_baseline(self):
        self.history(99)
        self.now += timedelta(hours=1)
        self.tick(360, 20)
        self.tick(540, 10)
        self.send.assert_not_called()

    def test_latched_baseline_holds_after_slow_ticks_age_into_history(self):
        self.history(100)
        self.tick(540, 4)
        self.tick(540, 200)                     # 30 hours: slow ticks now dominate history
        self.assertEqual(self.titles(), ["Mahler ticks are slow"])
        self.assertTrue(self.led.tick_health_state()["alerted"])

    def test_recovery_is_sent_once_when_back_near_the_latched_baseline(self):
        self.history(100)
        self.tick(540, 4)
        self.tick(360, 2)                       # one fast tick is not yet a recovery
        self.assertEqual(self.send.call_count, 1)
        self.tick(360, 10)
        self.assertEqual(self.titles(),
                         ["Mahler ticks are slow", "Mahler tick health recovered"])
        self.assertFalse(self.led.tick_health_state()["alerted"])

    def test_absolute_alert_recovers_only_when_both_rules_are_clear(self):
        self.history(100)
        self.tick(660, 3)
        self.assertEqual(self.titles(), ["Mahler ticks are slow"])
        self.tick(540, 10)                      # under the limit, well above normal
        self.assertEqual(self.send.call_count, 1)
        self.tick(360, 6)
        self.assertEqual(self.titles(),
                         ["Mahler ticks are slow", "Mahler tick health recovered"])

    def test_no_recovery_while_the_absolute_rule_is_not_clear(self):
        self.history(100)
        self.tick(540, 4)
        self.tick(360, 10, stalls=3)
        self.assertEqual(self.send.call_count, 1)
        self.tick(360)
        self.assertEqual(self.send.call_count, 2)


class SlowestPassTests(unittest.TestCase):
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def setUp(self):
        self.led = Ledger(":memory:", clock=lambda: self.start)
        self.addCleanup(self.led.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)

    def add(self, passes=None, **kw):
        self.led.record_tick_health(pass_record(self.start, passes, **kw), 600)

    def status(self, as_json):
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            cli.cmd_status(SimpleNamespace(json=as_json, project=None), self.cfg, self.led)
        return buf.getvalue()

    def test_median_max_samples_over_last_twenty_ticks_with_data(self):
        self.add({"old": 1000})                       # falls outside the 20-tick window
        for n in range(1, 21):
            passes = {"a": n, "b": 50, "c": 3, "d": 2, "e": 1, "f": 0.5}
            if n <= 2:
                passes["rare"] = 40 * n
            self.add(passes)
            self.add({})                              # no data: does not use up the window
            self.add()
            self.add({"interrupted": 999}, status="interrupted")
        slowest = tick_health.slowest_passes(self.led)
        self.assertEqual(slowest, [
            {"pass": "rare", "median_seconds": 60, "max_seconds": 80, "samples": 2},
            {"pass": "b", "median_seconds": 50, "max_seconds": 50, "samples": 20},
            {"pass": "a", "median_seconds": 10.5, "max_seconds": 20, "samples": 20},
            {"pass": "c", "median_seconds": 3, "max_seconds": 3, "samples": 20},
            {"pass": "d", "median_seconds": 2, "max_seconds": 2, "samples": 20},
        ])

    def test_status_shows_slowest_passes_in_both_forms(self):
        self.add({"sync:proj": 41.25, "ship": 2})
        self.add({"sync:proj": 90, "ship": 2})
        text = self.status(False)
        self.assertRegex(text, r"sync:proj\D+65\.6\D+90\.0\D+2\b")
        self.assertLess(text.index("sync:proj"), text.index("ship"))
        slowest = json.loads(self.status(True))["tick_health"]["slowest_passes"]
        self.assertEqual(slowest[0], {"pass": "sync:proj", "median_seconds": 65.625,
                                      "max_seconds": 90, "samples": 2})

    def test_status_handles_no_data(self):
        self.assertIn("no data", self.status(False).lower())
        self.assertEqual(json.loads(self.status(True))["tick_health"]["slowest_passes"], [])

    def test_unreadable_pass_data_is_ignored(self):
        self.add({"ship": 2})
        for bad in ("not json", "[1]", '{"x": "slow"}'):
            self.add({"ship": 2})
            self.led.con.execute("UPDATE tick_health SET passes=? WHERE id="
                                 "(SELECT MAX(id) FROM tick_health)", (bad,))
        self.assertEqual([p["pass"] for p in tick_health.slowest_passes(self.led)], ["ship"])

    def test_retention_prunes_pass_history(self):
        self.add({"ancient": 1})
        later = self.start + timedelta(days=8)
        self.led.record_tick_health(pass_record(later, {"ship": 2}), 600)
        self.assertEqual([r["passes"] for r in stored_ticks(self.led)], [{"ship": 2}])
        self.led.con.executemany(
            "INSERT INTO tick_health (started_at, completed_at, elapsed_seconds, status, "
            "stalls, skipped_passes, loadavg, passes) VALUES (?, ?, 1, 'completed', '[]', "
            "'[]', NULL, '{}')", [(iso(later), iso(later))] * 10080)
        self.led.record_tick_health(pass_record(later, {"ship": 3}), 600)
        self.assertEqual(len(stored_ticks(self.led)), 10080)


class PassColumnMigrationTests(unittest.TestCase):
    def test_old_table_gains_passes_and_old_rows_read_empty(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = str(Path(tmp) / "ledger.db")
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        with closing(sqlite3.connect(path)) as con:
            con.execute("CREATE TABLE tick_health (id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, "
                        "completed_at TEXT NOT NULL, elapsed_seconds REAL NOT NULL, "
                        "status TEXT NOT NULL, stalls TEXT NOT NULL, "
                        "skipped_passes TEXT NOT NULL, loadavg REAL)")
            con.execute("INSERT INTO tick_health VALUES (1, ?, ?, 1, 'completed', '[]', '[]', NULL)",
                        (iso(start), iso(start)))
            con.commit()
        with closing(Ledger(path)) as led:
            self.assertIsNone(led.q1("SELECT passes FROM tick_health WHERE id=1")["passes"])
            self.assertEqual(led.tick_pass_history(20), [])
            self.assertEqual(tick_health.slowest_passes(led), [])
            led.record_tick_health(pass_record(start, {"ship": 2}), 600)
        with closing(Ledger(path)) as led:
            self.assertEqual([r["passes"] for r in led.q("SELECT passes FROM tick_health ORDER BY id")],
                             [None, '{"ship": 2}'])
            self.assertEqual(led.tick_pass_history(20), ['{"ship": 2}'])
            self.assertEqual([p["pass"] for p in tick_health.slowest_passes(led)], ["ship"])


if __name__ == "__main__":
    unittest.main()
