"""A tick that stalls must give up its lock (mahler#2073)."""
import fcntl
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path
from unittest import mock

import tests
from mahler import config, runner, scheduler

tests.install_runner_guard()

ROOT = Path(__file__).resolve().parent.parent


class SnapshotDeadlineTests(unittest.TestCase):
    def test_snapshot_whose_git_never_returns_times_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir, wt = Path(tmp) / "bin", Path(tmp) / "wt"
            bin_dir.mkdir()
            wt.mkdir()
            fake = bin_dir / "git"
            fake.write_text("#!/bin/sh\nexec sleep 3600\n")
            fake.chmod(0o755)
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
            with mock.patch.dict(os.environ, {"PATH": env["PATH"]}), \
                    mock.patch.object(config, "RUNS_DIR", tmp):
                with self.assertRaises(runner._FsTimeout):
                    runner.snapshot(tmp, str(wt), 1, 1, "main", budget=.3)

    def test_lessons_file_that_is_a_fifo_is_refused_not_waited_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            fifo = os.path.join(tmp, "lessons-suppressed")
            os.mkfifo(fifo)
            with self.assertRaises(runner.GitError):
                runner._read_regular(fifo)
            self.assertEqual(runner._read_regular(os.path.join(tmp, "missing")), "")


class StallGuardTests(unittest.TestCase):
    def tearDown(self):
        scheduler._hard.update(deadline=None, name=None)

    def test_guard_exits_past_the_deadline_and_pings(self):
        exits = []
        stop = threading.Event()
        scheduler._hard.update(deadline=0, name="watchdog")
        with mock.patch.object(scheduler.notify, "send") as send, \
                mock.patch("builtins.print"):
            scheduler._stall_guard({}, stop, poll=.01, exit_fn=exits.append,
                                   clock=lambda: 1.0)
        self.assertEqual(exits, [scheduler.STALL_EXIT_CODE])
        self.assertEqual(send.call_args.kwargs.get("priority", "default"), "default")

    def test_guard_idle_without_a_pass(self):
        stop = threading.Event()
        threading.Timer(.05, stop.set).start()
        exits = []
        scheduler._stall_guard({}, stop, poll=.01, exit_fn=exits.append)
        self.assertEqual(exits, [])

    def test_run_pass_arms_then_restores_the_hard_deadline(self):
        seen = []
        ctx = mock.Mock(_last_watchdog=None)
        scheduler.run_pass(ctx, "p", lambda: seen.append(dict(scheduler._hard)),
                           reap=False)
        self.assertEqual(seen[0]["name"], "p")
        self.assertIsNotNone(seen[0]["deadline"])
        self.assertEqual(scheduler._hard, {"deadline": None, "name": None})


class StuckTickReleasesLockTests(unittest.TestCase):
    def test_pass_that_ignores_its_alarm_exits_the_tick_and_frees_the_lock(self):
        """Simulates a snapshot parked in the kernel: the pass swallows SIGALRM's
        unwind and never returns. The guard must end the process, and the next
        tick must be able to take tick.lock."""
        with tempfile.TemporaryDirectory() as tmp:
            script = textwrap.dedent(f"""
                import sys, time
                sys.path.insert(0, {str(ROOT)!r})
                from mahler import config, scheduler
                from mahler.ledger import Ledger
                config.STATE = {tmp!r}
                config.LOCK_PATH = {tmp!r} + "/tick.lock"
                scheduler.HARD_STALL_GRACE = .2
                def never_returns():
                    while True:
                        try:
                            time.sleep(60)
                        except BaseException:
                            pass
                def tick(ctx):
                    scheduler.run_pass(ctx, "watchdog", never_returns, budget=.1, reap=False)
                scheduler.tick = tick
                orig = scheduler.start_stall_guard
                scheduler.start_stall_guard = lambda cfg: orig(cfg, poll=.05)
                cfg = {{"projects": {{}}, "platforms": {{}}}}
                sys.exit(scheduler.main_tick(cfg, Ledger(":memory:")))
            """)
            proc = subprocess.run([sys.executable, "-c", script], capture_output=True,
                                  text=True, timeout=30)
            self.assertEqual(proc.returncode, scheduler.STALL_EXIT_CODE, proc.stderr)
            self.assertIn("tick stalled past its budget in pass=watchdog", proc.stdout)
            with open(os.path.join(tmp, "tick.lock"), "w") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)   # raises if still held


if __name__ == "__main__":
    unittest.main()
