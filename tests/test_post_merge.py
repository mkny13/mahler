"""Exact identity, restart and per-tick execution against private temporary state."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import tests
from mahler import config, launch_health, post_merge, scheduler
from mahler.gh import GHError, completion_evidence
from mahler.ledger import Ledger, iso

SHA = "a" * 40
NOW = datetime(2026, 10, 8, tzinfo=timezone.utc)


class WorkflowWatchBatchTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.gh = mock.Mock()
        self.gh.default_branch_settings.return_value = {"default_branch": "main"}
        self.gh.workflow_runs_for_branch.return_value = []
        self.gh.workflow_runs_for_commit.return_value = []
        self.gh.actions_run_jobs.return_value = []
        self.ctx = mock.Mock(led=self.led)
        self.ctx.gh.return_value = self.gh

    def watch(self, number):
        sha = f"{number:040x}"
        post_merge._register_workflows(self.ctx, "p", number, {
            "mergeCommit": {"oid": sha}, "mergedAt": iso(NOW)})
        return sha

    def run_for(self, sha, number, **changes):
        return dict({"id": number, "workflow_id": number, "name": f"CI {number}",
                     "head_sha": sha, "head_branch": "main", "event": "push",
                     "status": "completed", "conclusion": "success"}, **changes)

    def tick(self):
        post_merge._watch_workflows(self.ctx, "p", {})

    def test_many_completed_watches_retire_without_commit_lookups(self):
        runs = [self.run_for(self.watch(i), i) for i in range(1, 401)]
        self.gh.workflow_runs_for_branch.return_value = runs
        self.led.add_uat("p", 1, 4, runs[0]["head_sha"], "shipped", "verify",
                         shipped_at=iso(NOW))
        self.tick()
        self.gh.workflow_runs_for_branch.assert_called_once_with("main")
        self.gh.workflow_runs_for_commit.assert_not_called()
        for i, run in enumerate(runs, 1):
            self.assertTrue(json.loads(self.led.get_kv(
                f"workflow-watch:p:{i}:{run['head_sha']}"))["done"])
        self.tick()
        self.assertEqual(self.gh.workflow_runs_for_branch.call_count, 1)
        self.gh.workflow_runs_for_commit.assert_not_called()

    def test_no_live_watches_skip_all_workflow_reads(self):
        self.tick()
        self.ctx.gh.assert_not_called()
        self.gh.default_branch_settings.assert_not_called()
        self.gh.workflow_runs_for_branch.assert_not_called()
        self.gh.workflow_runs_for_commit.assert_not_called()

    def test_done_and_expired_watches_skip_all_workflow_reads(self):
        done_sha = self.watch(1)
        old_sha = self.watch(2)
        self.led.set_kv(f"workflow-watch:p:1:{done_sha}", json.dumps({
            "number": 1, "sha": done_sha, "since": iso(NOW), "done": True}))
        self.led.set_kv(f"workflow-watch:p:2:{old_sha}", json.dumps({
            "number": 2, "sha": old_sha,
            "since": iso(NOW - timedelta(days=15))}))

        self.tick()

        self.ctx.gh.assert_not_called()
        self.gh.default_branch_settings.assert_not_called()
        self.gh.workflow_runs_for_branch.assert_not_called()
        self.gh.workflow_runs_for_commit.assert_not_called()

    def test_recently_checked_live_watch_still_reads_branch_runs(self):
        sha = self.watch(1)
        self.led.set_kv(f"workflow-watch:p:1:{sha}", json.dumps({
            "number": 1, "sha": sha, "since": iso(NOW), "checked": iso(NOW)}))

        self.tick()

        self.gh.default_branch_settings.assert_called_once_with()
        self.gh.workflow_runs_for_branch.assert_called_once_with("main")
        self.gh.workflow_runs_for_commit.assert_not_called()

    def test_uat_without_watch_is_registered_and_read_same_tick(self):
        sha = "b" * 40
        self.led.add_uat("p", 1, 4, sha, "shipped", "verify", shipped_at=iso(NOW))
        self.gh.workflow_runs_for_branch.return_value = [self.run_for(sha, 1)]

        self.tick()

        self.assertIsNotNone(self.led.get_kv(f"workflow-watch:p:1:{sha}"))
        self.gh.default_branch_settings.assert_called_once_with()
        self.gh.workflow_runs_for_branch.assert_called_once_with("main")
        self.gh.workflow_runs_for_commit.assert_not_called()

    @mock.patch("mahler.failures.report_post_merge")
    def test_failure_is_reported_and_watch_remains_live(self, report):
        sha = self.watch(1)
        run = self.run_for(sha, 1, conclusion="failure")
        self.gh.workflow_runs_for_branch.return_value = [run]
        self.tick()
        report.assert_called_once()
        self.assertEqual(report.call_args.args[1:6], ("p", 1, sha, "workflow", "actions_failed"))
        self.assertFalse(json.loads(self.led.get_kv(f"workflow-watch:p:1:{sha}")).get("done"))
        self.gh.workflow_runs_for_commit.assert_not_called()

    def test_pending_watch_is_polled_again(self):
        sha = self.watch(1)
        self.gh.workflow_runs_for_branch.return_value = [
            self.run_for(sha, 1, status="in_progress", conclusion=None)]
        self.tick()
        self.tick()
        self.assertEqual(self.gh.workflow_runs_for_branch.call_count, 2)
        self.gh.workflow_runs_for_commit.assert_not_called()
        self.assertFalse(json.loads(self.led.get_kv(f"workflow-watch:p:1:{sha}")).get("done"))

    def test_missing_shas_use_bounded_fallback(self):
        shas = [self.watch(i) for i in range(1, 31)]
        self.tick()
        self.assertEqual(self.gh.workflow_runs_for_commit.call_count, 20)
        self.assertTrue(set(call.args[0] for call in self.gh.workflow_runs_for_commit.call_args_list)
                        .issubset(set(shas)))
        self.assertFalse(json.loads(self.led.get_kv(f"workflow-watch:p:1:{shas[0]}")).get("done"))

    def test_missing_sha_fallback_can_retire_after_success(self):
        sha = self.watch(1)
        self.gh.workflow_runs_for_commit.return_value = [self.run_for(sha, 1)]
        self.tick()
        self.gh.workflow_runs_for_commit.assert_called_once_with(sha)
        self.assertTrue(json.loads(self.led.get_kv(f"workflow-watch:p:1:{sha}"))["done"])

    @mock.patch("mahler.post_merge._recover_workflow")
    def test_fallback_cap_does_not_block_observed_success(self, recover):
        for number in range(1, 22):
            self.watch(number)
        sha = self.watch(22)
        run = self.run_for(sha, 22)
        self.gh.workflow_runs_for_branch.return_value = [run]

        self.tick()

        recover.assert_called_once_with(self.ctx, "p", "main", run)
        self.assertTrue(json.loads(self.led.get_kv(f"workflow-watch:p:22:{sha}"))["done"])
        self.assertEqual(self.gh.workflow_runs_for_commit.call_count, 20)
        self.tick()
        recover.assert_called_once()
        self.assertEqual(self.gh.workflow_runs_for_branch.call_count, 2)
        self.assertEqual(self.gh.workflow_runs_for_commit.call_count, 40)

    @mock.patch("mahler.post_merge._recover_workflow", side_effect=RuntimeError("offline"))
    def test_recovery_failure_keeps_watch_for_retry(self, recover):
        sha = self.watch(1)
        self.gh.workflow_runs_for_branch.return_value = [self.run_for(sha, 1)]
        self.tick()
        self.assertFalse(json.loads(self.led.get_kv(f"workflow-watch:p:1:{sha}")).get("done"))
        self.tick()
        self.assertEqual(recover.call_count, 2)


class PostMergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.patch = mock.patch.object(config, "STATE", str(self.root / "state"))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.now = NOW
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"] = {"p": {"enabled": True, "repo": "x/y", "path": str(self.root),
            "smoke": "printf 'Tag: %s\\nSmoke: PASS\\n' \"$MAHLER_TAG\"",
            "post_merge": {"enabled": True, "deploy_strategy": "command", "deploy_command": "true",
                "live_command": "printf '{\"sha\":\"%s\",\"tag\":\"%s\"}' \"$MAHLER_MERGE_SHA\" \"$MAHLER_TAG\""}}}
        self.led = Ledger(str(self.root / "ledger.db"), clock=lambda: self.now)
        self.addCleanup(lambda: self.led.close())
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.gh = mock.Mock()
        self.gh.workflow_runs_for_branch.return_value = []
        self.gh.actions_run_jobs.return_value = []
        self.gh.issue_comments.return_value = []
        self.gh.authenticated_login.return_value = "conductor"
        self.gh.app_login.return_value = None
        self.gh.create_issue.return_value = "https://github.com/x/y/issues/99"
        self.gh.issue_by_marker.return_value = None
        self.gh.base_checks.return_value = [
            {"name": "t", "status": "COMPLETED", "conclusion": "SUCCESS"}]
        self.ctx.gh = mock.Mock(return_value=self.gh)
        self.projects = [{"name": "p"}]
        self.register()

    def test_an_agent_step_follow_up_merge_is_still_checked(self):
        self.led.con.execute("DELETE FROM post_merge_checks")
        self.led.upsert_item("p", 1, title="Post-merge steps from #9: Reload the job")
        self.register("b" * 40)
        self.assertIsNotNone(self.led.post_merge_check("p", 1, "b" * 40))

    def register(self, sha=SHA):
        post_merge.register(self.ctx, "p", 1, {"state": "MERGED", "mergeCommit": {"oid": sha}})

    def workflow_setup(self):
        self.cfg["projects"]["p"].pop("post_merge", None)
        self.led.con.execute("DELETE FROM post_merge_checks")
        self.gh.default_branch_settings.return_value = {"default_branch": "main"}
        self.gh.pr_for_commit.return_value = None
        self.gh.workflow_runs_for_commit.return_value = []
        self.register()

    def workflow(self, **changes):
        return dict({"id": 10, "workflow_id": 7, "name": "Deploy sync backend",
                     "head_sha": SHA, "head_branch": "main", "event": "push",
                     "status": "completed", "conclusion": "failure", "run_attempt": 1,
                     "html_url": "https://github.com/x/y/actions/runs/10"}, **changes)

    @mock.patch("mahler.notify.send", return_value=True)
    def test_default_branch_workflow_failure_noticed_without_post_merge_config(self, ping):
        self.workflow_setup()
        self.gh.workflow_runs_for_commit.return_value = [self.workflow()]
        self.tick()
        self.tick()
        self.assertIsNone(self.row())
        self.gh.create_issue.assert_called_once()
        title, body, labels = self.gh.create_issue.call_args.args
        self.assertIn("<!-- mahler:post-merge-failure", body)
        self.assertIn("Deploy sync backend", body)
        self.assertIn("https://github.com/x/y/actions/runs/10", body)
        self.assertIn("type:bug", labels)
        self.assertIn("p1", labels)
        ping.assert_called_once()
        self.assertEqual(ping.call_args.kwargs.get("priority", "default"), "default")

    def refused_jobs(self):
        """A run whose first job billing refused: the rest was cancelled or skipped."""
        jobs = [{"id": 70, "name": "verify (1)", "conclusion": "failure",
                 "runner_id": 0, "steps": []},
                {"id": 71, "name": "verify (2)", "conclusion": "cancelled",
                 "runner_id": 0, "steps": []},
                {"id": 72, "name": "deploy", "conclusion": "skipped",
                 "runner_id": 0, "steps": []}]
        self.gh.actions_job.side_effect = lambda job_id: next(
            job for job in jobs if job["id"] == int(job_id))
        self.gh.check_run_annotations.return_value = [{"message": (
            "The job was not started because recent account payments have failed or your "
            "spending limit needs to be increased.")}]
        return jobs

    @mock.patch("mahler.notify.send", return_value=True)
    def test_workflow_refused_for_billing_is_not_reported(self, ping):
        self.workflow_setup()
        self.gh.workflow_runs_for_branch.return_value = [self.workflow()]
        self.gh.actions_run_jobs.return_value = self.refused_jobs()
        self.tick()
        self.tick()
        self.gh.create_issue.assert_not_called()
        ping.assert_not_called()
        self.gh.actions_run_jobs.assert_called_once_with(10, 1)    # one lookup per attempt

        # The rerun starts and really fails: reported as before.
        self.gh.workflow_runs_for_branch.return_value = [self.workflow(run_attempt=2)]
        self.gh.actions_run_jobs.return_value = [
            {"id": 80, "name": "verify (1)", "conclusion": "failure"}]
        self.gh.actions_job.side_effect = lambda job_id: {
            "conclusion": "failure", "runner_id": 3, "steps": [{"name": "Run tests"}]}
        self.tick()
        self.tick()
        self.gh.actions_run_jobs.assert_called_with(10, 2)
        self.assertEqual(self.gh.actions_run_jobs.call_count, 2)
        self.gh.create_issue.assert_called_once()
        ping.assert_called_once()

    @mock.patch("mahler.notify.send", return_value=True)
    def test_workflow_failure_waits_out_a_job_lookup_outage_but_not_a_refusal(self, ping):
        self.workflow_setup()
        self.gh.workflow_runs_for_branch.return_value = [self.workflow()]
        for outage in ("HTTP 502", "API rate limit exceeded (HTTP 403)"):
            self.gh.actions_run_jobs.side_effect = GHError(outage)
            self.tick()
            self.gh.create_issue.assert_not_called()
        self.gh.actions_run_jobs.side_effect = GHError("HTTP 403: not accessible")
        self.tick()
        self.gh.create_issue.assert_called_once()

    @mock.patch("mahler.notify.send", return_value=True)
    def test_workflow_green_rerun_or_active_attempt_suppresses_failure(self, ping):
        self.workflow_setup()
        for newer in (self.workflow(run_attempt=2, conclusion="success"),
                      self.workflow(id=11, conclusion="success"),
                      self.workflow(run_attempt=2, status="in_progress", conclusion=None)):
            self.gh.workflow_runs_for_commit.return_value = [newer, self.workflow()]
            self.tick()
        self.gh.create_issue.assert_not_called()
        ping.assert_not_called()

    @mock.patch("mahler.notify.send", return_value=True)
    def test_workflow_scope_and_observation_window(self, ping):
        self.workflow_setup()
        self.gh.workflow_runs_for_commit.return_value = [
            self.workflow(head_branch="feature"), self.workflow(head_sha="b" * 40),
            self.workflow(event="pull_request"), self.workflow(event="workflow_dispatch")]
        self.tick()
        self.gh.create_issue.assert_not_called()
        self.now += timedelta(days=15)
        self.gh.workflow_runs_for_commit.reset_mock()
        self.tick()
        self.gh.workflow_runs_for_commit.assert_not_called()

    @mock.patch("mahler.notify.send", return_value=True)
    def test_workflow_recovery_reuse_and_restart(self, ping):
        self.workflow_setup()
        self.led.con.execute("DELETE FROM kv WHERE key LIKE 'workflow-watch:%'")
        self.led.add_uat("p", 1, 4, SHA, "shipped", "verify", shipped_at=iso(NOW))
        self.gh.issue_by_marker.return_value = "https://github.com/x/y/issues/99"
        self.gh.workflow_runs_for_commit.return_value = [self.workflow(conclusion="timed_out")]
        self.tick()
        self.led.close()
        self.led = Ledger(str(self.root / "ledger.db"), clock=lambda: self.now)
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.ctx.gh = mock.Mock(return_value=self.gh)
        self.tick()
        self.gh.create_issue.assert_not_called()
        ping.assert_called_once()
        events = self.led.q("SELECT * FROM events WHERE kind='post_merge_failed'")
        self.assertEqual(len(events), 1)
        self.assertIn("Deploy sync backend", events[0]["detail"])

    @mock.patch("mahler.notify.send", return_value=True)
    def test_workflow_watch_survives_phased_check_pause(self, ping):
        self.gh.default_branch_settings.return_value = {"default_branch": "main"}
        self.gh.pr_for_commit.return_value = None
        self.gh.workflow_runs_for_commit.return_value = [self.workflow(conclusion="startup_failure")]
        self.led.set_kv("post_merge_paused:p", "1")
        self.tick()
        self.gh.create_issue.assert_called_once()
        ping.assert_called_once()

    @mock.patch("mahler.notify.send", return_value=True)
    def test_workflow_provider_failure_retries_and_disabled_project_is_quiet(self, ping):
        self.workflow_setup()
        self.gh.workflow_runs_for_commit.side_effect = RuntimeError("offline")
        self.tick()
        self.gh.create_issue.assert_not_called()
        self.gh.workflow_runs_for_commit.side_effect = None
        self.gh.workflow_runs_for_commit.return_value = [self.workflow()]
        self.cfg["projects"]["p"]["enabled"] = False
        self.tick()
        self.gh.create_issue.assert_not_called()
        self.cfg["projects"]["p"]["enabled"] = True
        self.tick()
        ping.assert_called_once()

    @mock.patch("mahler.notify.send", return_value=True)
    def test_workflow_failure_dedupes_against_existing_open_issue(self, ping):
        self.workflow_setup()
        self.led.upsert_item(
            "p", 83,
            title="Deploy sync backend on main fails npm audit",
            issue_body="Tracked run: https://github.com/x/y/actions/runs/10",
        )
        self.gh.issue_state.return_value = "OPEN"
        self.gh.workflow_runs_for_commit.return_value = [self.workflow()]
        self.tick()
        self.tick()
        self.gh.create_issue.assert_not_called()
        self.gh.comment_create.assert_called_once()
        number, body = self.gh.comment_create.call_args.args
        self.assertEqual(number, 83)
        self.assertIn("<!-- mahler:post-merge-failure", body)
        self.assertIn("/actions/runs/10", body)
        self.assertEqual(self.led.get_kv("open-post-merge-bug:p:workflow:7:actions_failed"), "83")

    @mock.patch("mahler.notify.send", return_value=True)
    def test_workflow_failure_migrates_legacy_open_bug_key(self, ping):
        self.workflow_setup()
        old_body = (
            f"<!-- mahler:post-merge-failure project=p number=1 sha={SHA} -->\n"
            "**Post-merge workflow check failed** for #1 (p#1).\n\n"
            "- **Failed phase:** `workflow`\n"
            "- **Failure code:** `actions_failed`\n"
            "- **Diagnostic:** Deploy sync backend: failure")
        self.led.upsert_item("p", 83, title="Post-merge workflow fail: p#1",
                             issue_body=old_body)
        self.led.set_kv("open-post-merge-bug:p:workflow:actions_failed", "83")
        self.gh.issue_state.return_value = "OPEN"
        self.gh.workflow_runs_for_commit.return_value = [self.workflow(
            id=11, html_url="https://github.com/x/y/actions/runs/11")]

        self.tick()

        self.gh.create_issue.assert_not_called()
        self.gh.comment_create.assert_called_once()
        self.assertEqual(self.gh.comment_create.call_args.args[0], 83)
        self.assertIn("/actions/runs/11", self.gh.comment_create.call_args.args[1])
        self.assertEqual(
            self.led.get_kv("open-post-merge-bug:p:workflow:7:actions_failed"), "83"
        )
        self.assertFalse(
            self.led.get_kv("open-post-merge-bug:p:workflow:actions_failed")
        )

    @mock.patch("mahler.notify.send", return_value=True)
    def test_workflow_failure_matches_reordered_issue_title_and_recovers(self, ping):
        self.workflow_setup()
        self.led.upsert_item(
            "p", 83,
            title="Sync backend deploy on main fails npm audit (picomatch high advisory)",
            issue_body="The main deployment fails npm audit.\n"
                       "Tracked run: https://github.com/x/y/actions/runs/44166202813",
        )
        self.led.set_state(
            "p", 83, "needs_you",
            question="Wait for upstream, replace vitest/vite, or vendor picomatch?",
            sorted_at=iso(NOW),
        )
        self.gh.issue_state.return_value = "OPEN"
        self.gh.workflow_runs_for_commit.return_value = [self.workflow(id=44166202813)]

        self.tick()

        self.gh.create_issue.assert_not_called()
        self.gh.comment_create.assert_called_once()
        self.assertEqual(self.gh.comment_create.call_args.args[0], 83)
        self.assertEqual(
            self.led.get_kv("open-post-merge-bug:p:workflow:7:actions_failed"), "83"
        )

        self.gh.workflow_runs_for_commit.return_value = [
            self.workflow(id=44166202813, conclusion="success")
        ]
        self.tick()

        item = self.led.item("p", 83)
        self.assertEqual(item["state"], "inbox")
        self.assertIsNone(item["sorted_at"])
        recovery = self.gh.comment_create.call_args.args[1]
        self.assertIn("44166202813", recovery)
        self.assertIn(SHA, recovery)

    @mock.patch("mahler.notify.send", return_value=True)
    def test_workflow_failure_matches_item_with_only_run_id(self, ping):
        self.workflow_setup()
        self.led.upsert_item("p", 83, title="Audit remediation",
                             issue_body="Blocked by Actions run 44166202813.")
        self.led.set_state("p", 83, "needs_you", sorted_at=iso(NOW))
        self.gh.issue_state.return_value = "OPEN"
        self.gh.workflow_runs_for_commit.return_value = [self.workflow(id=44166202813)]

        self.tick()

        self.gh.create_issue.assert_not_called()
        self.gh.comment_create.assert_called_once()
        self.assertEqual(self.gh.comment_create.call_args.args[0], 83)
        self.assertEqual(
            self.led.get_kv("open-post-merge-bug:p:workflow:7:actions_failed"), "83"
        )
        self.gh.comment_create.reset_mock()
        self.gh.workflow_runs_for_commit.return_value = [
            self.workflow(id=44166202813, conclusion="success")
        ]

        self.tick()

        item = self.led.item("p", 83)
        self.assertEqual(item["state"], "inbox")
        self.assertIsNone(item["sorted_at"])
        self.gh.comment_create.assert_called_once()
        self.assertIn("44166202813", self.gh.comment_create.call_args.args[1])

    @mock.patch("mahler.notify.send", return_value=True)
    def test_workflow_green_rechecks_and_resumes_needs_you_item(self, ping):
        self.workflow_setup()
        self.led.upsert_item(
            "p", 83,
            title="Deploy sync backend on main fails npm audit",
            issue_body="Tracked run: https://github.com/x/y/actions/runs/10",
        )
        self.led.set_state("p", 83, "needs_you", sorted_at=iso(NOW))
        self.gh.issue_state.return_value = "OPEN"
        self.gh.workflow_runs_for_commit.return_value = [self.workflow(conclusion="success")]
        self.tick()
        self.tick()
        item = self.led.item("p", 83)
        self.assertEqual(item["state"], "inbox")
        self.assertIsNone(item["sorted_at"])
        self.gh.comment_create.assert_called_once()
        body = self.gh.comment_create.call_args.args[1]
        for evidence in (SHA, "/actions/runs/10", "main", "success"):
            self.assertIn(evidence, body)
        self.assertEqual(len(self.led.q("SELECT * FROM events WHERE kind='workflow_recovered'")), 1)

    @mock.patch("mahler.notify.send", return_value=True)
    def test_green_ci_does_not_clear_unrelated_review_followup(self, ping):
        self.workflow_setup()
        self.led.upsert_item(
            "p", 84,
            title="CI review follow-up: test fails on exact base origin/main",
            issue_body="The review follow-up mentions CI behavior.",
        )
        self.led.set_state(
            "p", 84, "needs_you",
            question="Should the CI test be changed?",
            sorted_at=iso(NOW),
        )
        self.gh.issue_state.return_value = "OPEN"
        self.gh.workflow_runs_for_commit.return_value = [
            self.workflow(name="CI", conclusion="success")
        ]

        self.tick()
        self.tick()

        self.assertEqual(self.led.item("p", 84)["state"], "needs_you")
        self.gh.comment_create.assert_not_called()

    @mock.patch("mahler.notify.send", return_value=True)
    def test_workflow_matching_excludes_unrelated_and_closed_items(self, ping):
        self.workflow_setup()
        for n, title in ((81, "Add Deploy sync backend documentation"),
                         (82, "Other workflow on main fails"),
                         (83, "Deploy sync backend on main fails")):
            self.led.upsert_item("p", n, title=title)
            self.led.set_state("p", n, "needs_you")
        self.gh.issue_state.return_value = "CLOSED"
        self.gh.workflow_runs_for_commit.return_value = [self.workflow(conclusion="success")]
        self.tick()
        self.assertTrue(all(self.led.item("p", n)["state"] == "needs_you" for n in (81, 82, 83)))
        self.gh.comment_create.assert_not_called()
        self.register("b" * 40)
        self.gh.workflow_runs_for_commit.return_value = [self.workflow(head_sha="b" * 40)]
        self.tick()
        self.gh.create_issue.assert_called_once()

    @mock.patch("mahler.notify.send", return_value=True)
    def test_different_workflows_on_same_commit_have_separate_bugs(self, ping):
        self.workflow_setup()
        self.gh.create_issue.side_effect = ["https://github.com/x/y/issues/98", "https://github.com/x/y/issues/99"]
        self.gh.issue_state.return_value = "OPEN"
        self.gh.workflow_runs_for_commit.return_value = [self.workflow(), self.workflow(id=11, workflow_id=8, name="Publish", html_url="https://github.com/x/y/actions/runs/11")]
        self.tick()
        self.assertEqual(self.gh.create_issue.call_count, 2)

    @mock.patch("mahler.notify.send", return_value=True)
    def test_newer_red_workflow_prevents_old_green_recovery(self, ping):
        self.workflow_setup()
        self.register("b" * 40)
        self.led.upsert_item("p", 83, title="Deploy sync backend on main fails")
        self.led.set_state("p", 83, "needs_you")
        self.gh.issue_state.return_value = "OPEN"
        self.gh.workflow_runs_for_commit.side_effect = lambda sha: [
            self.workflow(conclusion="success") if sha == SHA else
            self.workflow(id=11, head_sha=sha)]
        self.tick()
        self.assertEqual(self.led.item("p", 83)["state"], "needs_you")

    @mock.patch("mahler.notify.send", return_value=True)
    def test_workflow_link_recovers_on_new_commit_and_retries_comment(self, ping):
        self.workflow_setup()
        self.led.upsert_item("p", 83, title="Audit failure",
                             issue_body="https://github.com/x/y/actions/runs/10")
        self.gh.issue_state.return_value = "OPEN"
        self.gh.workflow_runs_for_commit.return_value = [self.workflow()]
        self.tick()
        self.gh.create_issue.assert_not_called()
        self.led.set_state("p", 83, "needs_you", sorted_at=iso(NOW))
        self.register("b" * 40)
        self.gh.workflow_runs_for_commit.side_effect = lambda sha: [
            self.workflow() if sha == SHA else self.workflow(
                id=12, head_sha=sha, conclusion="success",
                html_url="https://github.com/x/y/actions/runs/12")]
        self.gh.comment_create.reset_mock()
        self.gh.comment_create.side_effect = RuntimeError("offline")
        self.tick()
        self.assertEqual(self.led.item("p", 83)["state"], "needs_you")
        self.assertEqual(self.led.get_kv("open-post-merge-bug:p:workflow:7:actions_failed"), "83")
        self.gh.comment_create.side_effect = None
        self.tick()
        self.assertEqual(self.led.item("p", 83)["state"], "inbox")
        self.assertIn("b" * 40, self.gh.comment_create.call_args.args[1])
        self.assertFalse(self.led.get_kv("open-post-merge-bug:p:workflow:7:actions_failed"))

    def row(self, sha=SHA):
        return self.led.post_merge_check("p", 1, sha)

    def tick(self):
        post_merge.advance(self.ctx, self.projects)

    def wait_result(self, directory):
        deadline = time.monotonic() + 5
        while not (directory / "result.json").exists() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue((directory / "result.json").exists())

    def phase(self):
        row = dict(self.row())
        directory = post_merge._directory(row)
        self.tick()
        self.assertEqual(dict(self.row()), row)  # launch cannot also poll
        self.wait_result(directory)
        self.tick()

    def through_live(self):
        self.phase()
        self.phase()
        self.assertEqual(self.row()["phase"], "smoke")

    @mock.patch("mahler.notify.send", return_value=True)
    def test_paused_permission_incident_retry_restart_and_recovery(self, ping):
        self.cfg["projects"]["p"]["post_merge"].update(live_strategy="github")
        self.led.set_kv("post_merge_paused:p", "1")
        self.led.set_kv("post_merge_pause_alert:p", '{"status":"sent"}')
        self.gh.app = object()
        self.gh.app_login.return_value = "app/mahler-conductor"
        self.gh.exact_preview.return_value = (None, "HTTP 403")
        ping.side_effect = [False, True, True]
        self.tick()
        detail = post_merge.pause_diagnostic(self.led, "p")
        self.assertIn("HTTP 403", detail["reason"])
        request = detail["permission_request"]
        for expected in ("Deployments: Read-only", "settings/apps/mahler-conductor/permissions",
                         "settings/installations", "x/y", "access was denied"):
            self.assertIn(expected, request)
        self.assertEqual(detail["observed_at"], iso(self.now))
        self.led.close()
        self.led = Ledger(str(self.root / "ledger.db"), clock=lambda: self.now)
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.ctx.gh = mock.Mock(return_value=self.gh)
        self.tick()
        self.tick()
        self.assertEqual(ping.call_count, 2)
        self.assertEqual(len(self.led.q("SELECT * FROM events WHERE kind='post_merge_probe_diagnostic'")), 1)
        self.assertEqual(len(self.led.q("SELECT * FROM events WHERE kind='post_merge_permission_delivered'")), 1)
        for observation in ("merge SHA not found", "deployment lookup timed out"):
            self.gh.exact_preview.return_value = (None, observation)
            self.tick()
            self.assertEqual(post_merge.pause_diagnostic(self.led, "p")["permission_request"], request)
        self.gh.exact_preview.assert_called_with(SHA, self.row()["target"], timeout=5, return_reason=True)
        self.now += timedelta(days=2)
        self.gh.exact_preview.return_value = ("https://preview.example", "")
        self.tick()
        self.assertEqual(post_merge.pause_diagnostic(self.led, "p"), {})
        self.assertEqual(self.row()["failure_code"], "paused_expired")
        self.assertNotEqual(self.row()["status"], "PASS")
        self.led.set_kv("post_merge_paused:p", "1")
        self.register("b" * 40)
        self.gh.exact_preview.return_value = (None, "HTTP 403")
        self.tick()
        self.assertEqual(ping.call_count, 3)
        post_merge.resume(self.ctx, "p")
        self.assertEqual(post_merge.pause_diagnostic(self.led, "p"), {})

    @mock.patch("mahler.notify.send", return_value=True)
    def test_paused_exception_is_safe_and_project_scoped(self, ping):
        self.cfg["projects"]["p"]["post_merge"].update(live_strategy="github")
        self.cfg["projects"]["q"] = copy.deepcopy(self.cfg["projects"]["p"])
        post_merge.register(self.ctx, "q", 1, {"state": "MERGED", "mergeCommit": {"oid": SHA}})
        for name in ("p", "q"):
            self.led.set_kv(f"post_merge_paused:{name}", "1")
        self.gh.app = object()
        self.gh.app_login.side_effect = RuntimeError("SENTINEL_SECRET")
        self.gh.exact_preview.side_effect = RuntimeError("HTTP 403 SENTINEL_SECRET")
        other = mock.Mock()
        other.exact_preview.return_value = ("https://preview.example", "")
        self.ctx.gh = lambda name: self.gh if name == "p" else other
        post_merge.advance(self.ctx, [{"name": "p"}, {"name": "q"}])
        detail = post_merge.pause_diagnostic(self.led, "p")
        self.assertIn("HTTP 403", detail["reason"])
        self.assertIn("https://github.com/settings/apps", detail["permission_request"])
        self.assertNotIn("mahler-conductor", detail["permission_request"])
        self.assertEqual(post_merge.pause_diagnostic(self.led, "q"), {})
        self.assertEqual(self.led.get_kv("post_merge_paused:q"), "0")
        self.assertNotIn("SENTINEL_SECRET", str(detail) + str(ping.call_args_list) +
                         str([dict(r) for r in self.led.q("SELECT * FROM events")]))
        self.ctx.dry_run = True
        calls = self.gh.exact_preview.call_count
        self.tick()
        self.assertEqual(self.gh.exact_preview.call_count, calls)

    @mock.patch("mahler.notify.send", return_value=True)
    def test_non_app_denial_does_not_invent_app_permission_request(self, ping):
        self.cfg["projects"]["p"]["post_merge"].update(live_strategy="github")
        self.led.set_kv("post_merge_paused:p", "1")
        self.gh.app = None
        self.gh.exact_preview.return_value = (None, "HTTP 403 SENTINEL_SECRET")
        self.tick()
        detail = post_merge.pause_diagnostic(self.led, "p")
        self.assertIn("HTTP 403", detail["reason"])
        self.assertNotIn("permission_request", detail)
        self.gh.app_login.assert_not_called()
        ping.assert_not_called()
        self.assertNotIn("SENTINEL_SECRET", post_merge.pause_text(self.led, "p"))

    def test_builtin_live_strategies_feed_artifact_to_smoke(self):
        for strategy in ("github", "mahler"):
            with self.subTest(strategy=strategy):
                self.led.con.execute("DELETE FROM post_merge_checks")
                self.register()
                self.cfg["projects"]["p"]["post_merge"].update(
                    deploy_strategy="watch", live_strategy=strategy, live_command="")
                self.tick()
                artifact = "https://preview.example/build-10" if strategy == "github" else "mahler:" + SHA
                self.gh.exact_preview.return_value = (artifact, "")
                with mock.patch("mahler.launch_health.exact_live", return_value=artifact):
                    self.tick()
                self.assertEqual(self.row()["phase"], "smoke")
                self.assertEqual(self.row()["live_sha"], SHA)
                self.assertEqual(self.row()["artifact_ref"], artifact)
                if strategy == "mahler":
                    continue  # smoke is satisfied by the live proof; see the test below
                with mock.patch.object(post_merge.subprocess, "Popen") as launch:
                    # Use a fresh directory for each strategy's smoke intent.
                    with mock.patch.object(post_merge, "_directory", return_value=self.root / strategy):
                        self.tick()
                    self.assertEqual(launch.call_args.kwargs["env"]["MAHLER_ARTIFACT_REF"], artifact)

    def failed_mahler_live(self):
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        self.tick()
        self.led.update_post_merge_check(
            "p", 1, SHA, expected_phase="live", phase="live",
            status="FAIL", failure_code="timeout", summary="late launch")
        self.now += timedelta(days=1)

    def test_failed_live_recovers_once_through_normal_smoke_after_restart(self):
        self.failed_mahler_live()
        old_deadline = self.row()["deadline_at"]
        with mock.patch("mahler.launch_health.exact_live", return_value="mahler:" + SHA):
            self.tick()
            self.assertEqual((self.row()["status"], self.row()["phase"]), ("pending", "live"))
            self.assertGreater(self.row()["deadline_at"], old_deadline)
            self.restart()
            self.tick()
            self.assertEqual(self.row()["phase"], "smoke")
            self.tick()
            self.assertEqual(self.row()["status"], "PASS")
            self.tick()
        self.assertTrue(Path(self.row()["evidence_ref"]).is_file())
        self.assertEqual(len(self.led.q(
            "SELECT * FROM events WHERE kind='post_merge_live_reopened'")), 1)

    def test_failed_live_recovers_when_proven_head_contains_merge(self):
        self.failed_mahler_live()
        live = "b" * 40
        with mock.patch("mahler.launch_health.exact_live", return_value="mahler:" + live):
            self.tick()
            self.assertEqual((self.row()["status"], self.row()["phase"]), ("pending", "live"))
            self.tick()
            self.assertEqual((self.row()["phase"], self.row()["artifact_ref"]),
                             ("smoke", "mahler:" + live))
            self.tick()
            self.assertEqual(self.row()["status"], "PASS")
            self.assertEqual(self.row()["summary"], "Descendant live identity PASS (mahler self-host)")
            self.tick()
        self.assertIn(f"Live: {live}\nIdentity: descendant\n",
                      Path(self.row()["evidence_ref"]).read_text())
        self.assertEqual(len(self.led.q(
            "SELECT * FROM events WHERE kind='post_merge_live_reopened'")), 1)

    def test_failed_live_without_exact_proof_keeps_remediation(self):
        self.failed_mahler_live()
        original = dict(self.row())
        with mock.patch.object(post_merge, "_remediate") as remediate:
            for result in (None, "", launch_health.AWAITING_SELF_UPDATE,
                           RuntimeError("unavailable")):
                with mock.patch("mahler.launch_health.exact_live",
                                side_effect=[result]):
                    self.tick()
                self.assertEqual(dict(self.row()), original)
            self.assertEqual(remediate.call_count, 4)

    def test_recovered_live_accepts_late_proof_after_reopening(self):
        self.failed_mahler_live()
        with mock.patch("mahler.launch_health.exact_live", return_value="mahler:" + SHA):
            self.tick()
            self.assertEqual(self.row()["status"], "pending")
            self.now += timedelta(days=1)
            with mock.patch.object(post_merge, "_remediate"):
                self.tick()
                self.restart()
                self.tick()
        self.assertEqual(self.row()["status"], "PASS")
        self.assertEqual(len(self.led.q(
            "SELECT * FROM events WHERE kind='post_merge_live_reopened'")), 1)

    def fail_mahler(self, phase, code):
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        self.tick()
        if phase == "smoke":
            self.led.update_post_merge_check("p", 1, SHA, expected_phase="live",
                                             phase="smoke", live_sha=SHA)
        self.led.update_post_merge_check("p", 1, SHA, expected_phase=phase,
            phase=phase, status="FAIL", failure_code=code, summary="x")

    def test_recoverable_failure_holds_bug_until_window_is_spent(self):
        for phase, code in (("live", "timeout"), ("smoke", "timeout"),
                            ("smoke", "awaiting_self_update")):
            self.led.con.execute("DELETE FROM post_merge_checks")
            self.led.con.execute("DELETE FROM kv")
            self.gh.create_issue.reset_mock()
            self.register()
            self.fail_mahler(phase, code)
            with mock.patch("mahler.launch_health.exact_live", return_value=None):
                self.tick()
                self.gh.create_issue.assert_not_called()
                self.now += timedelta(seconds=post_merge.RECOVERY_WINDOW_SECONDS + 1)
                self.tick()
            self.gh.create_issue.assert_called_once()

    def test_smoke_awaiting_self_update_recovers_once(self):
        self.fail_mahler("smoke", "awaiting_self_update")
        with mock.patch("mahler.launch_health.exact_live", return_value="mahler:" + SHA):
            self.tick()
        self.assertEqual((self.row()["status"], self.row()["phase"]), ("pending", "live"))
        self.gh.create_issue.assert_not_called()

    def test_nonrecoverable_and_other_strategies_file_immediately(self):
        self.fail_mahler("smoke", "smoke_failed")
        self.tick()
        self.assertEqual(self.gh.create_issue.call_count, 1)
        self.led.con.execute("DELETE FROM post_merge_checks")
        self.led.con.execute("DELETE FROM kv")
        self.gh.create_issue.reset_mock()
        self.cfg["projects"]["p"]["post_merge"]["live_strategy"] = "command"
        self.register()
        self.led.update_post_merge_check("p", 1, SHA, expected_phase="deploy", phase="live")
        self.led.update_post_merge_check("p", 1, SHA, expected_phase="live", phase="live",
                                         status="FAIL", failure_code="timeout")
        self.tick()
        self.assertEqual(self.gh.create_issue.call_count, 1)

    def passed_with_bug(self, key=None):
        self.fail_mahler("live", "timeout")
        self.led.set_kv(key or f"post-merge-bug:p:1:{SHA}", "99")
        self.led.upsert_item("p", 99, state="working", title="bug")
        self.assertIsNotNone(self.led.claim("p", 99, "h", "run", 60)[0])
        self.led.con.execute(
            "UPDATE post_merge_checks SET status='PASS',phase='smoke',evidence_ref='/e/r.txt',"
            "summary='Descendant live identity PASS'")
        self.gh.issue_state.return_value = "OPEN"

    def test_late_pass_closes_linked_bug_and_releases_lease(self):
        self.passed_with_bug()
        self.tick()
        self.gh.close_issue.assert_called_once()
        comment = self.gh.close_issue.call_args.kwargs["comment"]
        self.assertTrue(comment.startswith("<!-- mahler:agent -->"))
        self.assertIn(SHA, comment)
        self.assertIn("Descendant live identity PASS", comment)
        self.assertIn("/e/r.txt", comment)
        self.assertIsNone(self.led.lease("p", 99, live_only=False))
        self.assertEqual(self.led.item("p", 99)["state"], "done")
        self.assertTrue(self.led.get_kv(f"post-merge-bug-closed:p:1:{SHA}"))
        self.tick()
        self.gh.close_issue.assert_called_once()

    def test_late_pass_leaves_workflow_bug_untouched(self):
        self.passed_with_bug(key=f"post-merge-bug:p:1:{SHA}:workflow:7")
        self.led.con.execute("DELETE FROM kv WHERE key=?", (f"post-merge-bug:p:1:{SHA}",))
        self.tick()
        self.gh.close_issue.assert_not_called()
        self.assertEqual(self.led.item("p", 99)["state"], "working")

    @mock.patch("mahler.notify.send")
    def test_shared_bug_stays_open_until_all_linked_checks_pass(self, ping):
        self.gh.issue_state.return_value = "OPEN"
        self.gh.close_issue.side_effect = lambda *args, **kwargs: setattr(
            self.gh.issue_state, "return_value", "CLOSED")
        policy = self.ctx.policy("p")
        for number in (2, 3):
            sha = f"{number:040x}"
            self.led.create_post_merge_check("p", number, sha, policy, tag=sha)
            self.led.update_post_merge_check("p", number, sha, expected_phase="deploy",
                                            phase="live")
            self.led.update_post_merge_check("p", number, sha, expected_phase="live",
                                            phase="live", status="FAIL", failure_code="timeout")
            self.report_failure(number)
            self.led.set_kv(f"post-merge-remediation:p:{number}:{sha}", "done")
        self.assertEqual(self.led.get_kv(f"post-merge-bug:p:3:{3:040x}"), "99")
        self.led.set_state("p", 99, "working")
        self.assertIsNotNone(self.led.claim("p", 99, "h", "run", 60)[0])
        self.assertTrue(self.led.reopen_post_merge_live("p", 2, f"{2:040x}"))
        self.assertTrue(self.led.update_post_merge_check(
            "p", 2, f"{2:040x}", expected_phase="live", phase="smoke",
            live_sha=f"{2:040x}", status="PASS", summary="PASS 2", evidence_ref="/e/2"))
        with mock.patch.object(post_merge, "_deliver"), mock.patch.object(post_merge, "_advance"):
            self.tick()
            self.gh.close_issue.assert_not_called()
            self.assertIsNotNone(self.led.lease("p", 99, live_only=False))
            self.assertEqual(self.led.item("p", 99)["state"], "working")
            self.assertFalse(self.led.get_kv(f"post-merge-bug-closed:p:2:{2:040x}"))

            self.assertTrue(self.led.reopen_post_merge_live("p", 3, f"{3:040x}"))
            self.tick()
            self.gh.close_issue.assert_not_called()
            self.assertIsNotNone(self.led.lease("p", 99, live_only=False))

            self.assertTrue(self.led.update_post_merge_check(
                "p", 3, f"{3:040x}", expected_phase="live", phase="smoke",
                live_sha=f"{3:040x}", status="PASS", summary="PASS 3", evidence_ref="/e/3"))
            self.tick()
        self.gh.close_issue.assert_called_once()
        self.assertIsNone(self.led.lease("p", 99, live_only=False))
        self.assertEqual(self.led.item("p", 99)["state"], "done")

    def mahler_smoke(self, live):
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        self.tick()
        with mock.patch("mahler.launch_health.exact_live", return_value="mahler:" + live):
            self.tick()
        self.assertEqual(self.row()["phase"], "smoke")

    def restart(self):
        self.led.close()
        self.led = Ledger(str(self.root / "ledger.db"), clock=lambda: self.now)
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.ctx.gh = mock.Mock(return_value=self.gh)

    def test_mahler_exact_report_and_single_delivery_after_restart(self):
        self.assert_mahler_report_and_delivery(SHA, "exact")

    def test_mahler_descendant_report_and_single_delivery_after_restart(self):
        self.assert_mahler_report_and_delivery("b" * 40, "descendant")

    def test_mahler_smoke_passes_when_daemon_advances_to_descendant(self):
        descendant = "b" * 40
        self.mahler_smoke(SHA)
        self.assertEqual(self.row()["artifact_ref"], "mahler:" + SHA)
        self.restart()
        with (
            mock.patch("mahler.launch_health.exact_live",
                       return_value="mahler:" + descendant) as observe,
            mock.patch.object(post_merge.subprocess, "Popen") as launch,
        ):
            self.tick()
        observe.assert_called_once_with(SHA, timeout=5, env=None)
        launch.assert_not_called()
        row = self.row()
        self.assertEqual(row["status"], "PASS")
        self.assertFalse(row["failure_code"])
        self.assertEqual(row["artifact_ref"], "mahler:" + SHA)
        self.assertEqual(row["summary"], "Descendant live identity PASS (mahler self-host)")
        report = Path(row["evidence_ref"])
        self.assertEqual(report.read_bytes(),
            f"Tag: {row['tag']}\nMerge: {SHA}\nLive: {descendant}\n"
            f"Identity: descendant\nSmoke: PASS\n".encode())

    def assert_mahler_report_and_delivery(self, live, identity):
        self.mahler_smoke(live)
        self.restart()
        with (
            mock.patch("mahler.launch_health.exact_live",
                       return_value="mahler:" + live) as observe,
            mock.patch.object(post_merge.subprocess, "Popen") as launch,
        ):
            self.tick()
        observe.assert_called_once_with(SHA, timeout=5, env=None)
        launch.assert_not_called()
        row = self.row()
        self.assertEqual(row["status"], "PASS")
        self.assertEqual(row["live_sha"], SHA)
        self.assertEqual(row["artifact_ref"], "mahler:" + live)
        self.assertEqual(row["summary"],
                         f"{identity.title()} live identity PASS (mahler self-host)")
        report = Path(row["evidence_ref"])
        self.assertEqual(report.read_bytes(),
            f"Tag: {row['tag']}\nMerge: {SHA}\nLive: {live}\n"
            f"Identity: {identity}\nSmoke: PASS\n".encode())
        self.led.add_uat("p", 1, 4, SHA, "test", "verify")
        self.restart()
        self.tick()
        self.restart()
        self.tick()
        self.assertEqual(len(list(self.root.rglob("report.md"))), 1)
        self.gh.comment_create.assert_called_once_with(
            1, "Smoke: PASS report=" + report.as_uri())
        self.assertEqual(len(self.led.q(
            "SELECT * FROM kv WHERE key LIKE 'post-merge-evidence:%'")), 1)


    @mock.patch("mahler.notify.send")
    def test_mahler_smoke_reobserves_past_former_canary_ceiling(self, ping):
        self.mahler_smoke(SHA)
        deadline = self.row()["deadline_at"]
        ceiling = NOW + 2 * launch_health.CANARY_INTERVAL
        self.now = ceiling - timedelta(seconds=4)
        with (
            mock.patch("mahler.launch_health.exact_live") as observe,
            mock.patch.object(post_merge.subprocess, "Popen") as launch,
        ):
            for result in (None, RuntimeError("private output"), None):
                observe.side_effect = result if isinstance(result, Exception) else None
                observe.return_value = result
                self.restart()
                self.tick()
                row = self.row()
                self.assertEqual((row["status"], row["phase"]), ("pending", "smoke"))
                if isinstance(result, Exception):
                    self.assertEqual(row["summary"],
                                     f"observation unavailable: {type(result).__name__}")
                    self.assertNotIn("private output", row["summary"])
                else:
                    self.assertEqual(row["summary"], "daemon not yet updated")
                self.assertEqual(row["deadline_at"], deadline)
                self.assertFalse(row["evidence_ref"])
                self.now = ceiling + timedelta(seconds=7200)
            launch.assert_not_called()
        self.assertFalse(self.led.q(
            "SELECT * FROM kv WHERE key LIKE 'post-merge-evidence:%'"))

    def test_mahler_smoke_self_update_defers_and_passes_after_restart(self):
        app, older_sha, merge_sha = self._setup_app_git()
        (Path(config.STATE) / "launch_ok").write_text(older_sha)
        # Model a persisted smoke row with the original 1800-second budget.
        self.register(sha=merge_sha)
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        self.tick()
        self.led.update_post_merge_check(
            "p", 1, merge_sha, expected_phase="live", phase="smoke",
            live_sha=merge_sha, artifact_ref="mahler:" + merge_sha)
        for seconds in (1799, 1800, 1801, 2400):
            self.now = NOW + timedelta(seconds=seconds)
            self.restart()
            self.tick()
            row = self.row(sha=merge_sha)
            self.assertEqual((row["status"], row["phase"]), ("pending", "smoke"))
            self.assertEqual(row["summary"], "awaiting daemon self-update")
            self.assertFalse(row["failure_code"])
            self.assertFalse(row["evidence_ref"])
        self.gh.create_issue.assert_not_called()
        # The daemon checks out the merge commit while launch_ok still names the
        # older proven launch (the atomic swap window). exact_live must defer
        # with "awaiting daemon self-update" instead of failing with "timeout"
        # before the extended ceiling; once launch_ok catches up, the check passes.
        subprocess.run(["git", "checkout", "-q", "--detach", merge_sha],
                       cwd=app, check=True)
        for seconds in (3000, 3300, 3599):
            self.now = NOW + timedelta(seconds=seconds)
            self.restart()
            self.tick()
            row = self.row(sha=merge_sha)
            self.assertEqual((row["status"], row["phase"]), ("pending", "smoke"))
            self.assertEqual(row["summary"], "awaiting daemon self-update")
            self.assertFalse(row["failure_code"])
            self.assertFalse(row["evidence_ref"])
        (Path(config.STATE) / "launch_ok").write_text(merge_sha)
        self.restart()
        self.tick()
        self.assertEqual(self.row(sha=merge_sha)["status"], "PASS")


    @mock.patch("mahler.notify.send")
    def test_awaiting_self_update_stays_pending_and_names_unproven_checkout(self, ping):
        # #2031: an installed-but-unlaunched checkout is a pending stage at any age.
        self.mahler_smoke(SHA)
        with mock.patch("mahler.launch_health.exact_live",
                        return_value=launch_health.AWAITING_SELF_UPDATE):
            for seconds in (1801, 3601, 7201):
                self.now = NOW + timedelta(seconds=seconds)
                self.restart()
                self.tick()
                row = self.row()
                self.assertEqual((row["status"], row["phase"]), ("pending", "smoke"))
                self.assertEqual(row["summary"], "awaiting daemon self-update")
                self.assertFalse(row["failure_code"])
        self.gh.create_issue.assert_not_called()

    @mock.patch("mahler.notify.send")
    def test_mahler_smoke_self_update_has_has_no_hard_ceiling(self, ping):
        self.mahler_smoke(SHA)
        # exact_live returns None (a transient git/launch_ok mismatch during the
        # atomic swap window) for several ticks, then recovers to mahler:<sha>.
        # The smoke check defers without timing out before the extended ceiling.
        self.now = NOW
        self.led.con.execute("DELETE FROM post_merge_checks")
        self.register(sha=SHA)
        self.mahler_smoke(SHA)
        with mock.patch("mahler.launch_health.exact_live") as observe:
            observe.side_effect = [None, None, None, "mahler:" + SHA]
            for seconds in (3000, 3300, 3599):
                self.now = NOW + timedelta(seconds=seconds)
                self.tick()
                row = self.row()
                self.assertEqual((row["status"], row["phase"]), ("pending", "smoke"))
                self.assertEqual(row["summary"], "daemon not yet updated")
                self.assertFalse(row["failure_code"])
            self.now = NOW + timedelta(seconds=3599)
            self.tick()
        self.assertEqual(self.row()["status"], "PASS")
        self.assertFalse(self.row()["failure_code"])

    def test_mahler_smoke_observation_passes_at_or_after_deadline(self):
        self.mahler_smoke(SHA)
        from mahler.ledger import parse
        deadline = parse(self.row()["deadline_at"])
        for seconds in (0, 1, 7200):
            with self.subTest(seconds=seconds):
                self.led.con.execute(
                    "UPDATE post_merge_checks SET status='pending',evidence_ref=''")
                def observe(*args, **kwargs):
                    self.now = deadline + timedelta(seconds=seconds)
                    return "mahler:" + SHA
                with mock.patch("mahler.launch_health.exact_live", side_effect=observe):
                    self.tick()
                self.assertEqual(self.row()["status"], "PASS")
                self.assertFalse(self.row()["failure_code"])
                self.assertIn("Smoke: PASS", Path(self.row()["evidence_ref"]).read_text())

    def test_live_observation_accepts_valid_artifact_at_or_after_deadline(self):
        from mahler.ledger import parse

        for strategy in ("mahler", "github"):
            with self.subTest(strategy=strategy):
                self.led.con.execute("DELETE FROM post_merge_checks")
                self.cfg["projects"]["p"]["post_merge"].update(
                    deploy_strategy="watch", live_strategy=strategy, live_command="")
                self.register()
                self.tick()
                deadline = parse(self.row()["deadline_at"])
                artifact = "mahler:" + SHA if strategy == "mahler" else "https://preview.example/build"
                observer = (mock.patch("mahler.launch_health.exact_live", return_value=artifact)
                            if strategy == "mahler" else
                            mock.patch.object(self.gh, "exact_preview",
                                              return_value=(artifact, "")))
                with observer:
                    for seconds in (0, 1):
                        with self.subTest(seconds=seconds):
                            self.led.con.execute(
                                "UPDATE post_merge_checks SET phase='live', status='pending'")
                            self.now = deadline + timedelta(seconds=seconds)
                            self.tick()
                            self.assertEqual(self.row()["phase"], "smoke")
                            self.assertEqual(self.row()["artifact_ref"], artifact)


    def test_live_observation_missing_artifact_github_times_out_mahler_waits(self):
        from mahler.ledger import parse

        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="github", live_command="")
        self.tick()
        deadline = parse(self.row()["deadline_at"])
        for value in ((None, ""), ("", "")):
            self.led.con.execute(
                "UPDATE post_merge_checks SET phase='live', status='pending', failure_code=''")
            self.now = deadline
            with mock.patch.object(self.gh, "exact_preview", return_value=value):
                self.tick()
            self.assertEqual(self.row()["failure_code"], "timeout")

        self.led.con.execute("DELETE FROM post_merge_checks")
        self.cfg["projects"]["p"]["post_merge"].update(live_strategy="mahler")
        self.now = NOW
        self.register()
        self.tick()
        for value in (None, ""):
            self.now = deadline + timedelta(seconds=7200)
            with mock.patch("mahler.launch_health.exact_live", return_value=value):
                self.tick()
            self.assertEqual((self.row()["status"], self.row()["phase"]), ("pending", "live"))
            self.assertFalse(self.row()["failure_code"])


    @mock.patch("mahler.notify.send")
    def test_mahler_smoke_unverified_summary_has_no_ceiling(self, ping):
        self.now = NOW + timedelta(seconds=1200)
        self.mahler_smoke(SHA)
        with mock.patch("mahler.launch_health.exact_live", return_value=None):
            for seconds in (1799, 1800, 3600, 3601, 4799, 7201, 86400):
                self.now = NOW + timedelta(seconds=seconds)
                self.restart()
                self.tick()
                self.assertEqual(self.row()["status"], "pending")
                self.assertEqual(self.row()["summary"], "daemon not yet updated")
                self.assertFalse(self.row()["evidence_ref"])

    def test_failed_mahler_smoke_timeout_recovers_after_restart(self):
        self.mahler_smoke(SHA)
        self.led.update_post_merge_check(
            "p", 1, SHA, expected_phase="smoke", phase="smoke",
            status="FAIL", failure_code="timeout")
        self.now += timedelta(days=1)
        with mock.patch.object(post_merge, "_remediate"):
            with mock.patch("mahler.launch_health.exact_live", return_value=None):
                self.tick()
                self.assertEqual(self.row()["status"], "FAIL")
            self.restart()
            with mock.patch("mahler.launch_health.exact_live", return_value="mahler:" + SHA):
                self.tick()
                self.assertEqual((self.row()["status"], self.row()["phase"]), ("pending", "live"))
                self.tick()
                self.tick()
                self.assertEqual(self.row()["status"], "PASS")
                self.assertIn("Smoke: PASS", Path(self.row()["evidence_ref"]).read_text())

    def _setup_app_git(self):
        self.led.con.execute("DELETE FROM post_merge_checks")
        app = Path(config.STATE) / "app"
        app.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init"], cwd=app, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=app, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=app, check=True)
        (app / "f").write_text("1")
        subprocess.run(["git", "add", "."], cwd=app, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "1"], cwd=app, check=True, capture_output=True)
        older_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=app, capture_output=True, text=True).stdout.strip()
        (app / "f").write_text("2")
        subprocess.run(["git", "add", "."], cwd=app, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "2"], cwd=app, check=True, capture_output=True)
        merge_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=app, capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "checkout", "-q", "--detach", older_sha], cwd=app, check=True)
        bin_dir = app / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        mahler_bin = bin_dir / "mahler"
        mahler_bin.write_text("#!/bin/sh\nexit 0\n")
        mahler_bin.chmod(0o755)
        return app, older_sha, merge_sha

    def transitioning_live(self):
        # Model #1793's shipment (17d9ee109dbd5468ada851191bd6d47a1f83e2ed)
        # with an equivalent old -> merge topology, entirely in temporary state.
        app, older, merge = self._setup_app_git()
        marker = Path(config.STATE) / "launch_ok"
        marker.write_text(older)
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        self.register(sha=merge)
        self.tick()
        self.tick()
        self.assertEqual(self.row(merge)["summary"], "awaiting daemon self-update")
        subprocess.run(["git", "checkout", "-q", "--detach", merge], cwd=app, check=True)
        from mahler.ledger import parse
        deadline = parse(self.row(merge)["deadline_at"])
        # The checkout advances before the next successful launch writes launch_ok.
        for when in (deadline - timedelta(seconds=1), deadline):
            self.now = when
            self.restart()
            with mock.patch.object(launch_health, "exact_live",
                                   wraps=launch_health.exact_live) as observe:
                self.tick()
            observe.assert_called_once()
            row = self.row(merge)
            self.assertEqual((row["status"], row["phase"]), ("pending", "live"))
            self.assertFalse(row["live_sha"])
            self.assertFalse(row["evidence_ref"])
        self.gh.create_issue.assert_not_called()
        return app, marker, merge

    def _journey(self, persisted_smoke):
        app, older, merge = self._setup_app_git()
        state = Path(config.STATE)
        (state / "launch_ok").write_text(older)
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        self.register(sha=merge)
        self.tick()
        if persisted_smoke:
            self.led.update_post_merge_check(
                "p", 1, merge, expected_phase="live", phase="smoke",
                live_sha=merge, artifact_ref="mahler:" + merge)
        phase = "smoke" if persisted_smoke else "live"
        ok = [{"name": "t", "status": "COMPLETED", "conclusion": "SUCCESS"}]
        pending = [{"name": "t", "status": "IN_PROGRESS", "conclusion": ""}]

        def stage(summary):
            for seconds in (1801, 3601, 7201):
                self.now = NOW + timedelta(seconds=seconds)
                self.restart()
                self.tick()
                row = self.row(sha=merge)
                self.assertEqual((row["status"], row["phase"], row["failure_code"]),
                                 ("pending", phase, ""), (summary, seconds))
                self.assertIn(summary, row["summary"])
                self.assertFalse(row["evidence_ref"])
        self.gh.base_checks.return_value = pending
        stage("awaiting CI")
        self.gh.base_checks.return_value = ok
        stage("awaiting daemon self-update")     # older proven launch, waiting for the launcher
        subprocess.run(["git", "checkout", "-q", "--detach", merge], cwd=app, check=True)
        stage("awaiting daemon self-update")     # installed, no first launch yet
        self.gh.create_issue.assert_not_called()
        (state / "launch_ok").write_text(merge)
        self.restart()
        self.tick()
        if not persisted_smoke:
            self.assertEqual(self.row(sha=merge)["phase"], "smoke")
            self.tick()
        row = self.row(sha=merge)
        self.assertEqual(row["status"], "PASS")
        self.assertIn("Smoke: PASS", Path(row["evidence_ref"]).read_text())

    def test_slow_healthy_update_stays_pending_then_passes_live(self):
        self.assertIsNone(self._journey(False))

    def test_slow_healthy_update_stays_pending_then_passes_persisted_smoke(self):
        self.assertIsNone(self._journey(True))

    def test_descendant_candidate_ci_is_pinned_in_live_and_smoke(self):
        app, older, merge = self._setup_app_git()
        subprocess.run(["git", "checkout", "-q", "--detach", merge], cwd=app, check=True)
        subprocess.run(["git", "commit", "--allow-empty", "-qm", "descendant"],
                       cwd=app, check=True)
        candidate = subprocess.run(["git", "rev-parse", "HEAD"], cwd=app,
                                   capture_output=True, text=True, check=True).stdout.strip()
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        for phase in ("live", "smoke"):
            for source in ("installed", "launcher_ref", "stale_ref", "proven_merge"):
                for outcome in ("FAILURE", "IN_PROGRESS", "SUCCESS"):
                    if source == "proven_merge" and outcome != "FAILURE":
                        continue
                    with self.subTest(phase=phase, source=source, outcome=outcome):
                        head = (merge if source == "proven_merge" else
                                older if source == "launcher_ref" else candidate)
                        ref = candidate if source in ("launcher_ref", "proven_merge") else merge
                        subprocess.run(["git", "checkout", "-q", "--detach", head],
                                       cwd=app, check=True)
                        ref_args = (["-d", "refs/remotes/origin/main"] if source == "installed"
                                    else ["refs/remotes/origin/main", ref])
                        subprocess.run(["git", "update-ref", *ref_args],
                                       cwd=app, check=True)
                        (Path(config.STATE) / "launch_ok").write_text(
                            merge if source == "proven_merge" else older)
                        self.led.con.execute("DELETE FROM post_merge_checks")
                        self.register(sha=merge)
                        self.tick()
                        if phase == "smoke":
                            self.led.update_post_merge_check(
                                "p", 1, merge, expected_phase="live", phase="smoke",
                                live_sha=merge, artifact_ref="mahler:" + merge)
                        self.now = NOW + timedelta(seconds=7201)
                        self.restart()
                        def checks(sha):
                            return [{"name": "t",
                                     "status": ("IN_PROGRESS" if outcome == "IN_PROGRESS"
                                                else "COMPLETED"),
                                     "conclusion": outcome if sha == candidate else "SUCCESS"}]
                        self.gh.base_checks.side_effect = checks
                        self.gh.base_checks.reset_mock()
                        with mock.patch.object(post_merge, "_remediate") as remediate:
                            self.tick()
                        row = self.row(merge)
                        expected = ("FAIL", "self_update_ci_failed") if outcome == "FAILURE" else ("pending", "")
                        self.assertEqual((row["status"], row["failure_code"]), expected)
                        self.gh.base_checks.assert_called_once_with(candidate)
                        if outcome == "FAILURE":
                            self.assertIn(candidate[:7], row["summary"])
                            remediate.assert_called_once()
                        else:
                            self.assertFalse(row["evidence_ref"])
                            remediate.assert_not_called()

    def test_unrelated_launcher_candidate_ci_cannot_fail_merge(self):
        app, older, merge = self._setup_app_git()
        subprocess.run(["git", "update-ref", "refs/remotes/origin/main", older],
                       cwd=app, check=True)
        (Path(config.STATE) / "launch_ok").write_text(older)
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        self.register(sha=merge)
        self.tick()
        self.gh.base_checks.side_effect = lambda sha: [
            {"name": "t", "status": "COMPLETED",
             "conclusion": "SUCCESS" if sha == merge else "FAILURE"}]
        self.tick()
        self.assertEqual(self.row(merge)["status"], "pending")
        self.gh.base_checks.assert_called_once_with(merge)

    def test_confirmed_blockers_fail_with_distinct_reasons_and_unrelated_evidence_waits(self):
        app, older, merge = self._setup_app_git()
        state = Path(config.STATE)
        (state / "launch_ok").write_text(older)
        (state / "logs").mkdir()
        other = "c" * 40
        breaker = json.dumps({"signature": "ValueError: #",
                              "retry_at": iso(NOW + launch_health.CANARY_INTERVAL)})
        gate = lambda cand, outcome="rejected", reason="tests_failed": (
            f"2026-10-08T00:00:00Z head={older} candidate={cand} "
            f"outcome={outcome} reason={reason}\n")
        red = [{"name": "t", "status": "COMPLETED", "conclusion": "FAILURE"}]
        def setup(kind):
            self.gh.base_checks.side_effect = None
            self.gh.base_checks.return_value = [
                {"name": "t", "status": "COMPLETED", "conclusion": "SUCCESS"}]
            (state / "logs" / "update.log").write_text("")
            for name in ("bad_sha",):
                (state / name).unlink(missing_ok=True)
            self.led.set_kv("launch_broken", "null")
            self.led.set_kv("launch_broken:p", "null")
            self.led.set_kv("launch_broken:q", "null")
            if kind == "bad_sha":
                (state / "bad_sha").write_text(merge)
            elif kind == "global_breaker":
                self.led.set_kv("launch_broken", breaker)
            elif kind == "project_breaker":
                self.led.set_kv("launch_broken:p", breaker)
            elif kind == "gate":
                (state / "logs" / "update.log").write_text(gate(merge))
            elif kind == "gate_restore":
                (state / "logs" / "update.log").write_text(
                    gate(merge, "blocked", "tests_failed_restore_failed"))
            elif kind == "red_ci":
                self.gh.base_checks.return_value = red
            elif kind == "other_bad_sha":
                (state / "bad_sha").write_text(other)
            elif kind == "other_project_breaker":
                self.led.set_kv("launch_broken:q", breaker)
            elif kind == "other_candidate_gate":
                (state / "logs" / "update.log").write_text(gate(other))
            elif kind == "superseded_gate":
                (state / "logs" / "update.log").write_text(
                    gate(merge) + gate(merge, "updated", "ci_and_tests_passed"))
            elif kind == "malformed_log":
                (state / "logs" / "update.log").write_text("garbage \x00 candidate=\n")
            elif kind == "superseded_ci_attempt":
                self.gh.base_checks.return_value = red + [
                    {"name": "t", "status": "COMPLETED", "conclusion": "SUCCESS"}]
            elif kind == "ci_pending":
                self.gh.base_checks.return_value = [
                    {"name": "t", "status": "IN_PROGRESS", "conclusion": ""}]
            elif kind == "ci_malformed":
                self.gh.base_checks.return_value = [None]
            elif kind == "ci_provider_error":
                self.gh.base_checks.side_effect = RuntimeError("private-payload")
        blockers = {"bad_sha": "self_update_bad_sha",
                    "global_breaker": "self_update_launch_breaker",
                    "project_breaker": "self_update_launch_breaker",
                    "gate": "self_update_gate_rejected",
                    "gate_restore": "self_update_gate_rejected",
                    "red_ci": "self_update_ci_failed"}
        waits = ("other_bad_sha", "other_project_breaker", "other_candidate_gate",
                 "superseded_gate", "malformed_log", "superseded_ci_attempt",
                 "ci_pending", "ci_malformed", "ci_provider_error")
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        codes = set()
        with mock.patch("mahler.notify.send"):
            for kind in tuple(blockers) + waits:
                with self.subTest(kind=kind):
                    self.led.con.execute("DELETE FROM post_merge_checks")
                    self.register(sha=merge)
                    self.tick()
                    setup(kind)
                    self.tick()
                    row = self.row(sha=merge)
                    if kind in blockers:
                        self.assertEqual((row["status"], row["failure_code"]),
                                         ("FAIL", blockers[kind]))
                        codes.add(kind)
                    else:
                        self.assertEqual((row["status"], row["failure_code"]), ("pending", ""))
                        self.assertNotIn("private-payload", row["summary"])
        self.assertEqual(len(codes), len(blockers))

    def _gate_setup(self, reason="tests_failed", outcome="rejected"):
        app, older, merge = self._setup_app_git()
        state = Path(config.STATE)
        (state / "launch_ok").write_text(older)
        (state / "logs").mkdir()
        log = state / "logs" / "update.log"
        log.write_text(f"2026-10-08T00:00:00Z head={older} candidate={merge} "
                       f"outcome={outcome} reason={reason}\n")
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        self.register(sha=merge)
        return app, older, merge, log

    def test_transient_gate_rejection_is_held_then_recovers_without_issue(self):
        app, older, merge, log = self._gate_setup()
        with mock.patch("mahler.post_merge._remediate") as remediate:
            self.tick()
            self.tick()
            self.assertEqual(self.row(sha=merge)["failure_code"], "self_update_gate_rejected")
            self.assertEqual(self.row(sha=merge)["status"], "FAIL")
            remediate.assert_not_called()
            log.write_text(log.read_text() + f"2026-10-08T00:20:00Z head={older} "
                           f"candidate={merge} outcome=updated reason=ci_and_tests_passed\n")
            subprocess.run(["git", "checkout", "-q", "--detach", merge], cwd=app, check=True)
            (Path(config.STATE) / "launch_ok").write_text(merge)
            self.now += timedelta(minutes=19)
            self.tick()
            self.tick()
            self.tick()
            remediate.assert_not_called()
        self.assertNotEqual(self.row(sha=merge)["status"], "FAIL")

    def test_persistent_gate_rejection_files_issue_after_window(self):
        app, older, merge, log = self._gate_setup()
        with mock.patch("mahler.post_merge._remediate") as remediate:
            self.tick()
            self.tick()
            remediate.assert_not_called()
            self.now += timedelta(seconds=post_merge.RECOVERY_WINDOW_SECONDS + 60)
            self.tick()
            remediate.assert_called_once()

    def test_gate_restore_failed_files_issue_immediately(self):
        app, older, merge, log = self._gate_setup("tests_failed_restore_failed", "blocked")
        with mock.patch("mahler.post_merge._remediate") as remediate:
            self.tick()
            self.tick()
            remediate.assert_called_once()

    def test_blocker_failure_is_not_reopened_by_later_proof(self):
        app, older, merge = self._setup_app_git()
        state = Path(config.STATE)
        (state / "launch_ok").write_text(older)
        (state / "bad_sha").write_text(merge)
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        self.register(sha=merge)
        with mock.patch("mahler.notify.send"):
            self.tick()
            self.tick()
            self.assertEqual(self.row(sha=merge)["failure_code"], "self_update_bad_sha")
            (state / "bad_sha").unlink()
            subprocess.run(["git", "checkout", "-q", "--detach", merge], cwd=app, check=True)
            (state / "launch_ok").write_text(merge)
            self.tick()
        self.assertEqual(self.row(sha=merge)["status"], "FAIL")

    def test_resume_does_not_settle_self_host_live_or_smoke_for_elapsed_time(self):
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        self.tick()
        self.assertEqual(self.row()["phase"], "live")
        self.now = NOW + timedelta(days=2)
        self.assertEqual(post_merge.resume(self.ctx, "p"), 0)
        self.assertEqual(self.row()["status"], "pending")
        self.led.update_post_merge_check("p", 1, SHA, expected_phase="live", phase="smoke",
                                         live_sha=SHA, artifact_ref="mahler:" + SHA)
        self.assertEqual(post_merge.resume(self.ctx, "p"), 0)
        self.assertEqual((self.row()["status"], self.row()["phase"]), ("pending", "smoke"))

    def test_installed_unproven_sha_and_mismatched_launch_ok_never_pass(self):
        app, older, merge = self._setup_app_git()
        state = Path(config.STATE)
        subprocess.run(["git", "checkout", "-q", "--detach", merge], cwd=app, check=True)
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        self.register(sha=merge)
        self.tick()
        for marker in (older, "d" * 40):
            (state / "launch_ok").write_text(marker)
            self.now += timedelta(seconds=9000)
            self.tick()
            self.tick()
            row = self.row(sha=merge)
            self.assertEqual((row["status"], row["phase"]), ("pending", "live"))
            self.assertFalse(row["live_sha"])

    def test_transitioning_live_exact_proof_after_restart(self):
        app, marker, merge = self.transitioning_live()
        marker.write_text(merge)
        self.restart()
        self.tick()
        self.assertEqual(self.row(merge)["phase"], "smoke")
        self.tick()
        self.assertEqual(self.row(merge)["status"], "PASS")

    def test_transitioning_live_descendant_proof_after_restart(self):
        app, marker, merge = self.transitioning_live()
        subprocess.run(["git", "commit", "--allow-empty", "-qm", "descendant"],
                       cwd=app, check=True)
        descendant = subprocess.check_output(["git", "rev-parse", "HEAD"],
                                             cwd=app, text=True).strip()
        marker.write_text(descendant)
        self.restart()
        self.tick()
        self.assertEqual(self.row(merge)["artifact_ref"], "mahler:" + descendant)
        self.tick()
        self.assertEqual(self.row(merge)["status"], "PASS")


    @mock.patch("mahler.notify.send")
    def test_transitioning_live_unavailable_stays_pending_until_proof(self, ping):
        app, marker, merge = self.transitioning_live()
        from mahler.ledger import parse
        deadline = parse(self.row(merge)["deadline_at"])
        marker.unlink()
        for when in (deadline, deadline + timedelta(seconds=7200)):
            self.now = when
            self.restart()
            self.tick()
            row = self.row(merge)
            self.assertEqual((row["status"], row["phase"], row["failure_code"]),
                             ("pending", "live", ""))
            self.assertFalse(row["evidence_ref"])
        marker.write_text(merge)
        self.tick()
        self.tick()
        self.assertEqual(self.row(merge)["status"], "PASS")

    def test_mahler_self_update_deferral(self):
        app, older_sha, merge_sha = self._setup_app_git()
        (Path(config.STATE) / "launch_ok").write_text(older_sha)

        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        self.register(sha=merge_sha)

        self.tick()
        self.tick()
        row = self.row(sha=merge_sha)
        self.assertEqual((row["status"], row["phase"]), ("pending", "live"))
        self.assertEqual(row["summary"], "awaiting daemon self-update")
        self.gh.create_issue.assert_not_called()

        from mahler.ledger import parse
        original_deadline = row["deadline_at"]
        self.now = parse(original_deadline) + timedelta(seconds=1)
        self.tick()
        row = self.row(sha=merge_sha)
        self.assertEqual((row["status"], row["phase"]), ("pending", "live"))
        self.assertEqual(row["summary"], "awaiting daemon self-update")
        self.assertEqual(row["deadline_at"], original_deadline)
        self.gh.create_issue.assert_not_called()
        self.restart()

        subprocess.run(["git", "checkout", "-q", "--detach", merge_sha], cwd=app, check=True)
        (Path(config.STATE) / "launch_ok").write_text(merge_sha)

        self.tick()
        row = self.row(sha=merge_sha)
        self.assertEqual(row["phase"], "smoke")
        self.assertEqual(row["live_sha"], merge_sha)
        self.assertEqual(row["artifact_ref"], "mahler:" + merge_sha)

        self.tick()
        row = self.row(sha=merge_sha)
        self.assertEqual(row["status"], "PASS")


    def test_mahler_self_update_never_fails_on_elapsed_time(self):
        app, older_sha, merge_sha = self._setup_app_git()
        (Path(config.STATE) / "launch_ok").write_text(older_sha)
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        self.register(sha=merge_sha)
        self.tick()
        self.tick()
        from mahler.ledger import parse
        for _ in range(3):
            self.now = parse(self.row(sha=merge_sha)["deadline_at"]) + timedelta(seconds=7200)
            self.tick()
            row = self.row(sha=merge_sha)
            self.assertEqual((row["status"], row["failure_code"]), ("pending", ""))

    def test_mahler_live_unknown_identity_stays_pending(self):
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        self.tick()
        from mahler.ledger import parse
        self.now = parse(self.row()["deadline_at"]) + timedelta(seconds=7200)
        with mock.patch("mahler.launch_health.exact_live", return_value=None):
            self.tick()
        self.assertEqual((self.row()["status"], self.row()["phase"]), ("pending", "live"))
        self.assertEqual(self.row()["summary"], "daemon not yet updated")

    def test_awaiting_self_update_is_not_reprobe_success(self):
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="mahler", live_command="")
        with mock.patch("mahler.launch_health.exact_live",
                        return_value=launch_health.AWAITING_SELF_UPDATE):
            self.assertFalse(post_merge._reprobe(self.ctx, "p"))

    def test_provider_errors_retry_until_original_deadline_and_isolate_projects(self):
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="github", live_command="")
        self.tick()
        self.cfg["projects"]["q"] = copy.deepcopy(self.cfg["projects"]["p"])
        self.projects.append({"name": "q"})
        post_merge.register(self.ctx, "q", 2, {"state": "MERGED", "mergeCommit": {"oid": SHA}})
        self.gh.exact_preview.side_effect = RuntimeError("private-provider-payload")
        deadline = self.row()["deadline_at"]
        self.tick()
        self.assertEqual(self.row()["status"], "pending")
        self.assertEqual(self.led.post_merge_check("q", 2, SHA)["phase"], "live")
        self.gh.exact_preview.side_effect = [(None, "no deployments found for environment"), ("https://preview.example/build", "")]
        self.tick()
        self.assertEqual(self.row()["phase"], "live")
        self.assertEqual(self.led.post_merge_check("q", 2, SHA)["phase"], "smoke")
        self.assertEqual(self.row()["deadline_at"], deadline)
        self.now += timedelta(seconds=1800)
        self.tick()
        self.assertEqual(self.row()["failure_code"], "timeout")
        self.assertNotIn("private-provider-payload", " ".join(self.ctx.lines))

    @mock.patch("mahler.notify.send")
    def test_live_timeout_reports_last_observation_after_restart(self, ping):
        from mahler.gh import GH
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="github", live_command="")
        self.tick()
        self.gh.pr_for_commit.return_value = 42
        provider = GH("x/y")
        self.gh.exact_preview.side_effect = provider.exact_preview
        with mock.patch.object(provider, "_gh", return_value="[]"):
            self.tick()
        self.assertEqual(self.row()["status"], "pending")
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.ctx.gh = mock.Mock(return_value=self.gh)
        self.now += timedelta(seconds=1800)
        self.tick()
        self.assertEqual(self.row()["failure_code"], "timeout")
        reason = "no deployments found for environment"
        self.assertIn(reason, self.row()["summary"])
        self.assertIn(reason, self.gh.create_issue.call_args.args[1])
        event = self.led.q1("SELECT detail FROM events WHERE kind='post_merge_failed'")
        self.assertIn(reason, json.loads(event["detail"])["diagnostic"])

    @mock.patch("mahler.notify.send")
    def test_live_lookup_http_403_recorded_in_summary_and_failure_event_without_payload(self, ping):
        from mahler.gh import GH, GHError
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="github", live_command="")
        self.tick()
        self.gh.pr_for_commit.return_value = 42
        provider = GH("x/y")
        self.gh.exact_preview.side_effect = provider.exact_preview
        secret_payload = "gh: Resource not accessible by integration (HTTP 403) authorization_token=SECRET_123"
        with mock.patch.object(provider, "_gh", side_effect=GHError(secret_payload)):
            self.tick()
        self.assertEqual(self.row()["status"], "pending")
        self.assertIn("HTTP 403", self.row()["summary"])
        self.assertNotIn("SECRET_123", self.row()["summary"])
        self.assertNotIn("authorization_token", self.row()["summary"])

        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.ctx.gh = mock.Mock(return_value=self.gh)
        self.now += timedelta(seconds=1800)
        self.tick()
        self.assertEqual(self.row()["status"], "FAIL")
        self.assertEqual(self.row()["failure_code"], "timeout")
        self.assertIn("HTTP 403", self.row()["summary"])
        self.assertNotIn("SECRET_123", self.row()["summary"])
        self.assertNotIn("authorization_token", self.row()["summary"])
        self.assertIn("HTTP 403", self.gh.create_issue.call_args.args[1])
        self.assertNotIn("SECRET_123", self.gh.create_issue.call_args.args[1])
        event = self.led.q1("SELECT detail FROM events WHERE kind='post_merge_failed'")
        detail = json.loads(event["detail"])
        self.assertIn("HTTP 403", detail["diagnostic"])
        self.assertNotIn("SECRET_123", detail["diagnostic"])

    @mock.patch("mahler.notify.send")
    def test_live_lookup_timeout_recorded_in_summary_and_failure_event(self, ping):
        from mahler.gh import GH, GHError
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="github", live_command="")
        self.tick()
        self.gh.pr_for_commit.return_value = 42
        provider = GH("x/y")
        self.gh.exact_preview.side_effect = provider.exact_preview
        with mock.patch.object(provider, "_gh", side_effect=GHError("gh api: Command '['gh']' timed out after 5 seconds")):
            self.tick()
        self.assertEqual(self.row()["status"], "pending")
        self.assertIn("timed out", self.row()["summary"])
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.ctx.gh = mock.Mock(return_value=self.gh)
        self.now += timedelta(seconds=1800)
        self.tick()
        self.assertEqual(self.row()["status"], "FAIL")
        self.assertEqual(self.row()["failure_code"], "timeout")
        self.assertIn("timed out", self.row()["summary"])
        self.assertIn("timed out", self.gh.create_issue.call_args.args[1])
        event = self.led.q1("SELECT detail FROM events WHERE kind='post_merge_failed'")
        detail = json.loads(event["detail"])
        self.assertIn("timed out", detail["diagnostic"])

    def test_observe_live_direct_exception_preserves_failure_class(self):
        from mahler.gh import GHError
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="github", live_command="")
        self.tick()
        # Direct exception from exact_preview with HTTP 403
        self.gh.exact_preview.side_effect = GHError("HTTP 403 Forbidden secret=leak")
        self.tick()
        self.assertEqual(self.row()["status"], "pending")
        self.assertIn("HTTP 403", self.row()["summary"])
        self.assertNotIn("secret=leak", self.row()["summary"])

        # Direct exception from exact_preview with timeout
        import subprocess
        self.gh.exact_preview.side_effect = subprocess.TimeoutExpired(["gh"], 5)
        self.tick()
        self.assertEqual(self.row()["status"], "pending")
        self.assertIn("timed out", self.row()["summary"])

    def test_pass_across_ticks_and_single_d10_evidence(self):
        self.led.upsert_item("p", 1, state="shipped")
        self.led.add_uat("p", 1, 4, SHA, "test", "verify", shipped_at=iso(NOW - timedelta(seconds=1)))
        self.through_live()
        self.phase()
        terminal = dict(self.row())
        self.assertEqual(terminal["status"], "PASS")
        self.assertEqual(self.led.item("p", 1)["state"], "shipped")
        self.gh.comment_create.assert_not_called()
        self.tick()
        body = self.gh.comment_create.call_args.args[1]
        evidence = completion_evidence({"body": body, "author": {"login": "conductor"},
            "url": "https://example.test/comment/1", "createdAt": iso(NOW)},
            iso(NOW - timedelta(seconds=1)), ("conductor",))
        self.assertEqual(evidence["kind"], "smoke")
        self.tick()
        self.register()
        self.assertEqual(dict(self.row()), terminal)
        self.gh.comment_create.assert_called_once()
        self.assertTrue(self.led.accept_evidence("p", 1, evidence))
        self.assertEqual(self.led.item("p", 1)["state"], "done")

    def test_restart_and_duplicate_poll_do_not_relaunch(self):
        with mock.patch.object(post_merge.subprocess, "Popen", side_effect=OSError("secret")):
            self.tick()
        self.assertEqual(self.row()["status"], "FAIL")
        self.assertNotIn("secret", self.row()["summary"])
        self.register("b" * 40)
        row = self.row("b" * 40)
        directory = post_merge._directory(row)
        directory.mkdir(parents=True)
        # Crash after the durable intent but before launch: never launch again.
        self.led.close()
        self.led = Ledger(str(self.root / "ledger.db"), clock=lambda: self.now)
        self.ctx.led = self.led
        with mock.patch.object(post_merge.subprocess, "Popen") as launch:
            self.tick()
            self.tick()
            launch.assert_not_called()
            self.assertEqual(self.row("b" * 40)["status"], "pending")
            self.now += timedelta(seconds=1800)
            self.tick()
            self.assertEqual(self.row("b" * 40)["failure_code"], "timeout")

    def test_running_restart_polls_same_result(self):
        self.cfg["projects"]["p"]["post_merge"]["deploy_command"] = "sleep .15"
        directory = post_merge._directory(self.row())
        self.tick()
        self.led.close()
        self.led = Ledger(str(self.root / "ledger.db"), clock=lambda: self.now)
        self.ctx.led = self.led
        with mock.patch.object(post_merge, "_launch") as launch:
            self.tick()
            self.assertEqual(self.row()["phase"], "deploy")
            self.wait_result(directory)
            self.tick()
            self.assertEqual(self.row()["phase"], "live")
            launch.assert_not_called()

    def test_github_smoke_result_wins_deadline_but_missing_result_times_out(self):
        from mahler.ledger import parse

        self.cfg["projects"]["p"]["post_merge"]["live_strategy"] = "github"
        cases = (("b" * 40, 0, True), ("c" * 40, 1, True), ("d" * 40, 0, False))
        for sha, seconds_late, result_exists in cases:
            with self.subTest(seconds_late=seconds_late, result_exists=result_exists):
                self.led.con.execute("DELETE FROM post_merge_checks")
                self.now = NOW
                self.register(sha)
                self.led.update_post_merge_check(
                    "p", 1, sha, expected_phase="deploy", phase="live")
                self.led.update_post_merge_check(
                    "p", 1, sha, expected_phase="live", phase="smoke", live_sha=sha)
                row = dict(self.row(sha))
                directory = post_merge._directory(row)
                directory.mkdir(parents=True)
                intent = {"identity": post_merge._identity(row), "token": "complete"}
                (directory / "intent.json").write_text(json.dumps(intent))
                if result_exists:
                    (directory / "result.json").write_text(json.dumps({
                        **intent, "pass": True, "tag": row["tag"],
                    }))

                self.now = parse(row["deadline_at"]) + timedelta(seconds=seconds_late)
                self.tick()

                settled = self.row(sha)
                if result_exists:
                    self.assertEqual(settled["status"], "PASS")
                    self.assertFalse(settled["failure_code"])
                else:
                    self.assertEqual(settled["status"], "FAIL")
                    self.assertEqual(settled["failure_code"], "timeout")

    def test_live_identity_mismatch_and_nonzero(self):
        for command, code in (("printf '{\"sha\":\"wrong\",\"tag\":\"wrong\"}'", "identity_mismatch"),
                              ("exit 9", "command_failed"), ("printf invalid", "command_failed")):
            with self.subTest(command=command):
                self.led.con.execute("DELETE FROM post_merge_checks")
                self.register()
                self.cfg["projects"]["p"]["post_merge"].update(deploy_strategy="watch", live_command=command)
                self.tick()
                directory = post_merge._directory(self.row())
                if directory.exists():
                    import shutil
                    shutil.rmtree(directory)
                self.phase()
                self.assertEqual(self.row()["failure_code"], code)

    def test_smoke_grammar_rejects_malformed_duplicate_skips_and_wrong_tag(self):
        reports = ["", f"Tag: {SHA}\n", f"Tag: {SHA}\nSmoke: SKIP\n",
                   f"Tag: {SHA}\nWaived: journey - reason\n", "Tag: wrong\nSmoke: PASS\n",
                   f"Tag: {SHA}\nSmoke: PASS\nSmoke: FAIL\n",
                   f"Tag: {SHA}\nTag: {SHA}\nSmoke: PASS\n", f"Tag: {SHA}\nSmoke: FAIL\n"]
        self.through_live()
        for index, report in enumerate(reports):
            with self.subTest(report=report):
                directory = self.root / f"report-{index}"
                directory.mkdir()
                intent = {"identity": post_merge._identity(self.row()), "token": "new"}
                (directory / "intent.json").write_text(json.dumps(intent))
                # A real command emits the fixture through stdin-free env transport.
                with mock.patch.dict("os.environ", {"TEST_REPORT": report}):
                    post_merge._worker(directory, 3, 'printf "%s" "$TEST_REPORT"')
                result = json.loads((directory / "result.json").read_text())
                self.assertFalse(result.get("pass") and result.get("tag") == SHA)
                with mock.patch.object(post_merge, "_directory", return_value=directory):
                    post_merge._poll(self.ctx, self.row(), directory)
                self.assertEqual(self.row()["failure_code"], "invalid_report")
                self.led.con.execute("UPDATE post_merge_checks SET status='pending', failure_code='' ")

    def test_stale_result_rejected(self):
        directory = post_merge._directory(self.row())
        directory.mkdir(parents=True)
        identity = post_merge._identity(self.row())
        (directory / "intent.json").write_text(json.dumps({"identity": identity, "token": "new"}))
        (directory / "result.json").write_text(json.dumps({"identity": identity, "token": "old"}))
        self.tick()
        self.assertEqual(self.row()["failure_code"], "stale_result")

    def test_disabled_dry_run_and_smoke_disabled(self):
        for field in ("enabled", "contract", "dry_run"):
            with self.subTest(field=field), mock.patch.object(post_merge, "_advance") as advance:
                self.cfg["projects"]["p"]["enabled"] = field != "enabled"
                self.cfg["projects"]["p"]["post_merge"]["enabled"] = field != "contract"
                self.ctx.dry_run = field == "dry_run"
                self.tick()
                advance.assert_not_called()
        self.ctx.dry_run = False
        self.through_live()
        self.cfg["projects"]["p"]["smoke"] = ""
        self.tick()
        self.assertEqual(self.row()["failure_code"], "smoke_disabled")

    def test_project_and_check_errors_do_not_stop_later_projects(self):
        self.cfg["projects"]["q"] = copy.deepcopy(self.cfg["projects"]["p"])
        self.projects.append({"name": "q"})
        post_merge.register(self.ctx, "q", 2, {"state": "MERGED", "mergeCommit": {"oid": SHA}})
        with mock.patch.object(post_merge, "_advance", side_effect=[RuntimeError("private"), None]) as advance:
            self.tick()
            self.assertEqual(advance.call_count, 2)
        with mock.patch.object(self.ctx, "policy", side_effect=[RuntimeError("private"), config.project_policy(self.cfg, "q")]), \
             mock.patch.object(post_merge, "_advance") as advance:
            self.tick()
            advance.assert_called_once()
        self.assertNotIn("private", " ".join(self.ctx.lines))

    def test_uncertain_evidence_post_is_recovered_without_duplicate(self):
        self.led.add_uat("p", 1, 4, SHA, "test", "verify", shipped_at=iso(NOW - timedelta(seconds=1)))
        self.through_live()
        self.phase()
        def uncertain(number, body):
            self.gh.issue_comments.return_value = [{"body": body, "author": {"login": "conductor"},
                "id": "123", "createdAt": iso(NOW)}]
            raise RuntimeError("uncertain")
        self.gh.comment_create.side_effect = uncertain
        self.tick()
        self.tick()
        self.gh.comment_create.assert_called_once()

    def passed_with_comment_from(self, login):
        self.led.add_uat("p", 1, 4, SHA, "test", "verify", shipped_at=iso(NOW - timedelta(seconds=1)))
        self.through_live()
        self.phase()
        body = "Smoke: PASS report=" + Path(self.row()["evidence_ref"]).as_uri()
        self.gh.issue_comments.return_value = [{"body": body, "author": {"login": login},
            "authorAssociation": "NONE", "id": "123", "createdAt": iso(NOW)}]
        self.tick()

    def test_existing_app_authored_smoke_comment_is_not_reposted(self):
        self.gh.authenticated_login.side_effect = GHError("App token has no user")
        self.gh.app_login.return_value = "app/mahler-conductor"
        self.passed_with_comment_from("mahler-conductor[bot]")
        self.gh.comment_create.assert_not_called()
        self.assertEqual(len(self.led.q(
            "SELECT * FROM kv WHERE key LIKE 'post-merge-evidence:%'")), 1)

    def test_stranger_copy_of_smoke_comment_does_not_suppress_delivery(self):
        self.passed_with_comment_from("stranger")
        self.gh.comment_create.assert_called_once()

    def test_newer_merge_cannot_receive_older_pass_evidence(self):
        self.led.add_uat("p", 1, 4, SHA, "test", "verify", shipped_at=iso(NOW - timedelta(seconds=1)))
        self.through_live()
        self.phase()
        self.register("b" * 40)
        with mock.patch.object(post_merge, "_advance"):
            self.tick()
        self.gh.comment_create.assert_not_called()

    def test_registration_recovery_uses_confirmed_merge_and_is_idempotent(self):
        self.led.con.execute("DELETE FROM post_merge_checks")
        post_merge.register(self.ctx, "p", 1, {"state": "CLOSED", "headRefOid": SHA})
        self.assertIsNone(self.row())
        self.led.upsert_item("p", 1, state="shipped")
        self.led.add_uat("p", 1, 4, SHA, "test", "verify")
        with mock.patch.object(post_merge, "_advance"):
            self.tick()
            original = dict(self.row())
            self.now += timedelta(seconds=60)
            self.tick()
        self.assertEqual(dict(self.row()), original)

    def test_account_environment_and_literal_metadata(self):
        self.cfg["accounts"] = {"work": {"env": {"DEPLOY_LOGIN": "work"}}}
        self.cfg["projects"]["p"]["account"] = "work"
        self.led.con.execute("UPDATE post_merge_checks SET artifact_ref=?", ("$(touch nope); `false`",))
        with mock.patch.dict("os.environ", {"GH_TOKEN": "personal-secret"}), \
             mock.patch.object(post_merge.subprocess, "Popen") as launch:
            self.tick()
            args, kwargs = launch.call_args
            self.assertNotIn("GH_TOKEN", kwargs["env"])
            self.assertEqual(kwargs["env"]["DEPLOY_LOGIN"], "work")
            self.assertEqual(kwargs["env"]["MAHLER_ARTIFACT_REF"], "$(touch nope); `false`")
            self.assertNotIn("$(touch nope)", " ".join(args[0]))
            self.assertTrue(kwargs["start_new_session"])

    def test_worker_timeout_and_large_output_are_terminal(self):
        for index, command in enumerate(("sleep 10", "yes output")):
            directory = self.root / f"worker-{index}"
            directory.mkdir()
            (directory / "intent.json").write_text(json.dumps({"identity": post_merge._identity(self.row()), "token": "x"}))
            post_merge._worker(directory, .05, command)
            self.assertEqual(json.loads((directory / "result.json").read_text())["error"], "command_failed")

    def test_post_merge_failure_files_linked_p1_bug_and_sends_ping(self):
        self.led.upsert_item("p", 1, state="shipped")
        self.led.add_uat("p", 1, 42, SHA, "test-feature", "needs nothing")
        self.cfg["ntfy"] = {"topic": "post-merge-alerts"}
        self.cfg["projects"]["p"]["post_merge"]["live_command"] = "exit 1"
        self.phase()  # deploy -> live
        self.gh.create_issue.reset_mock()
        with mock.patch("mahler.notify.send") as notify_mock:
            notify_mock.return_value = True
            self.phase()  # live runs and fails (exit 1)
            self.assertEqual(self.row()["status"], "FAIL")
            self.gh.create_issue.assert_called_once()
            args, _ = self.gh.create_issue.call_args
            title, body, labels = args
            self.assertIn("Post-merge live fail: p#1", title)
            self.assertEqual(labels, ["type:bug", "p1"])
            self.assertIn("#1", body)
            self.assertIn("PR #42", body)
            self.assertIn(SHA, body)
            self.assertIn("live", body)
            self.assertIn("<!-- mahler:post-merge-failure", body)
            notify_mock.assert_called_once()
            ping_args, ping_kwargs = notify_mock.call_args
            self.assertIn("Post-merge live failed: p#1", ping_args[1])
            self.assertIn("https://github.com/x/y/issues/99", ping_kwargs.get("click", ""))
            self.assertEqual(self.led.item("p", 99)["state"], "inbox")
            self.assertEqual(self.led.item("p", 99)["priority"], 1)

    def test_crash_recovery_after_each_point_does_not_duplicate_bug_or_ping(self):
        self.led.upsert_item("p", 1, state="shipped")
        self.led.add_uat("p", 1, 42, SHA, "test-feature", "needs nothing")
        self.cfg["ntfy"] = {"topic": "post-merge-alerts"}
        self.led.update_post_merge_check("p", 1, SHA, expected_phase="deploy",
                                         phase="deploy", status="FAIL", failure_code="command_failed")
        # Crash Point 1: Issue exists on GitHub via marker, but kv record lost
        self.gh.issue_by_marker.return_value = "https://github.com/x/y/issues/105"
        with mock.patch("mahler.notify.send") as notify_mock:
            notify_mock.return_value = True
            self.tick()
            self.gh.create_issue.assert_not_called()
            self.assertEqual(self.led.get_kv(f"post-merge-bug:p:1:{SHA}"), "105")
            self.assertEqual(notify_mock.call_count, 1)

        # Crash Point 2: Bug in kv, ping sent (in kv), retry tick does not duplicate either
        self.gh.create_issue.reset_mock()
        with mock.patch("mahler.notify.send") as notify_mock:
            self.tick()
            self.gh.create_issue.assert_not_called()
            notify_mock.assert_not_called()

    def report_failure(self, number, phase="live", code="timeout"):
        from mahler import failures
        return failures.report_post_merge(
            self.ctx, "p", number, f"{number:040x}", phase, code, pr=42,
            output="diagnostic tail ghp_0123456789abcdefghijklmn")

    @mock.patch("mahler.notify.send")
    def test_post_merge_failure_dedupes_against_open_bug_with_comment(self, ping):
        self.gh.issue_state.return_value = "OPEN"
        self.report_failure(2)
        original = dict(self.led.item("p", 99))
        self.report_failure(3)
        self.report_failure(3)  # remediation retry is not another failure
        self.gh.create_issue.assert_called_once()
        self.gh.comment_create.assert_called_once()
        number, body = self.gh.comment_create.call_args.args
        self.assertEqual(number, 99)
        for text in ("<!-- mahler:agent -->", f"{3:040x}", "#3", "PR #42",
                     "timeout", "live", "diagnostic tail"):
            self.assertIn(text, body)
        self.assertNotIn("ghp_0123456789abcdefghijklmn", body)
        self.assertEqual(self.led.get_kv(f"post-merge-bug:p:3:{3:040x}"), "99")
        self.assertEqual(self.led.item("p", 99)["title"], original["title"])
        self.assertEqual(json.loads(self.led.get_kv("post-merge-consecutive:p"))["count"], 2)

    @mock.patch("mahler.notify.send")
    def test_closed_post_merge_bug_allows_new_bug(self, ping):
        self.report_failure(2)
        self.gh.issue_state.return_value = "CLOSED"
        self.gh.create_issue.return_value = "https://github.com/x/y/issues/100"
        self.assertEqual(self.report_failure(3), 100)
        self.assertEqual(self.gh.create_issue.call_count, 2)
        self.gh.comment_create.assert_not_called()

    @mock.patch("mahler.notify.send")
    def test_consecutive_identical_failures_trigger_circuit_breaker_and_single_ping(self, ping):
        self.gh.issue_state.return_value = "OPEN"
        for number in (2, 3, 4, 4):
            self.report_failure(number)
        self.assertEqual(self.led.get_kv("post_merge_paused:p"), "1")
        alerts = [call for call in ping.call_args_list if "paused" in call.args[1].lower()]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].kwargs.get("priority", "default"), "default")
        with mock.patch.object(post_merge, "_advance") as advance:
            self.tick()
            self.tick()
            advance.assert_not_called()

    def trip(self):
        self.gh.issue_state.return_value = "OPEN"
        for number in (2, 3, 4):
            self.report_failure(number)
        self.assertEqual(self.led.get_kv("post_merge_paused:p"), "1")

    def expire(self):
        self.now = self.now + timedelta(days=3)

    @mock.patch("mahler.notify.send")
    def test_post_merge_pause_records_timestamp_and_event(self, ping):
        self.trip()
        self.assertEqual(self.led.get_kv("post_merge_paused_at:p"), iso(self.now))
        events = self.led.q("SELECT * FROM events WHERE kind='post_merge_paused'")
        self.assertEqual(len(events), 1)
        detail = json.loads(events[0]["detail"])
        self.assertEqual((detail["phase"], detail["failure_code"], detail["count"]),
                         ("live", "timeout", 3))

    @mock.patch("mahler.notify.send")
    def test_resume_settles_overdue_checks_without_bug_or_streak_cascade(self, ping):
        self.trip()
        creates = self.gh.create_issue.call_count
        self.expire()
        self.assertEqual(post_merge.resume(self.ctx, "p", source="cli"), 1)
        self.assertNotEqual(self.led.get_kv("post_merge_paused:p"), "1")
        row = self.row()
        self.assertEqual((row["status"], row["failure_code"]), ("FAIL", "paused_expired"))
        self.assertIn("expired while paused", row["summary"])
        self.tick()
        self.assertEqual(self.gh.create_issue.call_count, creates)
        self.assertEqual(json.loads(self.led.get_kv("post-merge-consecutive:p"))["count"], 0)
        self.assertNotEqual(self.led.get_kv("post_merge_paused:p"), "1")
        event = self.led.q1("SELECT detail FROM events WHERE kind='post_merge_resumed'")
        self.assertEqual(json.loads(event["detail"]), {"source": "cli", "settled": 1})

    @mock.patch("mahler.notify.send")
    def test_re_probe_clears_pause_when_live_lookup_succeeds(self, ping):
        self.trip()
        self.cfg["projects"]["p"]["post_merge"].update(
            deploy_strategy="watch", live_strategy="github", live_command="")
        self.gh.exact_preview.return_value = (None, "merge SHA not found")
        self.tick()
        self.assertEqual(self.led.get_kv("post_merge_paused:p"), "1")
        self.gh.exact_preview.return_value = ("https://preview.example", "")
        self.tick()
        self.assertNotEqual(self.led.get_kv("post_merge_paused:p"), "1")
        event = self.led.q1("SELECT detail FROM events WHERE kind='post_merge_resumed'")
        self.assertEqual(json.loads(event["detail"])["source"], "re_probe")
        self.assertEqual(self.row()["phase"], "live")

    @mock.patch("mahler.notify.send")
    def test_cmd_resume_project_unpauses_post_merge(self, ping):
        from types import SimpleNamespace
        from mahler import cli
        for command, args in ((cli.cmd_resume, {"project": "p"}),
                              (cli.cmd_resume, {"project": None}),
                              (cli.cmd_unstick, {"project": "p"})):
            with self.subTest(command=command.__name__, args=args):
                self.led.set_kv("post_merge_paused:p", "1")
                with mock.patch("mahler.ship.unstick", return_value=0), \
                        mock.patch("sys.stdout"):
                    command(SimpleNamespace(**args), self.cfg, self.led)
                self.assertNotEqual(self.led.get_kv("post_merge_paused:p"), "1")

    @mock.patch("mahler.notify.send")
    def test_failed_circuit_breaker_ping_retries_while_project_is_paused(self, ping):
        self.gh.issue_state.return_value = "OPEN"
        pause_attempts = 0

        def send(_cfg, title, *_args, **_kwargs):
            nonlocal pause_attempts
            if "Post-merge checks paused" in title:
                pause_attempts += 1
                return pause_attempts > 1
            return True
        ping.side_effect = send

        for number in (2, 3, 4):
            self.report_failure(number)
        paused_alerts = lambda: [
            call for call in ping.call_args_list
            if "Post-merge checks paused" in call.args[1]
        ]
        self.assertEqual(len(paused_alerts()), 1)
        self.assertEqual(self.led.get_kv("post_merge_paused:p"), "1")

        self.tick()
        self.assertEqual(len(paused_alerts()), 2)
        self.tick()
        self.assertEqual(len(paused_alerts()), 2)
        self.assertEqual(self.led.get_kv("post_merge_paused:p"), "1")

    @mock.patch("mahler.notify.send")
    def test_different_failure_resets_streak_and_has_distinct_bug(self, ping):
        self.gh.issue_state.return_value = "OPEN"
        self.report_failure(2)
        self.report_failure(3)
        self.gh.create_issue.return_value = "https://github.com/x/y/issues/100"
        self.report_failure(4, code="command_failed")
        self.assertNotEqual(self.led.get_kv("post_merge_paused:p"), "1")
        self.assertEqual(json.loads(self.led.get_kv("post-merge-consecutive:p"))["count"], 1)
        self.assertEqual(self.gh.create_issue.call_count, 2)

    @mock.patch("mahler.notify.send")
    def test_post_merge_pass_resets_consecutive_failure_count(self, ping):
        self.report_failure(2)
        self.through_live()
        self.phase()
        self.assertEqual(self.row()["status"], "PASS")
        self.assertEqual(json.loads(self.led.get_kv("post-merge-consecutive:p"))["count"], 0)
        self.report_failure(3)
        self.tick()  # old PASS delivery must not erase a newer failure
        self.assertEqual(json.loads(self.led.get_kv("post-merge-consecutive:p"))["count"], 1)

    def test_post_merge_register_skips_post_merge_failure_bugs(self):
        self.led.con.execute("DELETE FROM post_merge_checks")
        for fields in ({"issue_body": "<!-- mahler:post-merge-failure project=p -->"},
                       {"title": "Post-merge live fail: p#2", "issue_body": "## Plan\nFix it"}):
            self.led.upsert_item("p", 1, **fields)
            self.register()
            self.assertIsNone(self.row())

    def test_raw_post_merge_bug_held_when_upstream_cause_open(self):
        from mahler import tick
        self.led.upsert_item("p", 2, state="ready")
        body = "<!-- mahler:post-merge-failure project=p -->\nFailure notice"
        policy = self.ctx.policy("p")
        for state in ("inbox", "ready"):
            with self.subTest(state=state):
                self.led.upsert_item("p", 99, state=state, issue_body=body, depends="[2]")
                candidates = tick._candidates(self.ctx, [policy])
                self.assertNotIn(99, [it["number"] for _, _, it in candidates])
                self.assertTrue(any(h["kind"] == "upstream_cause" and h["number"] == 99
                                    for h in self.ctx.holds))
        self.led.upsert_item("p", 2, state="done")
        self.assertIn(99, [it["number"] for _, _, it in tick._candidates(self.ctx, [policy])])
        self.led.upsert_item("p", 2, state="ready")
        self.led.upsert_item("p", 99, state="inbox", issue_body=body + "\n## Plan\nFix cause")
        self.assertIn(99, [it["number"] for _, _, it in tick._candidates(self.ctx, [policy])])

    def test_auto_revert_opt_in_prepares_revert_and_recovers_without_duplicates(self):
        self.led.upsert_item("p", 1, state="shipped")
        self.led.add_uat("p", 1, 42, SHA, "test-feature", "needs nothing")
        self.led.update_post_merge_check("p", 1, SHA, expected_phase="deploy",
                                         phase="deploy", status="FAIL", failure_code="timeout")
        # auto_revert = false: never calls revert
        self.cfg["projects"]["p"]["post_merge"]["auto_revert"] = False
        with mock.patch("mahler.console.revert.revert") as revert_mock:
            self.tick()
            revert_mock.assert_not_called()

        # auto_revert = true: calls revert with recover=True
        self.led.con.execute("DELETE FROM kv WHERE key LIKE 'post-merge-remediation%'")
        self.cfg["projects"]["p"]["post_merge"]["auto_revert"] = True
        with mock.patch("mahler.console.revert.revert") as revert_mock:
            revert_mock.return_value = ("done", "200")
            self.tick()
            revert_mock.assert_called_once_with(self.ctx, "p", 1, 42, source="post_merge", recover=True)

        # Crash recovery on next tick: does not duplicate
        with mock.patch("mahler.console.revert.revert") as revert_mock:
            self.tick()
            revert_mock.assert_not_called()

    def test_credentials_and_personal_captures_redacted_in_issue_event_and_ping(self):
        secret = "ghp_0123456789abcdefghijklmn"
        url_secret = "postgres://bob:s3cret@db.example.com:5432/app"
        self.led.upsert_item("p", 1, state="shipped")
        self.led.add_uat("p", 1, 42, SHA, "test-feature", "needs nothing")
        self.cfg["ntfy"] = {"topic": "alerts"}
        self.led.update_post_merge_check("p", 1, SHA, expected_phase="deploy",
                                         phase="deploy", status="FAIL", failure_code="command_failed")
        from mahler import failures
        with mock.patch("mahler.notify.send") as notify_mock:
            notify_mock.return_value = True
            failures.report_post_merge(self.ctx, "p", 1, SHA, "deploy", "command_failed",
                                       output=f"Error leaking {secret} and {url_secret}")
            self.gh.create_issue.assert_called_once()
            _, body, _ = self.gh.create_issue.call_args[0]
            self.assertNotIn(secret, body)
            self.assertNotIn("s3cret", body)
            self.assertIn("<redacted>", body)
            ping_args = notify_mock.call_args[0]
            self.assertNotIn(secret, ping_args[1])
            self.assertNotIn(secret, ping_args[2])
            events = self.led.q("SELECT * FROM events WHERE kind='post_merge_failed'")
            self.assertEqual(len(events), 1)
            self.assertNotIn(secret, events[0]["detail"])


class NamedFailureReleaseTests(unittest.TestCase):
    setUp = PostMergeTests.setUp
    register = PostMergeTests.register
    tick = PostMergeTests.tick
    row = PostMergeTests.row
    phase = PostMergeTests.phase
    wait_result = PostMergeTests.wait_result
    through_live = PostMergeTests.through_live

    def prepare(self):
        self.cfg["projects"]["mahler"] = self.cfg["projects"].pop("p")
        self.cfg["projects"]["mahler"]["repo"] = "owner/mahler"
        self.cfg["projects"]["app"] = {"enabled": True, "repo": "owner/app"}
        self.projects = [{"name": "mahler"}]
        self.led.upsert_item("mahler", 1, state="shipped", title="Fix app#8",
                             issue_body="Failures app#5 app#7 app#9 app#10 app#11 app#5")
        self.led.add_uat("mahler", 1, 4, SHA, "fix", "verify", shipped_at=iso(NOW))
        post_merge.register(self.ctx, "mahler", 1,
                            {"state": "MERGED", "mergeCommit": {"oid": SHA}})
        for n, state in ((5, "failed"), (6, "failed"), (7, "parked"),
                         (8, "needs_you"), (9, "ready"), (10, "done"), (11, "shipped")):
            self.led.upsert_item("app", n, state=state, attempts=3)
        self.app_gh = mock.Mock()
        self.app_gh.issue_comments.return_value = []
        self.ctx.gh.side_effect = lambda name: self.app_gh if name == "app" else self.gh

    def test_live_pass_releases_only_named_failures_once(self):
        self.prepare()
        self.led.upsert_item("app", 7, pr=82)
        self.led.upsert_item("app", 12, state="parked")
        with mock.patch.object(post_merge, "_advance"):
            self.tick()
        self.assertEqual(self.led.item("app", 5)["state"], "failed")
        self.app_gh.comment_create.assert_not_called()
        report = self.root / "report.md"
        report.write_text(f"Tag: {SHA}\nSmoke: PASS\n")
        self.led.update_post_merge_check("mahler", 1, SHA, expected_phase="deploy", phase="live")
        self.led.update_post_merge_check("mahler", 1, SHA, expected_phase="live", phase="smoke", live_sha=SHA)
        self.led.update_post_merge_check("mahler", 1, SHA, expected_phase="smoke",
            phase="smoke", status="PASS", evidence_ref=str(report))
        self.tick()
        for n, state in ((5, "ready"), (6, "failed"), (7, "verifying"),
                         (8, "ready"), (9, "ready"), (10, "done"), (11, "shipped")):
            self.assertEqual(self.led.item("app", n)["state"], state)
            self.assertEqual(self.led.item("app", n)["attempts"], 0 if n in (5, 7, 8) else 3)
        self.assertEqual(self.led.item("app", 12)["state"], "parked")
        self.assertEqual(self.app_gh.comment_create.call_count, 3)
        for call in self.app_gh.comment_create.call_args_list:
            self.assertTrue(call.args[1].startswith("<!-- mahler:agent -->"))
            self.assertIn("https://github.com/owner/mahler/issues/1", call.args[1])
        events = self.led.q("SELECT * FROM events WHERE kind='named_failures_released'")
        self.assertTrue(events)
        self.led.upsert_item("app", 5, state="failed")
        self.tick()
        self.assertEqual(self.led.item("app", 5)["state"], "failed")
        self.assertEqual(self.led.item("app", 12)["state"], "parked")
        self.assertEqual(self.app_gh.comment_create.call_count, 3)
        self.assertEqual(len(self.led.q("SELECT * FROM events WHERE kind='named_failures_released'")), len(events))

    def test_reference_resolution(self):
        from mahler.gh import dependency_target, depends_of, referenced_items
        projects = [{"name": name, "repo": repo, "enabled": enabled} for name, repo, enabled in
                    (("mahler", "owner/mahler", True), ("app", "owner/app", True),
                     ("other", "other/app", True), ("off", "owner/off", False),
                     ("phish-in", "mkny13/couch-tour", True),
                     ("hockey", "mkny13/hockey-draft-copilot", True))]
        self.assertEqual(referenced_items(
            "app#5 owner/app#5 OWNER/APP#5 other/app#6 off#2 mahler#1 "
            "unknown#3 prefix/owner/app#7 owner/app#8suffix", "mahler", projects),
            [("app", 5), ("other", 6)])
        self.assertEqual(referenced_items("phish-in#842", "mahler", projects),
                         [("phish-in", 842)])
        self.assertEqual(referenced_items("hockey#123", "mahler", projects),
                         [("hockey", 123)])
        self.assertEqual(referenced_items("couch-tour#842 mkny13/couch-tour#842", "mahler", projects),
                         [("phish-in", 842)])
        self.assertEqual(
            [dependency_target(d, "mahler", projects) for d in depends_of("Depends on: phish-in#842, hockey#123")],
            [("phish-in", 842), ("hockey", 123)])
        ambiguous = projects + [{"name": "couch-tour", "repo": "other/something", "enabled": True}]
        self.assertIsNone(dependency_target({"repo": "couch-tour", "number": 842}, "mahler", ambiguous))
        self.assertEqual(referenced_items("couch-tour#842", "mahler", ambiguous), [])




if __name__ == "__main__":
    unittest.main()
