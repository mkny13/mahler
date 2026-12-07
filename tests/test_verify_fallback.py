"""No status line but green verify counts as DONE (mahler#17, DESIGN D18).

Tests the three branches:
  1. Fallback DONE: no status line, commits ahead, verify passes → verifying
  2. No commits ahead → failed attempt
  3. Verify fails → failed attempt
Plus the Cline resume-once nudge.
"""

import copy
import json
import os
import shlex
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from mahler import config, finalize, platforms, runner, scheduler
from mahler.ledger import Ledger, iso

NOW = datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)


class FakeGH:
    def __init__(self, state="OPEN"):
        self.state, self.comments = state, []

    def issue_state(self, number):
        return self.state

    def comment(self, number, body):
        self.comments.append(body)


class VerifyFallbackTests(unittest.TestCase):
    """D18 verify-green fallback: no STATUS line, commits ahead + verify → DONE."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["x"] = {
            "verify": "",
            "path": self.tmp, "repo": "x/y",
        }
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
        # Fallback still needs the builder's explicit owner handoff.
        with open(os.path.join(self.tmp, "pr-body.md"), "w") as body:
            body.write("## Manual steps for the owner\nNone\n")
        wt = os.path.join(self.tmp, "wt")
        os.makedirs(wt, exist_ok=True)
        self.run = {"id": self.run_id, "project": "x", "number": 5, "role": "build",
                    "platform": "agy-claude", "epoch": 1, "pid": None, "nudged": 0,
                    "worktree": wt, "branch": "mahler/5-x",
                    "log_path": self.log, "status_path": os.path.join(self.tmp, "exit"),
                    "started_at": iso(NOW), "stop_reason": None}

    def _write_log_no_status(self):
        """An agy log with no STATUS line — the fallback's starting point."""
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"event": "result", "result": {"status": "SUCCESS",
                                 "response": "All tests pass, code pushed."}}) + "\n")

    def finalize(self, commits=1, verify_ok=True, saved_ahead=None):
        if saved_ahead is None:
            saved_ahead = commits
        saved = {"ref": "mahler/snapshot/5-run7", "sha": "abc123", "ahead": saved_ahead, "stat": None} if saved_ahead > 0 else None
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=saved), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "commits_ahead", return_value=commits), \
                mock.patch.object(runner, "start_verify_in_worktree", return_value={"pid": None}), \
                mock.patch.object(runner, "poll_verify_in_worktree", return_value=verify_ok), \
                mock.patch.object(self.ctx, "ping"):
            finalize.finalize(self.ctx, self.run)
            if self.led.get_kv(f"fallback_verify:{self.run_id}"):
                finalize.finalize(self.ctx, self.run)

    def test_slow_verify_returns_before_pass_budget(self):
        self._write_log_no_status()
        self.cfg["projects"]["x"].update(verify="sleep 5", verify_timeout=1)
        saved = {"ref": "mahler/5-x", "sha": "abc", "ahead": 1, "stat": None}
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=saved), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "commits_ahead", return_value=1):
            completed = []
            def action():
                finalize.finalize(self.ctx, self.run)
                completed.append(True)
            scheduler.run_pass(self.ctx, "watchdog", action, budget=.2, reap=False)
            try:
                self.assertEqual(completed, [True])
                self.assertEqual(self.led.item("x", 5)["state"], "working")
                self.assertIsNotNone(self.led.get_kv(f"fallback_verify:{self.run_id}"))
            finally:
                if hasattr(finalize, "cancel_fallback_verify"):
                    finalize.cancel_fallback_verify(self.ctx, self.run)

    def last_event(self):
        rows = self.led.q("SELECT detail FROM events WHERE project='x' AND number=5 "
                          "AND kind='state' ORDER BY at DESC LIMIT 1")
        return rows[0]["detail"] if rows else ""

    def test_fallback_done_commits_ahead_and_verify_green(self):
        """No status line, commits ahead, verify passes → verifying (the conductor ships it)."""
        self._write_log_no_status()
        self.finalize(commits=3, verify_ok=True)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "verifying")
        self.assertEqual(item["attempts"], 0)          # not a failed attempt
        self.assertIn("verify-green fallback", self.last_event())
        # The kv flag tells the conductor to write 'unconfirmed' in the PR body
        self.assertEqual(self.led.get_kv("unconfirmed:x#5"), "1")

    def test_fallback_done_uncommitted_snapshot_and_verify_green(self):
        """No status line, 0 commits ahead in worktree, but snapshot has uncommitted
        work and verify passes → verifying (mahler#145)."""
        self._write_log_no_status()
        self.finalize(commits=0, verify_ok=True, saved_ahead=2)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "verifying")
        self.assertEqual(item["attempts"], 0)
        self.assertIn("verify-green fallback", self.last_event())
        self.assertEqual(self.led.get_kv("unconfirmed:x#5"), "1")

    def _errored_run(self, launch_head, head, dirty=False):
        """A cline run that exits 1 with an error; the branch already had commits."""
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"type": "error", "message": "boom"}) + "\n")
        with open(self.run["status_path"], "w") as fh:
            fh.write("1")
        self.led.set_kv(f"launch_head:{self.run_id}", launch_head)
        with mock.patch.object(runner, "head_sha", return_value=head), \
                mock.patch.object(runner, "worktree_dirty", return_value=dirty):
            self.finalize(commits=3, verify_ok=True)

    def test_errored_run_with_no_new_work_does_not_fall_back(self):
        """mahler#1485: a dead run on a branch with old green commits is no build."""
        self._errored_run("aaa", "aaa")
        item = self.led.item("x", 5)
        self.assertNotEqual(item["state"], "verifying")
        self.assertIsNone(self.led.get_kv("unconfirmed:x#5"))

    def test_errored_run_that_committed_still_falls_back(self):
        self._errored_run("aaa", "bbb")
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")

    def test_errored_run_with_uncommitted_work_still_falls_back(self):
        self._errored_run("aaa", "aaa", dirty=True)
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")

    def _waiting_log(self):
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"event": "result", "result": {"status": "SUCCESS",
                                 "response": "The full test suite passed. I'm waiting on the random and strict runners to finish."}}) + "\n")
        with open(self.run["status_path"], "w") as fh:
            fh.write("1")
        self.led.upsert_item("x", 5, attempts=2)

    def test_inherited_work_waiting_on_verify_can_fall_back(self):
        self._waiting_log()
        self.led.set_kv(f"launch_head:{self.run_id}", "aaa")
        with mock.patch.object(runner, "head_sha", return_value="aaa"), \
                mock.patch.object(runner, "worktree_dirty", return_value=False):
            self.finalize(commits=3)
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        self.assertEqual(self.led.item("x", 5)["attempts"], 2)

    def test_waiting_on_verify_red_preserves_attempts(self):
        self._waiting_log()
        self.finalize(commits=2, verify_ok=False)
        self.assertEqual(self.led.item("x", 5)["state"], "waiting")
        self.assertEqual(self.led.item("x", 5)["attempts"], 2)

    def test_waiting_on_verify_skipped_with_snapshot_preserves_attempts(self):
        self._waiting_log()
        self.cfg["projects"]["x"]["verify"] = ""
        self.finalize(commits=0, saved_ahead=2)
        self.assertEqual(self.led.item("x", 5)["state"], "waiting")
        self.assertEqual(self.led.item("x", 5)["attempts"], 2)

    def test_verification_in_progress_catches_all_agent_patterns(self):
        """mahler#1832: 15797/15802/15850/15854/15857 last words must not burn an attempt."""
        for words in (
                "Re-armed the watch; the random and strict runners are still running.",
                "The randomized runner is still active. The remaining work is verification "
                "and the local completion checkpoint.",
                "I'll rerun the verification suite to confirm.",
                "I'll inspect the failure in the test run and fix it.",
        ):
            with self.subTest(words=words):
                self.led.upsert_item("x", 5, state="working", attempts=2)
                with open(self.log, "w") as fh:
                    fh.write(json.dumps({"event": "result", "result": {
                        "status": "SUCCESS", "response": words}}) + "\n")
                with open(self.run["status_path"], "w") as fh:
                    fh.write("1")
                self.cfg["projects"]["x"]["verify"] = ""
                self.finalize(commits=0, saved_ahead=2)
                item = self.led.item("x", 5)
                self.assertEqual(item["state"], "waiting")
                self.assertEqual(item["attempts"], 2)

    def test_verification_in_progress_catches_1957_log_tails(self):
        """mahler#1957: runs 16939/16931/16924/16916 last words must not burn an attempt."""
        for words in (
                "Running `python3 -m mahler.repo_guard` and `python3 -m unittest discover -s tests` "
                "on the existing branch commit; waiting for completion.",
                "Running `mahler.repo_guard` and the full `unittest` suite; waiting for completion.",
                "All pass. Commit, then run the full verification suite.",
                "I'm still working on this. The full-suite run shows one failure\u2026 I'm re-running "
                "with the failure names saved to a file.",
        ):
            with self.subTest(words=words):
                self.led.upsert_item("x", 5, state="working", attempts=2)
                with open(self.log, "w") as fh:
                    fh.write(json.dumps({"event": "result", "result": {
                        "status": "SUCCESS", "response": words}}) + "\n")
                with open(self.run["status_path"], "w") as fh:
                    fh.write("1")
                self.cfg["projects"]["x"]["verify"] = ""
                self.finalize(commits=0, saved_ahead=2)
                item = self.led.item("x", 5)
                self.assertEqual(item["state"], "waiting")
                self.assertEqual(item["attempts"], 2)

    def test_waiting_without_saved_work_still_costs_attempt(self):
        self._waiting_log()
        self.finalize(commits=0)
        self.assertEqual(self.led.item("x", 5)["attempts"], 3)
        self.assertNotEqual(self.led.item("x", 5)["state"], "waiting")

    def test_no_commits_ahead_is_failed_attempt(self):
        """No status line, 0 commits ahead and no uncommitted snapshot → failed attempt, as today."""
        self._write_log_no_status()
        self.finalize(commits=0, verify_ok=True, saved_ahead=0)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["attempts"], 1)
        self.assertIn("attempt 1 failed", self.last_event())

    def test_verify_fails_is_failed_attempt(self):
        """No status line, commits ahead, verify fails → failed attempt."""
        self._write_log_no_status()
        self.finalize(commits=2, verify_ok=False)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["attempts"], 1)
        self.assertIn("attempt 1 failed", self.last_event())

    def test_no_verify_command_skips_fallback(self):
        """When the project has no verify command, the fallback is skipped."""
        self.cfg["projects"]["x"]["verify"] = ""
        self._write_log_no_status()
        self.finalize(commits=3, verify_ok=True)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["attempts"], 1)

    def test_fallback_with_timeout_fires_when_verify_green(self):
        """A run stopped for timeout gets fallback if verify passes (mahler#145)."""
        self._write_log_no_status()
        self.run["stop_reason"] = "timeout"
        self.finalize(commits=3, verify_ok=True)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "verifying")
        self.assertEqual(item["attempts"], 0)
        self.assertIn("verify-green fallback", self.last_event())

    def test_fallback_with_timeout_and_uncommitted_snapshot_fires(self):
        """A timed-out run with only uncommitted changes snapshotted gets fallback if verify passes."""
        self._write_log_no_status()
        self.run["stop_reason"] = "timeout"
        self.finalize(commits=0, verify_ok=True, saved_ahead=2)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "verifying")
        self.assertEqual(item["attempts"], 0)

    def test_fallback_with_timeout_fails_when_verify_red(self):
        """A run stopped for timeout with failing verify fails the attempt."""
        self._write_log_no_status()
        self.run["stop_reason"] = "timeout"
        self.finalize(commits=3, verify_ok=False)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["attempts"], 1)
        self.assertIn("attempt 1 failed", self.last_event())

    def test_non_timeout_stop_reason_doesnt_fire_verify_fallback(self):
        """A run stopped for e.g. parked or quota doesn't fire verify fallback."""
        self._write_log_no_status()
        self.run["stop_reason"] = "parked"
        self.finalize(commits=3, verify_ok=True)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "parked")
        self.assertEqual(item["attempts"], 0)


