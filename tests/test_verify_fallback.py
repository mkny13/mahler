"""No status line but green verify counts as DONE (mahler#17, DESIGN D18).

Tests the three branches:
  1. Fallback DONE: no status line, commits ahead, verify passes → verifying
  2. No commits ahead → failed attempt
  3. Verify fails → failed attempt
Plus the Cline resume-once nudge, and, on a real repository, that the commit
verified is the commit shipped (mahler#2362).
"""

import copy
import json
import os
import shlex
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

import tests
from mahler import config, finalize, platforms, runner, scheduler, watchdog
from mahler.ledger import Ledger, iso

NOW = datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)


def sh(cwd, *args):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def init_repo(path):
    """A repository with one commit at `path`. -> that commit's SHA"""
    sh(os.path.dirname(path), "git", "init", "-q", "-b", "main", path)
    for key, value in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false")):
        sh(path, "git", "config", key, value)
    sh(path, "git", "commit", "-q", "--allow-empty", "-m", "init")
    return sh(path, "git", "rev-parse", "HEAD")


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


class VerifyFallbackTests(unittest.TestCase):
    """D18 verify-green fallback: no STATUS line, commits ahead + verify → DONE."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["x"] = {
            "path": self.tmp, "repo": "x/y",
            "verify": "python3 -m unittest discover -s tests",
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
        saved = {"ref": "mahler/snapshot/5-run7", "sha": "abc123", "head_sha": "abc123" * 6,
                 "ahead": saved_ahead, "stat": None} if saved_ahead > 0 else None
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

    def real_snapshot(self):
        """Point the project at a real repository. -> a snapshot of its commit"""
        repo = os.path.join(self.tmp, "repo")
        head = init_repo(repo)
        self.cfg["projects"]["x"].update(path=repo, worktree_root=self.tmp)
        return {"ref": "mahler/5-x", "sha": head[:9], "head_sha": head, "ahead": 1, "stat": None}

    def test_slow_verify_returns_before_pass_budget(self):
        self._write_log_no_status()
        self.cfg["projects"]["x"].update(verify="sleep 30", verify_timeout=30)
        saved = self.real_snapshot()
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=saved), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "commits_ahead", return_value=1):
            completed = []
            def action():
                finalize.finalize(self.ctx, self.run)
                completed.append(True)
            scheduler.run_pass(self.ctx, "watchdog", action, budget=5, reap=False)
            try:
                self.assertEqual(completed, [True])
                self.assertEqual(self.led.item("x", 5)["state"], "working")
                self.assertIsNotNone(self.led.get_kv(f"fallback_verify:{self.run_id}"))
            finally:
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

    def test_structured_interrupted_verification_preserves_attempts_and_cap(self):
        for kind in ("claude", "agent-sdk"):
            for case in ("background", "killed-result", "killed-process", "hung"):
                with self.subTest(kind=kind, case=case):
                    self.led.set_kv("verify-wait-count:x#5", None)
                    self.led.upsert_item("x", 5, state="working", attempts=0)
                    self.cfg["platforms"]["agy-claude"]["kind"] = kind
                    self.cfg["projects"]["x"]["verify"] = ""
                    self.run["stop_reason"] = "hung" if case == "hung" else None
                    command = ("python3 -m unittest discover -s tests" if case == "background"
                               else "sleep 240 && cat /tmp/tasks/abc.output")
                    use = {"type": "tool_use", "id": "a", "name": "Bash",
                           "input": {"command": command, "run_in_background": case == "background"}}
                    result = {"type": "tool_result", "tool_use_id": "a",
                              "is_error": True, "content": "Exit code 137"}
                    if kind == "claude":
                        records = [{"type": "assistant", "message": {"content": [use]}}]
                        if case == "killed-result":
                            records.append({"type": "user", "message": {"content": [result]}})
                    else:
                        records = [{"type": "AssistantMessage", "content": [
                            {k: v for k, v in use.items() if k != "type"}]}]
                        if case == "killed-result":
                            records.append({"type": "UserMessage", "content": [
                                {k: v for k, v in result.items() if k != "type"}]})
                    with open(self.log, "w") as fh:
                        fh.write("\n".join(map(json.dumps, records)))
                    with open(self.run["status_path"], "w") as fh:
                        fh.write("137" if case == "killed-process" else "1")
                    self.finalize(commits=0, saved_ahead=2)
                    item = self.led.item("x", 5)
                    self.assertEqual((item["state"], item["attempts"]), ("waiting", 0))
                    self.assertIn("verification interrupted without STATUS", self.last_event())
                    self._next_run()
                    self.finalize(commits=0, saved_ahead=2)
                    self.assertEqual(self.led.item("x", 5)["attempts"], 1)

    def test_structured_wait_allows_fallback_on_inherited_work(self):
        for kind in ("claude", "agent-sdk"):
            with self.subTest(kind=kind):
                self.cfg["platforms"]["agy-claude"]["kind"] = kind
                block = {"type": "tool_use", "id": "a", "name": "Bash",
                         "input": {"command": "sleep 240"}}
                event = ({"type": "assistant", "message": {"content": [block]}} if kind == "claude"
                         else {"type": "AssistantMessage", "content": [
                             {k: v for k, v in block.items() if k != "type"}]})
                with open(self.log, "w") as fh:
                    fh.write(json.dumps(event))
                with open(self.run["status_path"], "w") as fh:
                    fh.write("137")
                self.led.set_kv(f"launch_head:{self.run_id}", "aaa")
                with mock.patch.object(runner, "head_sha", return_value="aaa"), \
                        mock.patch.object(runner, "worktree_dirty", return_value=False):
                    self.finalize(commits=3)
                self.assertEqual(self.led.item("x", 5)["state"], "verifying")
                self._next_run()

    def test_hung_unrelated_tool_still_costs_attempt(self):
        self.cfg["platforms"]["agy-claude"]["kind"] = "claude"
        self.cfg["projects"]["x"]["verify"] = ""
        self.run["stop_reason"] = "hung"
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "a", "name": "Bash",
                 "input": {"command": "cat src/main.py"}}]}}))
        self.finalize(commits=3)
        self.assertEqual(self.led.item("x", 5)["attempts"], 1)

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
                self.led.set_kv("verify-wait-count:x#5", None)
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
                self.led.set_kv("verify-wait-count:x#5", None)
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

    def _verify_wait_ending(self):
        """One build run that ends mid-verification (no STATUS) with saved work."""
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"event": "result", "result": {
                "status": "SUCCESS", "response": "Running the full `unittest` suite; "
                                                 "waiting for completion."}}) + "\n")
        with open(self.run["status_path"], "w") as fh:
            fh.write("1")
        self.cfg["projects"]["x"]["verify"] = ""
        self.finalize(commits=0, saved_ahead=2)

    def _next_run(self):
        """Wake the item (waits.clear drops wait:x#5) and start another run.

        claim() bumps the item epoch, so sync the run's epoch to match —
        the same way tick.py does after launch (tick.py:1196). Otherwise
        _fenced_out treats the new run as stale and skips the dispatch.
        """
        self.led.set_kv("wait:x#5", None)
        self.led.upsert_item("x", 5, state="working")
        self.run_id = self.led.create_run(project="x", number=5, role="build",
                                          platform="agy-claude", epoch=1, status="running")
        self.led.claim("x", 5, f"run:{self.run_id}", "auto",
                       self.cfg["defaults"]["auto_lease_minutes"],
                       platform="agy-claude", run_id=self.run_id)
        lease = self.led.lease("x", 5)
        self.led.update_run(self.run_id, epoch=lease["epoch"])
        self.run = dict(self.run, id=self.run_id, epoch=lease["epoch"])

    def test_second_consecutive_verify_wait_counts_attempt(self):
        """mahler#1976: verify-wait twice in a row on one item -> no third identical retry."""
        self.led.upsert_item("x", 5, state="working", attempts=0)
        self._verify_wait_ending()
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"]), ("waiting", 0))
        self.assertEqual(self.led.get_kv("verify-wait-count:x#5"), "1")
        self._next_run()
        self._verify_wait_ending()
        item = self.led.item("x", 5)
        self.assertNotEqual(item["state"], "waiting")
        self.assertEqual(item["attempts"], 1)
        self.assertIsNone(self.led.get_kv("verify-wait-count:x#5"))

    def test_done_clears_verify_wait_count(self):
        self.led.set_kv("verify-wait-count:x#5", "1")
        self._write_log_no_status()
        self.finalize(commits=3, verify_ok=True)
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        self.assertIsNone(self.led.get_kv("verify-wait-count:x#5"))

    def test_normal_retry_clears_verify_wait_count(self):
        self.led.set_kv("verify-wait-count:x#5", "1")
        self._write_log_no_status()
        self.finalize(commits=0, verify_ok=True, saved_ahead=0)
        self.assertIsNone(self.led.get_kv("verify-wait-count:x#5"))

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
        # These tests count subprocesses; the worktree here is a bare directory, not a repo.
        self.enterContext(mock.patch.object(runner, "no_work_base", return_value="base"))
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
                mock.patch.object(runner, "reap_run_worktree"), \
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
                mock.patch.object(runner, "reap_run_worktree"), \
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


class SavedCommitVerifyTests(unittest.TestCase):
    """The commit that ships is the commit that was verified (mahler#2362).

    Real repository, snapshot, checkout and verifier process; only GitHub is fake.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.enterContext(mock.patch.object(config, "RUNS_DIR", os.path.join(self.tmp, "runs")))
        self.remote = os.path.join(self.tmp, "remote.git")
        self.repo = os.path.join(self.tmp, "repo")
        sh(self.tmp, "git", "init", "-q", "--bare", "-b", "main", self.remote)
        init_repo(self.repo)
        self.write(self.repo, "state.txt", "base\n")
        self.write(self.repo, ".gitignore", "local.txt\n")
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", "files")
        sh(self.repo, "git", "remote", "add", "origin", self.remote)
        sh(self.repo, "git", "push", "-q", "-u", "origin", "main")

        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.project = self.cfg["projects"]["x"] = {
            "path": self.repo, "repo": "x/y", "verify_timeout": 30,
            "worktree_root": os.path.join(self.tmp, "worktrees")}
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.led.upsert_item("x", 5, state="working", priority=2, sorted_at=iso(NOW))
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh = FakeGH()
        self.enterContext(mock.patch.object(self.ctx, "gh", return_value=self.gh))
        self.enterContext(mock.patch.object(self.ctx, "ping"))

        self.run_id = self.led.create_run(project="x", number=5, role="build",
                                          platform="agy-claude", epoch=1, status="running")
        self.led.claim("x", 5, f"run:{self.run_id}", "auto", 10,
                       platform="agy-claude", run_id=self.run_id)
        self.run_dir = os.path.join(config.RUNS_DIR, str(self.run_id))
        os.makedirs(self.run_dir)
        self.wt = os.path.join(self.tmp, "worktrees", "x", f"5-run{self.run_id}")
        sh(self.repo, "git", "worktree", "add", "-q", "-b", "mahler/5-x", self.wt, "main")
        # What the agent left: an uncommitted edit that only the snapshot saves.
        self.write(self.wt, "state.txt", "broken\n")
        log = os.path.join(self.run_dir, "agent.log")
        self.write(self.run_dir, "agent.log", json.dumps(
            {"event": "result", "result": {"status": "SUCCESS", "response": "Finished."}}))
        self.led.update_run(self.run_id, pid=99999999, worktree=self.wt, branch="mahler/5-x",
                            log_path=log, status_path=os.path.join(self.run_dir, "exit"))
        self.checkout = runner.verify_checkout_path(self.wt)
        self.key = f"fallback_verify:{self.run_id}"
        self.addCleanup(lambda: finalize.cancel_fallback_verify(self.ctx, self.row()))

    @staticmethod
    def write(root, name, text):
        with open(os.path.join(root, name), "w") as fh:
            fh.write(text)

    def row(self):
        return self.led.run(self.run_id)

    def record(self):
        return json.loads(self.led.get_kv(self.key) or "null")

    def finalize(self):
        finalize.finalize(self.ctx, self.row())

    def wait_for_verifier(self):
        path = self.record()["status_path"]
        deadline = time.monotonic() + 30
        while not os.path.exists(path) and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(os.path.exists(path), "the verifier never finished")

    def verify(self, command, **policy):
        """Finalize the run with `command` as the project's verify command."""
        self.project.update(verify=command, **policy)
        self.finalize()
        self.assertEqual(self.led.item("x", 5)["state"], "working")
        self.assertTrue(os.path.isdir(self.checkout))
        self.wait_for_verifier()
        self.finalize()

    def output(self):
        with open(os.path.join(self.run_dir, "verify.log")) as fh:
            return fh.read()

    def assert_cleaned_up(self):
        self.assertEqual(self.row()["status"], "ended")
        self.assertIsNone(self.led.get_kv(self.key))
        self.assertFalse(runner._verify_children)
        self.assertFalse(os.path.exists(self.checkout))
        self.assertNotIn("-verify", sh(self.repo, "git", "worktree", "list", "--porcelain"))

    def assert_not_promoted(self):
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"]), ("ready", 1))
        self.assertIsNone(self.led.get_kv("unconfirmed:x#5"))
        self.assertEqual(self.led.get_kv(f"verify_failed:{self.run_id}"), "1")
        self.assert_cleaned_up()

    def assert_promoted(self):
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"]), ("verifying", 0))
        self.assertEqual(item["branch"], f"mahler/snapshot/5-run{self.run_id}")
        self.assertEqual(self.led.get_kv("unconfirmed:x#5"), "1")
        self.assert_cleaned_up()

    def shipped(self, *args):
        return sh(self.remote, "git", f"--git-dir={self.remote}", *args[:-1],
                  f"refs/heads/mahler/snapshot/5-run{self.run_id}{args[-1]}")

    def test_green_verifier_promotes_the_exact_saved_commit(self):
        seen = os.path.join(self.tmp, "seen")
        self.verify(f"git rev-parse HEAD > {shlex.quote(seen)}; pwd >> {shlex.quote(seen)}; "
                    "echo output > untracked.txt; grep -qx broken state.txt")
        self.assert_promoted()
        with open(seen) as fh:
            head, where = fh.read().split()
        self.assertEqual(head, self.shipped("rev-parse", ""))
        self.assertEqual(where, self.checkout)
        self.assertEqual(self.shipped("show", ":state.txt"), "broken")

    def test_verifier_that_edits_a_tracked_file_does_not_promote(self):
        self.verify("echo fixed > state.txt; grep -qx fixed state.txt")
        self.assert_not_promoted()
        self.assertEqual(self.shipped("show", ":state.txt"), "broken")
        self.assertIn("state.txt", self.output())       # the failure names what changed

    def test_verifier_that_deletes_a_tracked_file_does_not_promote(self):
        self.verify("rm state.txt")
        self.assert_not_promoted()

    def test_verifier_that_stages_its_edit_does_not_promote(self):
        self.verify("echo fixed > state.txt; git add state.txt")
        self.assert_not_promoted()

    def test_verifier_that_commits_its_edit_does_not_promote(self):
        self.verify("echo fixed > state.txt; "
                    "git -c core.hooksPath=/dev/null commit -qam fixed; git diff --quiet HEAD")
        self.assert_not_promoted()

    def test_verifier_that_moves_head_does_not_promote(self):
        self.verify("git -c core.hooksPath=/dev/null commit -q --allow-empty -m moved")
        self.assert_not_promoted()

    def test_edit_hidden_from_git_status_does_not_promote(self):
        for flag in ("--assume-unchanged", "--skip-worktree"):
            with self.subTest(flag=flag):
                self.doCleanups()
                self.setUp()
                self.verify(f"git update-index {flag} state.txt; echo fixed > state.txt; "
                            "test -z \"$(git status --porcelain -uno)\"")
                self.assert_not_promoted()

    def test_verifier_that_destroys_its_checkout_does_not_promote(self):
        self.verify('rm -rf .git; true')
        self.assert_not_promoted()

    def test_only_what_was_saved_counts(self):
        """An ignored file the agent relied on isn't in the commit, so it can't
        make the commit pass."""
        self.write(self.wt, "local.txt", "only here\n")
        self.verify("test -e local.txt")
        self.assert_not_promoted()

    def test_failed_verifier_promotes_nothing(self):
        self.verify("echo assertion failed; exit 3")
        self.assert_not_promoted()
        self.assertIn("assertion failed", self.output())

    def test_timed_out_verifier_promotes_nothing(self):
        self.verify("sleep 60", verify_timeout=.2)
        self.assert_not_promoted()

    def test_epoch_lost_while_verifying_promotes_nothing(self):
        self.project["verify"] = "sleep 60"
        self.finalize()
        pid = self.record()["pid"]
        self.supersede()
        self.finalize()
        self.assert_left_to_the_new_owner()
        self.assertFalse(runner.alive(pid))

    def test_epoch_lost_after_a_green_verifier_promotes_nothing(self):
        self.project["verify"] = "true"
        self.finalize()
        self.wait_for_verifier()
        self.supersede()
        self.finalize()
        self.assert_left_to_the_new_owner()

    def test_lost_lease_promotes_nothing_from_the_watchdog(self):
        self.project["verify"] = "sleep 60"
        watchdog.watchdog(self.ctx)
        pid = self.record()["pid"]
        self.supersede()
        watchdog.watchdog(self.ctx)
        self.assert_left_to_the_new_owner()
        self.assertFalse(runner.alive(pid))

    def supersede(self):
        lease, _ = self.led.claim("x", 5, "session:new", "interactive", 30)
        self.assertIsNotNone(lease)
        self.led.set_state("x", 5, "working", "taken over", branch="mahler/5-new")

    def assert_left_to_the_new_owner(self):
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["branch"], item["attempts"]),
                         ("working", "mahler/5-new", 0))
        self.assertIsNone(self.led.get_kv("unconfirmed:x#5"))
        self.assertEqual(self.led.lease("x", 5)["holder"], "session:new")
        self.assert_cleaned_up()

    def test_green_verifier_promotes_through_the_watchdog(self):
        """The watchdog polls, then finalize polls again: both must see green."""
        self.project["verify"] = "grep -qx broken state.txt"
        watchdog.watchdog(self.ctx)
        self.wait_for_verifier()
        watchdog.watchdog(self.ctx)
        self.assert_promoted()

    def test_interrupted_comparison_is_repeated_on_the_next_tick(self):
        """git killed while writing an index leaves its lock file behind; that
        must not turn the next comparison of a green result into a failure."""
        self.project["verify"] = "true"
        self.finalize()
        self.wait_for_verifier()
        real = runner.git

        def killed_midway(repo, *args, env=None, **kw):
            if args[0] == "read-tree":
                self.write("/", env["GIT_INDEX_FILE"] + ".lock", "")
                raise scheduler.PassBudgetExceeded
            return real(repo, *args, env=env, **kw)
        with mock.patch.object(runner, "git", side_effect=killed_midway), \
                self.assertRaises(scheduler.PassBudgetExceeded):
            self.finalize()
        self.assertEqual(self.led.item("x", 5)["state"], "working")
        self.finalize()
        self.assert_promoted()

    def test_checkout_is_prepared_like_a_new_worktree(self):
        self.write(self.repo, "local.txt", "from the primary checkout\n")
        self.verify("test -L local.txt && grep -qx installed deps.txt",
                    link=["local.txt"], setup="echo installed > deps.txt")
        self.assert_promoted()

    def test_setup_failure_is_not_green(self):
        self.verify("true", setup="echo no network; exit 9")
        self.assert_not_promoted()
        self.assertIn("no network", self.output())

    def test_setup_does_not_use_up_the_verify_timeout(self):
        self.project.update(verify="true", setup="true", verify_timeout=40)
        self.finalize()
        self.assertEqual(self.record()["deadline"], NOW.timestamp() + 80)

    def test_checkout_that_cannot_be_made_is_not_green(self):
        self.project["verify"] = "true"
        real = runner.snapshot

        def unknown_commit(*args, **kw):
            return dict(real(*args, **kw), head_sha="0" * 40)
        with mock.patch.object(runner, "snapshot", side_effect=unknown_commit):
            self.finalize()
        self.assert_not_promoted()

    def test_interrupted_start_is_failed_and_cleaned_up_on_the_next_tick(self):
        self.project["verify"] = "true"
        with mock.patch.object(runner.subprocess, "Popen", wraps=subprocess.Popen) as popen:
            def interrupt(argv, *args, **kw):
                if "-c" in argv and "killpg" in str(argv):
                    raise scheduler.PassBudgetExceeded
                return mock.DEFAULT
            popen.side_effect = interrupt
            with self.assertRaises(scheduler.PassBudgetExceeded):
                self.finalize()
        self.assertTrue(os.path.isdir(self.checkout))
        self.finalize()
        self.assert_not_promoted()

    def test_half_made_checkout_is_removed(self):
        """git keeps a checkout locked until it is complete, so one killed part
        way through is still locked."""
        sh(self.repo, "git", "worktree", "add", "-q", "--detach", "--lock", self.checkout, "main")
        runner.remove_verify_checkout(self.repo, self.wt, self.project["worktree_root"])
        self.assertFalse(os.path.exists(self.checkout))
        self.assertNotIn("-verify", sh(self.repo, "git", "worktree", "list", "--porcelain"))
        self.assertTrue(os.path.isdir(self.wt))

    def test_work_without_a_saved_commit_is_never_verified(self):
        self.project["verify"] = "true"
        for saved in (None, {"ref": "mahler/snapshot/5-run1", "ahead": 1},
                      {"head_sha": "a" * 40, "ahead": 1}):
            with self.subTest(saved=saved), \
                    mock.patch.object(runner, "commits_ahead", return_value=1), \
                    mock.patch.object(runner, "start_verify_in_worktree") as start:
                self.assertIs(finalize._try_verify_fallback(
                    self.ctx, self.row(), self.ctx.policy("x"), saved, self.led.item("x", 5)), False)
                start.assert_not_called()

    def test_green_result_never_promotes_a_different_commit(self):
        self.project["verify"] = "true"
        self.finalize()
        self.wait_for_verifier()
        other = dict(self.record()["saved"], head_sha="b" * 40)
        self.assertIs(finalize._try_verify_fallback(
            self.ctx, self.row(), self.ctx.policy("x"), other, self.led.item("x", 5)), False)
        self.assertEqual(self.led.get_kv(f"verify_failed:{self.run_id}"), "1")

    def test_verifier_started_before_the_upgrade_is_not_green(self):
        """An older daemon's record names no checkout: it tested the worktree."""
        self.write(self.run_dir, "verify.log.exit", "0")
        self.assertIs(runner.poll_verify_in_worktree(
            {"pid": None, "status_path": os.path.join(self.run_dir, "verify.log.exit")}), False)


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


if __name__ == "__main__":
    unittest.main()
