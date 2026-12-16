"""Completed tick health and durable notification episodes."""
import copy
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from mahler import config, scheduler
from mahler.ledger import Ledger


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
            return led.tick_health_state(), led.tick_health_records()

    def test_slow_episode_survives_reopen_and_recovers_once(self):
        for duration in (601, 602, 603, 604):
            self.run_tick(duration)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.kwargs["priority"], "high")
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


if __name__ == "__main__":
    unittest.main()