class ClineNudgeTests(unittest.TestCase):
    """Cline resume-once: end with no STATUS and finishReason==completed → nudge."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["x"] = {"path": self.tmp, "repo": "x/y"}
        self.cfg["projects"]["x"]["worktree_root"] = self.tmp
        self.enterContext(mock.patch.object(config, "RUNS_DIR", os.path.join(self.tmp, "runs")))
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.led.upsert_item("x", 5, state="working", priority=2, sorted_at=iso(NOW))
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh = FakeGH()
        self.run_id = self.led.create_run(project="x", number=5, role="build",
                                          platform="cline-free", epoch=1, status="running")
        self.led.claim("x", 5, f"run:{self.run_id}", "auto",
                       self.cfg["defaults"]["auto_lease_minutes"],
                       platform="cline-free", run_id=self.run_id)
        self.log = os.path.join(self.tmp, "agent.log")
        self.exit_path = os.path.join(self.tmp, "exit")
        wt = os.path.join(self.tmp, "wt")
        os.makedirs(wt, exist_ok=True)
        self.run = {"id": self.run_id, "project": "x", "number": 5, "role": "build",
                    "platform": "cline-free", "epoch": 1, "pid": None, "nudged": 0,
                    "worktree": wt, "branch": "mahler/5-x",
                    "log_path": self.log, "status_path": self.exit_path,
                    "started_at": iso(NOW), "stop_reason": None}

    def _write_cline_log_completed_no_status(self):
        """A Cline log with finishReason=completed but no STATUS line."""
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"type": "run_result",
                                 "text": "Now I'll run the backup...",
                                 "finishReason": "completed"}) + "\n")
        # Exit code 0
        with open(self.exit_path, "w") as fh:
            fh.write("0\n")

    def _write_cline_log_error_no_status(self):
        """A Cline log with a non-completed finish."""
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"type": "run_result",
                                 "text": "Error happened",
                                 "finishReason": "error"}) + "\n")
        with open(self.exit_path, "w") as fh:
            fh.write("1\n")

    def test_cline_nudge_fires_on_completed_no_status(self):
        """Cline exit=0, finishReason=completed, no STATUS → nudge once."""
        self._write_cline_log_completed_no_status()
        fake_proc = mock.MagicMock()
        fake_proc.pid = 99999
        fake_proc.communicate.return_value = ("", "")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "commits_ahead", return_value=0), \
                mock.patch.object(runner, "fence_hooks", return_value="/tmp/hooks"), \
                mock.patch("subprocess.Popen", return_value=fake_proc) as popen:
            finalize.finalize(self.ctx, self.run)
        # The run should be back to "running" (resumed), not ended
        db_run = self.led.run(self.run_id)
        self.assertEqual(db_run["status"], "running")
        self.assertEqual(db_run["nudged"], 1)
        self.assertEqual(db_run["pid"], 99999)
        # The item stays in working (not failed)
        self.assertEqual(self.led.item("x", 5)["state"], "working")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        # Popen was called to resume cline
        popen.assert_called_once()
        argv_str = popen.call_args[0][0][2]  # shell command
        self.assertNotIn("--id", argv_str)
        self.assertIn("Carry on", argv_str)
        self.assertIn("< ", argv_str)
        self.assertIn("resume-1.md", argv_str)

    def test_kilo_nudge_shell_string_quotes_session_id(self):
        """mahler#74: the session id comes from kilo events —
        treat it as untrusted. It must be shlex-quoted inside the /bin/sh -c
        string, never able to break out and run as shell."""
        self.run["platform"] = "kilo"
        self.enterContext(mock.patch.dict(os.environ, {"HOME": self.tmp}))
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"type": "step_finish", "sessionID": "x'; touch /tmp/mahler-pwned; '",
                                 "part": {"type": "step-finish"}}) + "\n")
        with open(self.exit_path, "w") as fh:
            fh.write("0\n")
        fake_proc = mock.MagicMock()
        fake_proc.pid = 99997
        fake_proc.communicate.return_value = ("", "")
        evil_session = "x'; touch /tmp/mahler-pwned; '"
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "commits_ahead", return_value=0), \
                mock.patch.object(runner, "fence_hooks", return_value="/tmp/hooks"), \
                mock.patch("subprocess.Popen", return_value=fake_proc) as popen, \
                mock.patch.object(platforms, "kilo_exe", return_value="/usr/local/bin/kilo"):
            finalize.finalize(self.ctx, self.run)
        popen.assert_called_once()
        shell = popen.call_args[0][0][2]
        self.assertIn(shlex.quote(evil_session), shell)
        self.assertIn("--session", shell)

    def test_cline_nudge_handles_sqlite_row(self):
        """Regression test for mahler#165: _try_cline_nudge must accept sqlite3.Row."""
        self._write_cline_log_completed_no_status()
        fake_proc = mock.MagicMock()
        fake_proc.pid = 99998
        fake_proc.communicate.return_value = ("", "")
        # Ensure the DB run has matching paths
        self.led.update_run(self.run_id, log_path=self.log, status_path=self.exit_path,
                            worktree=self.run["worktree"])
        row = self.led.run(self.run_id)
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "commits_ahead", return_value=0), \
                mock.patch.object(runner, "fence_hooks", return_value="/tmp/hooks"), \
                mock.patch("subprocess.Popen", return_value=fake_proc) as popen:
            finalize.finalize(self.ctx, row)
        db_run = self.led.run(self.run_id)
        self.assertEqual(db_run["status"], "running")
        self.assertEqual(db_run["nudged"], 1)
        popen.assert_called_once()

    def test_cline_nudge_capped_at_two(self):
        """A run that was nudged twice (nudged=2) is not nudged a third time."""
        self._write_cline_log_completed_no_status()
        self.run["nudged"] = 2   # already nudged twice
        self.led.update_run(self.run_id, nudged=2)
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["attempts"], 1)

    def test_cline_nudge_fires_second_time_when_nudged_once(self):
        """A run that was nudged once (nudged=1) resumes a second time."""
        self._write_cline_log_completed_no_status()
        self.run["nudged"] = 1   # already nudged once
        self.led.update_run(self.run_id, nudged=1)
        fake_proc = mock.MagicMock()
        fake_proc.pid = 99995
        fake_proc.communicate.return_value = ("", "")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "commits_ahead", return_value=0), \
                mock.patch.object(runner, "fence_hooks", return_value="/tmp/hooks"), \
                mock.patch("subprocess.Popen", return_value=fake_proc) as popen:
            finalize.finalize(self.ctx, self.run)
        db_run = self.led.run(self.run_id)
        self.assertEqual(db_run["status"], "running")
        self.assertEqual(db_run["nudged"], 2)
        popen.assert_called_once()

    def test_cline_nudge_skipped_on_non_zero_exit(self):
        """Cline exit=1 → no nudge, straight to failed attempt. finishReason
        is still 'completed' (log["ok"]=True) so only the exit-code guard
        can be responsible for skipping the nudge here."""
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"type": "run_result", "text": "partway there",
                                 "finishReason": "completed"}) + "\n")
        with open(self.exit_path, "w") as fh:
            fh.write("1\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch("subprocess.Popen") as popen:
            finalize.finalize(self.ctx, self.run)
        popen.assert_not_called()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["attempts"], 1)

    def test_cline_nudge_skipped_when_not_completed_despite_zero_exit(self):
        """Cline exit=0 but finishReason != 'completed' (log["ok"]=False) →
        no nudge. Isolates the ok-flag guard from the exit-code guard above."""
        self._write_cline_log_error_no_status()      # finishReason=error, exit=1
        with open(self.exit_path, "w") as fh:
            fh.write("0\n")                           # override: exit is clean
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch("subprocess.Popen") as popen:
            finalize.finalize(self.ctx, self.run)
        popen.assert_not_called()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["attempts"], 1)

    def test_non_cline_platform_skips_nudge(self):
        """An agy run without STATUS doesn't get the Cline nudge."""
        self.run["platform"] = "agy-claude"
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"event": "result", "result": {"status": "SUCCESS",
                                 "response": "Done."}}) + "\n")
        with open(self.exit_path, "w") as fh:
            fh.write("0\n")
        # No verify configured → fallback won't fire; nudge skipped for non-cline
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["attempts"], 1)

    def test_verify_fallback_beats_cline_nudge(self):
        """When verify passes, the fallback fires — no nudge needed."""
        self.cfg["projects"]["x"]["verify"] = "true"
        self._write_cline_log_completed_no_status()
        with open(os.path.join(self.tmp, "pr-body.md"), "w") as body:
            body.write("## Manual steps for the owner\nNone\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot",
                                  return_value={"ref": "mahler/snapshot/5-run7",
                                                "sha": "abc", "ahead": 2, "stat": None}), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "commits_ahead", return_value=2), \
                mock.patch.object(finalize, "_try_verify_fallback", return_value=True), \
                mock.patch.object(self.ctx, "ping"):
            finalize.finalize(self.ctx, self.run)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "verifying")  # fallback DONE, not nudge
        self.assertEqual(item["attempts"], 0)


class PRBodyUnconfirmedTests(unittest.TestCase):
    """The PR body carries a note when the agent didn't confirm."""

    def test_pr_body_with_unconfirmed_note(self):
        from mahler.gh import pr_body
        body = pr_body(5, "wired the exporter", unconfirmed=True)
        self.assertIn("did not end with a STATUS line", body)
        self.assertIn("Fixes #5", body)
        self.assertIn("wired the exporter", body)

    def test_pr_body_without_unconfirmed_note(self):
        from mahler.gh import pr_body
        body = pr_body(5, "wired the exporter", unconfirmed=False)
        self.assertNotIn("did not end with a STATUS line", body)

    def test_consecutive_verify_wait_capped(self):
        """mahler#1976: Two consecutive verify_wait endings on one item
        no longer loop forever. The second hit clears the counter and
        routes to _retry, consuming an attempt."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["x"] = {
            "verify": "",
            "path": self.tmp, "repo": "x/y",
        }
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
        with open(os.path.join(self.tmp, "pr-body.md"), "w") as body:
            body.write("## Manual steps for the owner\nNone\n")
        wt = os.path.join(self.tmp, "wt")
        os.makedirs(wt, exist_ok=True)
        self.run = {"id": self.run_id, "project": "x", "number": 5, "role": "build",
                    "platform": "agy-claude", "epoch": 1, "pid": None, "nudged": 0,
                    "worktree": wt, "branch": "mahler/5-x",
                    "log_path": self.log, "status_path": os.path.join(self.tmp, "exit"),
                    "started_at": iso(NOW), "stop_reason": None}

        # First finalize ending: verify_wait (no STATUS line, first time)
        # Simulate a run that ends in waiting state
        from mahler import finalize
        import json
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"event": "result", "result": {
                "status": "SUCCESS", "response": "Verification in progress; the test suite is still running."}}) + "\n")
        with open(self.run["status_path"], "w") as fh:
            fh.write("1")
        # First run: ends with verify_wait → goes to waiting
        self.cfg["projects"]["x"]["verify"] = ""
        # We need to simulate the first verify_wait ending
        # Set up the item with verify_wait state
        self.led.upsert_item("x", 5, state="working", attempts=0)
        run2 = {"id": self.led.create_run(project="x", number=5, role="build",
                                            platform="agy-claude", epoch=2, status="running"),
                "project": "x", "number": 5, "role": "build",
                "epoch": 2, "pid": None, "nudged": 0,
                "worktree": wt, "branch": "mahler/5-x",
                "log_path": self.log, "status_path": os.path.join(self.tmp, "exit"),
                "started_at": iso(NOW), "stop_reason": None, "platform": "agy-claude"}
        # Claim the new run
        self.led.claim("x", 5, f"run:{run2['id']}", "auto",
                       self.cfg["defaults"]["auto_lease_minutes"],
                       platform="agy-claude", run_id=run2['id'])
        # First finalize: ends without STATUS, first verify_wait → waiting
        with mock.patch.object(runner, "snapshot", return_value={"ref": "mahler/5-x", "sha": "abc", "ahead": 1, "stat": None}), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "commits_ahead", return_value=1), \
                mock.patch.object(runner, "start_verify_in_worktree", return_value={"pid": None}), \
                mock.patch.object(runner, "poll_verify_in_worktree", return_value=True), \
                mock.patch.object(finalize, "_try_verify_fallback", return_value=True), \
                mock.patch.object(self.ctx, "ping"):
            finalize.finalize(self.ctx, run2)
        item = self.led.item("x", 5)
        # After first verify_wait, item should be in waiting or verifying via fallback
        self.assertIn(item["state"], ("waiting", "verifying"))
        # Verify the wait counter was set
        wait_count = int(self.led.get_kv(f"verify-wait-count:x#5") or "0")
        self.assertEqual(wait_count, 1)

    def test_second_consecutive_verify_wait_routes_to_retry(self):
        """mahler#1976: Second consecutive verify_wait on same item clears counter
        and routes to _retry, consuming an attempt (no third identical wait)."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["x"] = {
            "verify": "",
            "path": self.tmp, "repo": "x/y",
        }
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
        with open(os.path.join(self.tmp, "pr-body.md"), "w") as body:
            body.write("## Manual steps for the owner\nNone\n")
        wt = os.path.join(self.tmp, "wt")
        os.makedirs(wt, exist_ok=True)
        self.run = {"id": self.run_id, "project": "x", "number": 5, "role": "build",
                    "platform": "agy-claude", "epoch": 1, "pid": None, "nudged": 0,
                    "worktree": wt, "branch": "mahler/5-x",
                    "log_path": self.log, "status_path": os.path.join(self.tmp, "exit"),
                    "started_at": iso(NOW), "stop_reason": None}

        # Simulate two consecutive verify_wait endings
        from mahler import finalize
        import json

        # First finalize: ends without STATUS, first verify_wait → waiting
        # Set verify_wait count to 1 by manually setting the KV
        self.led.set_kv(f"verify-wait-count:x#5", "1")
        # Mock the run to end without STATUS
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"event": "result", "result": {
                "status": "SUCCESS", "response": "The full test suite passed."}}) + "\n")
        with open(self.run["status_path"], "w") as fh:
            fh.write("1")
        # Second finalize: ends without STATUS, second verify_wait → should retry
        with mock.patch.object(runner, "snapshot", return_value={"ref": "mahler/5-x", "sha": "abc", "ahead": 1, "stat": None}), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "commits_ahead", return_value=1), \
                mock.patch.object(runner, "start_verify_in_worktree", return_value={"pid": None}), \
                mock.patch.object(runner, "poll_verify_in_worktree", return_value=True), \
                mock.patch.object(finalize, "_try_verify_fallback", return_value=True), \
                mock.patch.object(self.ctx, "ping"):
            finalize.finalize(self.ctx, self.run)
        item = self.led.item("x", 5)
        # After second consecutive verify_wait, should be in ready (via _retry), not waiting
        self.assertEqual(item["state"], "ready")
        # attempts should have been incremented
        self.assertEqual(item["attempts"], 1)
        # Counter should be cleared
        wait_count = self.led.get_kv(f"verify-wait-count:x#5")
        self.assertIsNone(wait_count)

    def test_verify_wait_counter_cleared_on_done(self):
        """mahler#1976: Counter cleared when item finishes via _ended_done."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["x"] = {
            "verify": "",
            "path": self.tmp, "repo": "x/y",
        }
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
        with open(os.path.join(self.tmp, "pr-body.md"), "w") as body:
            body.write("## Manual steps for the owner\nNone\n")
        wt = os.path.join(self.tmp, "wt")
        os.makedirs(wt, exist_ok=True)
        self.run = {"id": self.run_id, "project": "x", "number": 5, "role": "build",
                    "platform": "agy-claude", "epoch": 1, "pid": None, "nudged": 0,
                    "worktree": wt, "branch": "mahler/5-x",
                    "log_path": self.log, "status_path": os.path.join(self.tmp, "exit"),
                    "started_at": iso(NOW), "stop_reason": None}

        from mahler import finalize
        import json

        # Set verify_wait count to 1
        self.led.set_kv(f"verify-wait-count:x#5", "1")
        # End via DONE (simulate _ended_done)
        ending = finalize.Ending(self.ctx, self.run, self.led.item("x", 5),
            self.ctx.policy("x"), {"final": "STATUS: DONE done"}, "cline", "DONE", "done", None, "DONE")
        finalize._ended_done(ending)
        # Counter should be cleared
        wait_count = self.led.get_kv(f"verify-wait-count:x#5")
        self.assertIsNone(wait_count)

    def test_verify_wait_counter_cleared_on_apply_verify_fallback(self):
        """mahler#1976: Counter cleared when item finishes via _apply_verify_fallback."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["x"] = {
            "verify": "",
            "path": self.tmp, "repo": "x/y",
        }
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
        with open(os.path.join(self.tmp, "pr-body.md"), "w") as body:
            body.write("## Manual steps for the owner\nNone\n")
        wt = os.path.join(self.tmp, "wt")
        os.makedirs(wt, exist_ok=True)
        self.run = {"id": self.run_id, "project": "x", "number": 5, "role": "build",
                    "platform": "agy-claude", "epoch": 1, "pid": None, "nudged": 0,
                    "worktree": wt, "branch": "mahler/5-x",
                    "log_path": self.log, "status_path": os.path.join(self.tmp, "exit"),
                    "started_at": iso(NOW), "stop_reason": None}

        from mahler import finalize

        # Set verify_wait count to 1
        self.led.set_kv(f"verify-wait-count:x#5", "1")
        # Apply verify fallback
        finalize._apply_verify_fallback(finalize.Ending(self.ctx, self.run, self.led.item("x", 5),
            self.ctx.policy("x"), {"final": "STATUS: DONE done"}, "cline", "DONE", "done", None, "DONE"))
        # Counter should be cleared
        wait_count = self.led.get_kv(f"verify-wait-count:x#5")
        self.assertIsNone(wait_count)

    def test_verify_wait_counter_cleared_on_park_needs_you(self):
        """mahler#1976: Counter cleared when item finishes via _park_needs_you."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["x"] = {
            "verify": "",
            "path": self.tmp, "repo": "x/y",
        }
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
        with open(os.path.join(self.tmp, "pr-body.md"), "w") as body:
            body.write("## Manual steps for the owner\nNone\n")
        wt = os.path.join(self.tmp, "wt")
        os.makedirs(wt, exist_ok=True)
        self.run = {"id": self.run_id, "project": "x", "number": 5, "role": "build",
                    "platform": "agy-claude", "epoch": 1, "pid": None, "nudged": 0,
                    "worktree": wt, "branch": "mahler/5-x",
                    "log_path": self.log, "status_path": os.path.join(self.tmp, "exit"),
                    "started_at": iso(NOW), "stop_reason": None}

        from mahler import finalize

        # Set verify_wait count to 1
        self.led.set_kv(f"verify-wait-count:x#5", "1")
        # Park needs you
        ending = finalize.Ending(self.ctx, self.run, self.led.item("x", 5),
            self.ctx.policy("x"), {"final": "needs_you thing"}, "cline", "NEEDS-YOU", "needs_you", None, "needs_you")
        finalize._park_needs_you(ending)
        # Counter should be cleared
        wait_count = self.led.get_kv(f"verify-wait-count:x#5")
        self.assertIsNone(wait_count)

    def test_verify_wait_counter_cleared_on_normal_retry(self):
        """mahler#1976: Counter cleared on normal _retry (not verify_wait)."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["x"] = {
            "verify": "",
            "path": self.tmp, "repo": "x/y",
        }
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
        with open(os.path.join(self.tmp, "pr-body.md"), "w") as body:
            body.write("## Manual steps for the owner\nNone\n")
        wt = os.path.join(self.tmp, "wt")
        os.makedirs(wt, exist_ok=True)
        self.run = {"id": self.run_id, "project": "x", "number": 5, "role": "build",
                    "platform": "agy-claude", "epoch": 1, "pid": None, "nudged": 0,
                    "worktree": wt, "branch": "mahler/5-x",
                    "log_path": self.log, "status_path": os.path.join(self.tmp, "exit"),
                    "started_at": iso(NOW), "stop_reason": None}

        from mahler import finalize

        # Set verify_wait count to 1, then do a normal retry (not verify_wait)
        self.led.set_kv(f"verify-wait-count:x#5", "1")
        # Normal _retry path - end with no STATUS, no verify_wait
        ending = finalize.Ending(self.ctx, self.run, self.led.item("x", 5),
            self.ctx.policy("x"), {"final": "STATUS: DONE done"}, "cline", "DONE", "done", None, "DONE")
        finalize._retry(ending)
        # Counter should be cleared
        wait_count = self.led.get_kv(f"verify-wait-count:x#5")
        self.assertIsNone(wait_count)
if __name__ == "__main__":
    unittest.main()
