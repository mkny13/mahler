"""The conductor ships (DESIGN D18, mahler#16): a build that ended DONE is
pushed, opened as a PR, watched across ticks and squash-merged on green — but
only while Mahler still holds the lease (D6).

Everything runs against an in-memory Ledger with gh, git and ping mocked.
"""

import copy
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import tests
from mahler import ci_failures, cli, config, finalize, gh as gh_module, platforms, review_stall, router, runner, scheduler, ship, sync, tick, waits
from mahler.ledger import CONDUCTOR, Ledger, iso, parse

NOW = datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)


def setUpModule():
    from mahler import cline_free
    for patcher in (
            mock.patch.object(cline_free, "fetch_free_models", return_value=None),
            mock.patch("mahler.platforms.probe_cline_model", return_value=None)):
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


ISSUE_BODY = ("## Problem\n\nmake it so\n\n## Needs a human to check\n"
              "- the new ping arrives\n- nothing else\n")


class FakeGH:
    def __init__(self):
        self.existing_pr = None
        self.view_state = "OPEN"
        self.view_body = gh_module.pr_body(5, "wired the exporter",
                                           "- the new ping arrives")
        self.rollup = [{"state": "SUCCESS"}]
        self.mergeable = "MERGEABLE"
        self.head_sha = "abc123"
        self.base_sha = "base0"
        self.pushed, self.created, self.merged, self.comments = [], [], [], []
        self.fail_view = set()
        self.queue = False    # simulate a merge queue: pr_merge only enqueues
        self.required_checks = set()

    def required_status_checks(self, branch):
        return getattr(self, "required_checks", None) or set()

    def ci_retry_runs(self, head, base, *, reported=False):
        return []

    def issue_labels(self, number):
        return getattr(self, "labels", ["mahler:verifying", "type:feature"])

    def pr_close(self, number, comment):
        self.comments.append(comment)

    def delete_branch(self, branch):
        self.deleted_branches = getattr(self, "deleted_branches", []) + [branch]

    def close_issue(self, number):
        self.closed = number

    def set_state_label(self, number, state, current):
        self.labels = [x for x in current if x not in gh_module.LABEL_STATES]
        self.labels.append(gh_module.STATE_LABELS[state])

    def issue_body(self, number):
        return ISSUE_BODY

    def issue_state(self, number):
        return "OPEN"

    def push_branch(self, path, branch, ref):
        self.pushed.append((branch, ref))
        return "abc123def"

    def pr_for_head(self, head):
        return self.existing_pr

    def pr_create(self, head, base, title, body):
        self.created.append((head, base, title, body))
        return 88

    def pr_edit_body(self, number, body):
        self.edited_bodies = getattr(self, "edited_bodies", [])
        self.edited_bodies.append((number, body))
        self.view_body = body

    def failed_job_logs(self, run_id):
        return getattr(self, "job_logs", "")

    def rerun_failed_jobs(self, run_id):
        self.rerun_jobs = getattr(self, "rerun_jobs", [])
        self.rerun_jobs.append(run_id)

    def actions_run(self, run_id):
        return {"run_attempt": 1, "status": "completed", "conclusion": "failure"}

    def pr_view(self, number):
        if number in self.fail_view:
            raise gh_module.GHError("github down")
        return {"state": self.view_state, "body": self.view_body,
                "statusCheckRollup": self.rollup, "mergeable": self.mergeable,
                "headRefName": "mahler/5-x", "headRefOid": self.head_sha,
                "baseRefName": "main", "baseRefOid": self.base_sha,
                "mergeStateStatus": self.merge_state,
                "mergeCommit": {"oid": "4c1f0abfeed5"}}

    def pr_refresh_mergeability(self, number):
        pass

    def failed_run_log(self, branch, tail=150):
        return 123, "CI assertion failed"

    def issue_state(self, number):
        return "OPEN"

    def base_in_head(self, path, base, head):
        return True

    def dependency_files(self, path, base, head):
        return {}, {}

    def pr_merge(self, number, head):
        assert head == self.head_sha
        self.merged.append(number)
        if not self.queue:                # a real merge (no queue) is synchronous
            self.view_state = "MERGED"

    merge_state = "CLEAN"
    sources = None    # {(sha, file, line): text}; None = every line reads the same

    def source_line(self, path, sha, file, line):
        if self.sources is None:
            return "x = f'{token}'"
        return self.sources.get((sha, file, line))

    diff_files_result = ["file1.py", "file2.py"]

    def diff_files(self, path, old_head, new_head):
        return getattr(self, "diff_files_result", ["file1.py", "file2.py"])

    def comment(self, number, body):
        if not body.startswith(gh_module.AGENT_MARK):
            body = gh_module.AGENT_NOTE + "\n" + body
        self.comments.append(body)

    def find_comment(self, number, marker):
        for c in reversed(self.comments):
            if marker in c:
                return 1
        return None

    prs = ()

    def open_prs(self):
        return list(self.prs)


def expire_waits(led, project="x"):
    """Make every wait's next backoff check due now (mahler#1261)."""
    for item in led.items(project, ["waiting"]):
        key = f"wait:{project}#{item['number']}"
        rec = json.loads(led.get_kv(key) or "{}")
        if rec:
            rec["next_at"] = iso(led.now() - timedelta(seconds=1))
            led.set_kv(key, json.dumps(rec))


class ShipTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.enterContext(mock.patch.object(config, "RUNS_DIR", self.tmp))
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["x"] = {"path": self.tmp, "repo": "x/y"}
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        later = iso(NOW + timedelta(hours=2))
        for name in ("agy-claude", "agy-gemini", "claude"):   # live usage samples,
            self.led.record_usage(name, "5h", 10, later)   # so routing has something
            self.led.record_usage(name, "weekly", 10, later)
        self.led.upsert_item("x", 5, state="verifying", priority=2,
                             title="Wired the exporter",
                             branch="mahler/5-wired-the-exporter",
                             summary="wired the exporter", sorted_at=iso(NOW))
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh = FakeGH()
        avail = mock.patch.object(platforms, "available", return_value=True)
        avail.start()
        self.addCleanup(avail.stop)

    def test_missing_ci_lifecycle_is_bounded_across_restart(self):
        self.led = Ledger(str(Path(self.tmp) / "lifecycle.db"), clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.led.upsert_item("x", 5, state="verifying", title="missing CI", branch="mahler/5-x")
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = []
        self.gh.required_checks = {"tests"}
        now = [NOW]
        self.led.now = lambda: now[0]
        def recover(*args, **kwargs):
            self.gh.head_sha = "recovery-head"
            kwargs["before_push"](self.gh.head_sha, True)
            return self.gh.head_sha
        with mock.patch.object(ship, "_push_empty_commit_for_rerun", side_effect=recover) as push:
            self.ship()
            push.assert_not_called()
            now[0] += timedelta(minutes=11)
            self.ship()
            self.assertEqual(push.call_count, 1)
            self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
            now[0] += timedelta(minutes=11)
            self.ship()
            rec = self.wait_record()
            self.assertEqual(rec["cause"], "ci_missing")
            self.assertIn("CI never started", rec["reason"])
            self.assertIsNone(self.led.lease("x", 5))
            with mock.patch.object(self.ctx, "gh", return_value=self.gh), mock.patch.object(self.ctx, "ping") as ping:
                for minutes in (15, 30, 60):
                    now[0] += timedelta(minutes=minutes)
                    waits.recheck(self.ctx, "x")
                    self.assertEqual(self.wait_record()["since"], rec["since"])
                    self.assertEqual(self.item()["state"], "waiting")
                now[0] += timedelta(hours=self.ctx.policy("x")["wait_escalate_hours"])
                waits.recheck(self.ctx, "x")
                waits.recheck(self.ctx, "x")
                self.assertEqual(ping.call_count, 1)
            self.assertEqual(push.call_count, 1)
            self.assertEqual(self.item()["attempts"], 0)

    def missing_ci_setup(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = []
        self.gh.required_checks = {"tests"}
        self.missing_now = NOW
        self.led.now = lambda: self.missing_now
        self.ship()
        self.missing_now += timedelta(minutes=11)

    def test_missing_ci_wait_conflict_wakes_and_rebuilds_without_recovery(self):
        self.missing_ci_setup()
        waits.hold(self.led, "x", 5, "ci_missing", "CI never started",
                   resume="verifying", wake={"pr": 88, "sha": self.gh.head_sha})
        self.missing_now += timedelta(minutes=16)
        self.gh.mergeable = "CONFLICTING"
        self.gh.merge_state = "DIRTY"
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "_push_empty_commit_for_rerun") as push, \
                mock.patch.object(ship, "_rebuild_on_base", wraps=ship._rebuild_on_base) as rebuild:
            waits.recheck(self.ctx, "x")
            self.assertEqual(self.item()["state"], "verifying")
            self.ship()
            push.assert_not_called()
            rebuild.assert_called_once()
        self.assertEqual((self.item()["state"], self.item()["pr"], self.item()["attempts"]),
                         ("ready", None, 0))
        self.assertFalse(self.led.get_kv("wait:x#5"))

    def test_missing_ci_conflict_skips_recovery_in_dry_run(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = []
        self.gh.mergeable = "CONFLICTING"
        self.ctx.dry_run = True
        self.assertFalse(ship._missing_ci(self.ctx, "x", self.item(), 88,
                                          self.gh.pr_view(88), {"tests"}))
        self.assertFalse(self.led.get_kv("ci-missing:x#5:88"))

    def test_missing_ci_missing_head_preserves_recovery_budget(self):
        self.missing_ci_setup()
        def recover(*args, **kwargs):
            self.gh.head_sha = "recovery-head"
            kwargs["before_push"](self.gh.head_sha, True)
            return self.gh.head_sha
        with mock.patch.object(ship, "_push_empty_commit_for_rerun", side_effect=recover) as push:
            self.ship()
            episode = self.led.get_kv("ci-missing:x#5:88")
            self.gh.head_sha = None
            self.ship()
            self.assertEqual(self.led.get_kv("ci-missing:x#5:88"), episode)
            self.gh.head_sha = "recovery-head"
            self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
            self.ship()
            self.missing_now += timedelta(minutes=11)
            self.ship()
            self.assertEqual(push.call_count, 1)
            self.assertEqual(self.wait_record()["cause"], "ci_missing")

    def test_missing_ci_malformed_rollup_through_real_adapter_never_recovers(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.required_checks = {"tests"}
        self.missing_now = NOW
        self.led.now = lambda: self.missing_now
        valid = self.gh.pr_view(88)
        adapter = gh_module.GH("x/y")
        for fields in ({}, {"statusCheckRollup": None}):
            with self.subTest(fields=fields):
                payload = {k: v for k, v in valid.items() if k != "statusCheckRollup"}
                payload.update(fields)
                with mock.patch.object(adapter, "_gh", return_value=json.dumps(payload)), \
                        mock.patch.object(self.gh, "pr_view", side_effect=adapter.pr_view), \
                        mock.patch.object(ship, "_push_empty_commit_for_rerun") as push:
                    self.ship()
                    self.missing_now += timedelta(minutes=11)
                    self.ship()
                    push.assert_not_called()
                    self.assertFalse(self.led.get_kv("ci-missing:x#5:88"))
                    self.assertTrue(self.led.get_kv("pr-lookup:x#5:88"))
                    self.assertEqual(self.gh.merged, [])

    def test_missing_ci_behind_updates_without_fake_review(self):
        self.missing_ci_setup()
        self.gh.merge_state = "BEHIND"
        def update(path, branch, base, head, authorize, *, before_push=None):
            self.assertTrue(authorize())
            before_push("updated", False)
            self.assertFalse(self.led.get_kv("reviewed-pr:x#5"))
            self.gh.head_sha = "updated"
            return "updated", False
        with mock.patch.object(self.gh, "update_reviewed_branch", create=True, side_effect=update) as update_mock:
            self.ship()
            self.assertEqual(update_mock.call_count, 1)
        self.assertEqual(json.loads(self.led.get_kv("review:x#5"))["verdict"], "required")

    def test_missing_ci_uncertain_push_does_not_repeat_and_external_head_recovers(self):
        self.missing_ci_setup()
        def uncertain(*args, **kwargs):
            self.gh.head_sha = "possibly-ours"
            kwargs["before_push"](self.gh.head_sha, True)
            raise gh_module.GHError("response lost")
        with mock.patch.object(ship, "_push_empty_commit_for_rerun", side_effect=uncertain) as push:
            self.ship()
            self.assertEqual(self.item()["state"], "verifying")
            self.missing_now += timedelta(minutes=11)
            self.ship()
            self.assertEqual(self.wait_record()["cause"], "ci_missing")
            for _ in range(3):
                self.missing_now += timedelta(hours=1)
                with mock.patch.object(self.ctx, "gh", return_value=self.gh):
                    waits.recheck(self.ctx, "x")
                self.ship()
            self.assertEqual(push.call_count, 1)
            self.gh.head_sha = "external"
            self.missing_now += timedelta(hours=6)
            with mock.patch.object(self.ctx, "gh", return_value=self.gh):
                waits.recheck(self.ctx, "x")
            self.ship()
            self.assertEqual(push.call_count, 1)
            self.missing_now += timedelta(minutes=11)
            self.ship()
            self.assertEqual(push.call_count, 2)

    def test_missing_ci_reserved_candidate_survives_lost_response_and_restart(self):
        self.missing_ci_setup()
        def crash(*args, **kwargs):
            kwargs["before_push"]("candidate", True)
            raise gh_module.GHError("response lost before remote observation")
        with mock.patch.object(ship, "_push_empty_commit_for_rerun", side_effect=crash) as push:
            self.ship()
            since = self.wait_record()["since"]
            for head in ("abc123", "candidate", "candidate"):
                self.gh.head_sha = head
                self.missing_now += timedelta(hours=2)
                self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
                with mock.patch.object(self.ctx, "gh", return_value=self.gh):
                    waits.recheck(self.ctx, "x")
                self.ship()
                self.assertEqual(self.item()["state"], "waiting")
                self.assertEqual(self.wait_record()["since"], since)
            self.assertEqual(push.call_count, 1)

    def test_missing_ci_empty_commit_checks_authorization_at_push(self):
        remote = mock.Mock()
        remote._git.side_effect = ["", "head", "tree", "candidate"]
        prepared = mock.Mock()
        with self.assertRaisesRegex(gh_module.GHError, "lease changed"):
            ship._push_empty_commit_for_rerun(remote, "/unused", "topic", "head",
                                             authorize=lambda: False, before_push=prepared)
        prepared.assert_called_once_with("candidate", True)
        remote.push_branch.assert_not_called()

    def test_missing_ci_permission_failure_holds_without_build_or_charge(self):
        self.missing_ci_setup()
        with mock.patch.object(ship, "_push_empty_commit_for_rerun", side_effect=gh_module.GHError("HTTP 403")) as push:
            self.ship()
            self.assertEqual(push.call_count, 1)
        self.assertEqual(self.wait_record()["cause"], "ci_missing")
        self.assertIsNone(self.led.lease("x", 5))
        self.assertEqual(self.item()["attempts"], 0)
        self.assertEqual(self.led.active_runs(), [])

    def rearm_missing_ci(self):
        """Fresh ledger and an unrecovered missing-CI episode past its grace."""
        self.setUp()
        self.missing_ci_setup()

    def test_missing_ci_stale_identity_or_lost_lease_refuses_mutation(self):
        # Valid conditions recover; this fails where no recovery path exists.
        self.rearm_missing_ci()
        with mock.patch.object(ship, "_push_empty_commit_for_rerun") as push:
            self.ship()
            self.assertEqual(push.call_count, 1)
        for changed in ({"headRefOid": "external"}, {"baseRefName": "other"},
                        {"baseRefOid": "advanced"}, {"state": "CLOSED"}):
            self.rearm_missing_ci()
            original = self.gh.pr_view
            with self.subTest(changed=changed), mock.patch.object(ship, "_push_empty_commit_for_rerun") as push:
                with mock.patch.object(self.gh, "pr_view", side_effect=[original(88), {**original(88), **changed}]):
                    self.ship()
                push.assert_not_called()
        self.rearm_missing_ci()
        with mock.patch.object(ship, "_ship_lease", side_effect=[True, True, True, False]), mock.patch.object(ship, "_push_empty_commit_for_rerun") as push:
            self.ship()
            push.assert_not_called()

    def test_missing_ci_controls_and_checks_appearing(self):
        # Valid conditions recover; this fails where no recovery path exists.
        self.rearm_missing_ci()
        with mock.patch.object(ship, "_push_empty_commit_for_rerun") as push:
            self.ship()
            self.assertEqual(push.call_count, 1)
        self.rearm_missing_ci()
        with mock.patch.object(ship, "_push_empty_commit_for_rerun") as push, mock.patch.object(ship, "_review_gate") as gate:
            self.gh.required_checks = set()
            self.ctx._required_checks_cache = {}
            self.ship()
            push.assert_not_called()
            gate.assert_called_once()
        for label, rollup in (("in progress", [{"name": "tests", "status": "IN_PROGRESS"}]), ("malformed", None)):
            self.rearm_missing_ci()
            with self.subTest(label), mock.patch.object(ship, "_push_empty_commit_for_rerun") as push:
                self.gh.rollup = rollup
                self.ship()
                push.assert_not_called()
        self.rearm_missing_ci()
        with mock.patch.object(ship, "_push_empty_commit_for_rerun") as push:
            self.gh.fail_view = {88}
            self.ship()
            push.assert_not_called()
        self.rearm_missing_ci()
        with mock.patch.object(ship, "_push_empty_commit_for_rerun") as push:
            self.ctx.dry_run = True
            self.ship()
            push.assert_not_called()

    def test_missing_ci_checks_after_recovery_resume_required_ci_gate(self):
        self.missing_ci_setup()
        with mock.patch.object(ship, "_push_empty_commit_for_rerun", return_value=self.gh.head_sha) as push:
            self.ship()
            self.gh.rollup = [{"name": "tests", "status": "IN_PROGRESS"}]
            self.ship()
            self.assertFalse(self.led.get_kv("ci-missing:x#5:88"))
            self.assertEqual(self.item()["state"], "verifying")
            self.assertEqual(self.gh.merged, [])
            self.assertEqual(push.call_count, 1)

    def item(self, n=5):
        return self.led.item("x", n)

    def wait_record(self, n=5):
        return json.loads(self.led.get_kv(f"wait:x#{n}"))

    def fresh_usage(self):
        later = iso(self.led.now() + timedelta(hours=2))
        for name in ("agy-claude", "agy-gemini", "claude"):
            self.led.record_usage(name, "5h", 10, later)
            self.led.record_usage(name, "weekly", 10, later)

    def ship(self):
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping") as ping:
            ship.ship(self.ctx, [{"name": "x"}])
        return ping

    def queue_behind_verifying_item(self, ctx=None):
        ctx = ctx or self.ctx
        ctx.holds = []
        with mock.patch.object(platforms, "available", return_value=True):
            tick.schedule(ctx, list(config.enabled_projects(ctx.cfg)))
        scheduler.record_holds(ctx)
        ctx.capacity.flush()

    def prepare_review_stall(self, route, *, soft=False, auth=False):
        now = [NOW]
        self.led.now = lambda: now[0]
        self.cfg["projects"]["x"].update(enabled=True, max_parallel=1, hot_hold=False)
        self.cfg["routing"]["review"] = [route]
        self.led.upsert_item("x", 5, state="verifying", pr=88, labels='["size:m"]')
        self.led.upsert_item("x", 6, state="ready")
        self.led.set_kv("ci:x#5:88", json.dumps({"state": "green", "sha": self.gh.head_sha}))
        reset = iso(NOW + timedelta(hours=6))
        if soft:
            for window in ("5h", "weekly"):
                self.led.record_usage(route, window, 86, reset)
        if auth:
            self.led.record_usage(route, "hold", 100, reset)
            self.led.set_kv(f"hold_reason:{route}", "auth")
        self.queue_behind_verifying_item()
        ship._capacity_wait(self.ctx, "x", self.item(), "review-wait:x#5",
                            self.gh.head_sha, "fixture review capacity wait", "review",
                            ([route], NOW + timedelta(hours=6), NOW + timedelta(hours=6)))
        review_stall.refresh(self.ctx, "x")
        return now

    def prepare_fix_stall(self, trigger):
        now = self.prepare_review_stall("agy-claude", soft=True)
        self.cfg["routing"]["build"] = ["agy-claude"]
        if trigger == "review":
            self.led.set_kv("ci:x#5:88", json.dumps({
                "state": "green", "sha": self.gh.head_sha}))
            self.led.set_kv("review:x#5", json.dumps({
                "sha": self.gh.head_sha, "verdict": "fail", "pr": 88}))
            cycle = f"reviewfix:x#5:88:{self.gh.head_sha}"
        else:
            self.led.set_kv("ci:x#5:88", json.dumps({
                "state": "red", "sha": self.gh.head_sha}))
            cycle = f"red:x#5:88:{self.gh.head_sha}"
        self.led.set_kv("review-wait:x#5", None)
        ship._capacity_wait(self.ctx, "x", self.item(), "reviewfix-status:x#5",
                            cycle, "fixture fix capacity wait", "fix",
                            (["agy-claude"], NOW + timedelta(hours=6),
                             NOW + timedelta(hours=6)))
        review_stall.refresh(self.ctx, "x")
        now[0] += timedelta(hours=2)
        for window in ("5h", "weekly"):
            self.led.record_usage("agy-claude", window, 86,
                                  iso(now[0] + timedelta(hours=6)))
        self.queue_behind_verifying_item()
        review_stall.refresh(self.ctx, "x")
        return now

    def test_project_stall_soft_fallback_runs_only_after_continuous_threshold(self):
        now = self.prepare_review_stall("agy-claude", soft=True)
        with mock.patch.object(self.ctx, "ping") as ping, \
                mock.patch.object(ship, "start", return_value=True) as start:
            now[0] += timedelta(hours=1)
            for window in ("5h", "weekly"):
                self.led.record_usage("agy-claude", window, 86,
                                      iso(now[0] + timedelta(hours=6)))
            self.queue_behind_verifying_item()
            review_stall.refresh(self.ctx, "x")
            ship._start_review_run(self.ctx, "x", self.item(), 88,
                                   self.gh.pr_view(88), self.gh.head_sha)
            start.assert_not_called()
            ping.assert_not_called()

            now[0] += timedelta(hours=1)
            for window in ("5h", "weekly"):
                self.led.record_usage("agy-claude", window, 86,
                                      iso(now[0] + timedelta(hours=6)))
            self.queue_behind_verifying_item()
            review_stall.refresh(self.ctx, "x")
            ship._start_review_run(self.ctx, "x", self.item(), 88,
                                   self.gh.pr_view(88), self.gh.head_sha)
        start.assert_called_once()
        self.assertEqual(start.call_args.args[4], "agy-claude")
        ping.assert_not_called()
        events = self.led.q("SELECT detail FROM events WHERE kind='review_stall_escalation'")
        self.assertEqual(len(events), 1)
        event = json.loads(events[0]["detail"])
        self.assertEqual((event["role"], event["platform"], event["reason"].startswith(
            "project review/fix stall exceeded")), ("review", "agy-claude", True))

    def test_project_stall_notifies_once_after_supported_auth_diagnostic(self):
        now = self.prepare_review_stall("kilo", auth=True)
        now[0] += timedelta(hours=2)
        self.queue_behind_verifying_item()
        review_stall.refresh(self.ctx, "x")
        ping = mock.Mock()
        self.ctx.ping = ping
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            ship._start_review_run(self.ctx, "x", self.item(), 88,
                                   self.gh.pr_view(88), self.gh.head_sha)
        ping.assert_called_once()
        body = ping.call_args.args[1]
        for expected in ("PR #88", "review", "#6", "kilo", "kilo auth login",
                         "Capacity recovery estimate"):
            self.assertIn(expected, body)
        self.assertIn("Project stalled", ping.call_args.args[0])

        restarted = scheduler.Ctx(self.cfg, self.led)
        restarted.ping = ping
        self.queue_behind_verifying_item(restarted)
        with mock.patch.object(restarted, "gh", return_value=self.gh):
            ship._start_review_run(restarted, "x", self.item(), 88,
                                   self.gh.pr_view(88), self.gh.head_sha)
        ping.assert_called_once()

    def test_project_stall_ping_failure_is_reported_and_retried(self):
        now = self.prepare_review_stall("kilo", auth=True)
        now[0] += timedelta(hours=2)
        self.queue_behind_verifying_item()
        review_stall.refresh(self.ctx, "x")
        broken = mock.Mock(side_effect=RuntimeError("notification offline"))
        self.ctx.ping = broken
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            ship._start_review_run(self.ctx, "x", self.item(), 88,
                                   self.gh.pr_view(88), self.gh.head_sha)
        broken.assert_called_once()
        self.assertFalse(review_stall.episode(self.ctx, "x")["pinged"])
        self.assertTrue(any("project-stall notification failed" in line
                            for line in self.ctx.lines))
        recovered = mock.Mock()
        self.ctx.ping = recovered
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            ship._start_review_run(self.ctx, "x", self.item(), 88,
                                   self.gh.pr_view(88), self.gh.head_sha)
        recovered.assert_called_once()

    def test_project_stall_retries_failed_notification_transport(self):
        now = self.prepare_review_stall("kilo", auth=True)
        self.cfg["ntfy"]["topic"] = "test-topic"
        now[0] += timedelta(hours=2)
        self.queue_behind_verifying_item()
        review_stall.refresh(self.ctx, "x")

        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch("urllib.request.urlopen", side_effect=OSError("offline")) as post:
            ship._start_review_run(self.ctx, "x", self.item(), 88,
                                   self.gh.pr_view(88), self.gh.head_sha)
        post.assert_called_once()
        self.assertFalse(review_stall.episode(self.ctx, "x")["pinged"])
        self.assertTrue(any("project-stall notification failed" in line
                            for line in self.ctx.lines))

        restarted = scheduler.Ctx(self.cfg, self.led)
        self.queue_behind_verifying_item(restarted)
        with mock.patch.object(restarted, "gh", return_value=self.gh), \
                mock.patch("urllib.request.urlopen") as post:
            ship._start_review_run(restarted, "x", self.item(), 88,
                                   self.gh.pr_view(88), self.gh.head_sha)
            self.assertTrue(review_stall.episode(restarted, "x")["pinged"])
            ship._start_review_run(restarted, "x", self.item(), 88,
                                   self.gh.pr_view(88), self.gh.head_sha)
        post.assert_called_once()

    def test_project_stall_soft_fallback_covers_review_triggered_fix(self):
        self.prepare_fix_stall("review")
        self.ctx.ping = mock.Mock()
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "start", return_value=True) as start:
            ship._review_triggered_fix(
                self.ctx, "x", self.item(), 88, self.gh.pr_view(88),
                "src/example.py: blocking finding")
        start.assert_called_once()
        self.assertEqual((start.call_args.args[3], start.call_args.args[4]),
                         ("fix", "agy-claude"))
        event = self.led.q(
            "SELECT detail FROM events WHERE kind='review_stall_escalation'")
        self.assertEqual(len(event), 1)
        self.assertEqual(json.loads(event[0]["detail"])["role"], "fix")

    def test_project_stall_soft_fallback_covers_red_ci_fix(self):
        self.prepare_fix_stall("ci")
        self.ctx.ping = mock.Mock()
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "start", return_value=True) as start:
            ship._red_ci(self.ctx, "x", self.item(), 88, self.gh.pr_view(88))
        start.assert_called_once()
        self.assertEqual((start.call_args.args[3], start.call_args.args[4]),
                         ("fix", "agy-claude"))
        event = self.led.q(
            "SELECT detail FROM events WHERE kind='review_stall_escalation'")
        self.assertEqual(len(event), 1)
        self.assertEqual(json.loads(event[0]["detail"])["role"], "fix")

    def ordinary_route_failed_launch(self, call):
        """Ordinary routing finds a platform (no soft-quota escalation) and start() fails."""
        self.ctx.ping = mock.Mock()
        self.fresh_usage()
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "start", return_value=False) as start:
            call()
        start.assert_called_once()
        return [c for c in self.ctx.ping.call_args_list
                if "Project stalled" in c.args[0]]

    def test_failed_ordinary_launch_pings_stall_for_review(self):
        now = self.prepare_review_stall("agy-claude", soft=True)
        now[0] += timedelta(hours=2)
        for window in ("5h", "weekly"):
            self.led.record_usage("agy-claude", window, 86,
                                  iso(now[0] + timedelta(hours=6)))
        self.queue_behind_verifying_item()
        review_stall.refresh(self.ctx, "x")
        ping = self.ordinary_route_failed_launch(lambda: ship._start_review_run(
            self.ctx, "x", self.item(), 88, self.gh.pr_view(88), self.gh.head_sha))
        self.assertEqual(len(ping), 1)

    def test_failed_ordinary_launch_pings_stall_for_review_fix(self):
        self.prepare_fix_stall("review")
        ping = self.ordinary_route_failed_launch(lambda: ship._review_triggered_fix(
            self.ctx, "x", self.item(), 88, self.gh.pr_view(88),
            "src/example.py: blocking finding"))
        self.assertEqual(len(ping), 1)

    def test_failed_ordinary_launch_pings_stall_for_red_ci(self):
        self.prepare_fix_stall("ci")
        ping = self.ordinary_route_failed_launch(lambda: ship._red_ci(
            self.ctx, "x", self.item(), 88, self.gh.pr_view(88)))
        self.assertEqual(len(ping), 1)

    def test_failed_launch_without_due_stall_sends_no_ping(self):
        now = self.prepare_review_stall("agy-claude", soft=True)
        now[0] += timedelta(minutes=5)           # below the stall threshold
        ping = self.ordinary_route_failed_launch(lambda: ship._start_review_run(
            self.ctx, "x", self.item(), 88, self.gh.pr_view(88), self.gh.head_sha))
        self.assertEqual(ping, [])

    def test_ci_blocker_holds_without_timeout_then_resumes(self):
        self.led.upsert_item("x", 5, pr=88)
        self.led.upsert_item("x", 289, state="ready")
        self.led.set_kv("ci_blocker:x", json.dumps({"number": 289}))
        self.gh.rollup = [{"state": "FAILURE"}]
        with mock.patch.object(ship, "_red_ci") as red, mock.patch.object(ship, "_ci_rerun", return_value=False) as rerun:
            self.ship()
            self.led.clock = lambda: NOW + timedelta(days=2)
            self.ship()
            red.assert_not_called()
            rerun.assert_not_called()
            self.assertEqual(self.item()["state"], "verifying")
            self.led.set_state("x", 289, "shipped")
            self.ship()
            red.assert_called_once()
            self.assertIsNone(self.led.get_kv("ci_blocker:x"))

    def two_red_prs(self):
        self.led.upsert_item("x", 5, pr=88)
        self.led.upsert_item("x", 6, state="verifying", pr=89, branch="mahler/6-y")
        self.gh.required_checks = {"checks"}
        self.gh.rollup = [{"name": "checks", "status": "COMPLETED", "conclusion": "FAILURE"}]
        self.gh.issues = []
        self.gh.create_issue = lambda title, body="", labels=(): (
            self.gh.issues.append((title, labels)) or "https://github.com/x/y/issues/300")

    def test_ci_blocker_detected_from_duplicate_pr_failures(self):
        self.two_red_prs()
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
        red.assert_not_called()
        blocker = json.loads(self.led.get_kv("ci_blocker:x"))
        self.assertEqual((blocker["check"], blocker["number"]), ("checks", 300))
        self.assertEqual(len(self.gh.issues), 1)
        self.assertEqual(self.item()["attempts"], 0)
        self.assertEqual(self.item()["state"], "verifying")

    def test_ci_blocker_issue_includes_scope_label(self):
        self.cfg["projects"]["x"].update(scope="label", scope_label="mahler")
        self.two_red_prs()
        with mock.patch.object(ship, "_red_ci"):
            self.ship()
        self.assertEqual(len(self.gh.issues), 1)
        self.assertIn("mahler", self.gh.issues[0][1])

    def test_ci_blocker_issue_keeps_scope_label_when_label_create_fails(self):
        self.cfg["projects"]["x"].update(scope="label", scope_label="mahler")
        self.two_red_prs()
        calls = []

        def create(title, body="", labels=()):
            calls.append(tuple(labels))
            if len(calls) == 1:
                raise ship.GHError("unknown label")
            return "https://github.com/x/y/issues/300"
        self.gh.create_issue = create
        with mock.patch.object(ship, "_red_ci"):
            self.ship()
        self.assertEqual(calls[-1], ("mahler",))

    def test_pr_only_shared_failure_hold_clears_when_base_green(self):
        self.two_red_prs()
        self.gh.base_checks = lambda branch: [
            {"name": "checks", "status": "COMPLETED", "conclusion": "SUCCESS"}]
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
            self.assertIsNotNone(self.led.get_kv("ci_blocker:x"))
            self.ship()
        self.assertIsNone(self.led.get_kv("ci_blocker:x"))
        red.assert_called()

    def assert_stale_red_pr_with_green_base_gets_branch_update(self, merge_state):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.required_checks = {"checks"}
        self.gh.rollup = [{"name": "checks", "status": "COMPLETED", "conclusion": "FAILURE"}]
        self.gh.merge_state = merge_state
        self.gh.base_checks = lambda branch: [
            {"name": "checks", "status": "COMPLETED", "conclusion": "SUCCESS"}]
        with mock.patch.object(self.gh, "base_in_head", return_value=False), \
                mock.patch.object(self.gh, "update_reviewed_branch", create=True,
                               return_value=("updated", False)) as update, \
                mock.patch.object(ship, "_red_ci") as red:
            self.ship()
        update.assert_called_once()
        red.assert_not_called()
        self.assertEqual(self.item()["attempts"], 0)

    def test_stale_red_pr_behind_green_base_gets_branch_update(self):
        self.assert_stale_red_pr_with_green_base_gets_branch_update("BEHIND")

    def test_stale_red_pr_blocked_by_red_check_gets_branch_update(self):
        self.assert_stale_red_pr_with_green_base_gets_branch_update("BLOCKED")

    def test_stale_red_pr_unstable_by_red_check_gets_branch_update(self):
        self.assert_stale_red_pr_with_green_base_gets_branch_update("UNSTABLE")

    def test_up_to_date_blocked_red_pr_reruns_ci_instead_of_noop_update(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.required_checks = {"checks"}
        self.gh.rollup = [
            {"name": "checks", "status": "COMPLETED", "conclusion": "FAILURE"}]
        self.gh.merge_state = "BLOCKED"
        self.gh.base_checks = lambda branch: [
            {"name": "checks", "status": "COMPLETED", "conclusion": "SUCCESS"}]
        self.gh.ci_retry_runs = mock.Mock(return_value=[{"id": 10, "attempt": 1}])
        self.gh.rerun_failed_jobs = mock.Mock()
        with mock.patch.object(self.gh, "base_in_head", return_value=True) as ancestry, \
                mock.patch.object(self.gh, "update_reviewed_branch", create=True,
                                  return_value=(self.gh.head_sha, True)) as update:
            self.ship()
        ancestry.assert_called_once_with(self.tmp, "main", self.gh.head_sha)
        update.assert_not_called()
        self.gh.ci_retry_runs.assert_called_once_with(self.gh.head_sha, "main")
        self.gh.rerun_failed_jobs.assert_called_once_with(10)

    def test_red_pr_behind_red_base_is_not_updated(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.required_checks = {"checks"}
        self.gh.rollup = [{"name": "checks", "status": "COMPLETED", "conclusion": "FAILURE"}]
        self.gh.merge_state = "BEHIND"
        self.gh.base_checks = lambda branch: [
            {"name": "checks", "status": "COMPLETED", "conclusion": "FAILURE"}]
        with mock.patch.object(self.gh, "update_reviewed_branch", create=True) as update:
            self.ship()
        update.assert_not_called()

    def test_bot_pr_merge_resumes_without_new_blocker(self):
        self.two_red_prs()
        self.gh.prs = [{"number": 292, "isDraft": False, "author": {"login": "dependabot[bot]"},
                        "title": "Fix checks failure"}]
        calls = []
        real = self.gh.pr_view
        def view(number):
            v = real(number)
            if number == 292:
                v = {**v, "statusCheckRollup": [], "state": calls and "MERGED" or "OPEN"}
            return v
        self.gh.pr_view = view
        self.ship()
        self.assertEqual(json.loads(self.led.get_kv("ci_blocker:x"))["bot_pr"], 292)
        calls.append(1)
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
        self.assertIsNone(self.led.get_kv("ci_blocker:x"))
        self.assertEqual(self.gh.issues, [])
        self.assertEqual(red.call_count, 2)

    def test_bot_pr_closed_without_merge_keeps_hold(self):
        self.two_red_prs()
        self.gh.prs = [{"number": 292, "isDraft": False, "author": {"login": "dependabot[bot]"},
                        "title": "Fix checks failure"}]
        calls = []
        real = self.gh.pr_view
        def view(number):
            v = real(number)
            if number == 292:
                v = {**v, "statusCheckRollup": [],
                     "state": calls and "CLOSED" or "OPEN",
                     "mergeCommit": None}
            return v
        self.gh.pr_view = view
        self.ship()
        self.assertEqual(json.loads(self.led.get_kv("ci_blocker:x"))["bot_pr"], 292)
        calls.append(1)
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
        self.assertIsNotNone(self.led.get_kv("ci_blocker:x"))
        red.assert_not_called()

    def test_unrelated_bot_pr_is_not_adopted_over_broken_dependency(self):
        self.two_red_prs()
        self.gh.prs = [
            {"number": 291, "isDraft": False, "author": {"login": "dependabot[bot]"}, "title": "Bump unrelated package"},
            {"number": 292, "isDraft": False, "author": {"login": "dependabot[bot]"}, "title": "Bump next to fixed release"},
        ]
        real = self.gh.pr_view
        def view(number):
            v = real(number)
            if number in (291, 292):
                return {**v, "state": "OPEN", "statusCheckRollup": [{"name": "checks", "status": "COMPLETED", "conclusion": "SUCCESS"}]}
            return v
        self.gh.pr_view = view
        self.ship()
        blocker = json.loads(self.led.get_kv("ci_blocker:x"))
        self.assertNotEqual(blocker.get("bot_pr"), 291)

    def test_relevant_bot_pr_adopted_over_lower_numbered_unrelated_bot_pr(self):
        self.two_red_prs()
        self.gh.prs = [
            {"number": 291, "isDraft": False, "author": {"login": "dependabot[bot]"}, "title": "Bump unrelated package"},
            {"number": 292, "isDraft": False, "author": {"login": "dependabot[bot]"}, "title": "Fix checks failure in dependency"},
        ]
        real = self.gh.pr_view
        def view(number):
            v = real(number)
            if number in (291, 292):
                return {**v, "state": "OPEN", "statusCheckRollup": [{"name": "checks", "status": "COMPLETED", "conclusion": "SUCCESS"}]}
            return v
        self.gh.pr_view = view
        self.ship()
        blocker = json.loads(self.led.get_kv("ci_blocker:x"))
        self.assertNotEqual(blocker.get("bot_pr"), 291)
        self.assertEqual(blocker.get("bot_pr"), 292)

    def test_single_unrelated_bot_pr_is_not_adopted(self):
        self.two_red_prs()
        self.gh.prs = [
            {"number": 291, "isDraft": False, "author": {"login": "dependabot[bot]"},
             "title": "Bump unrelated package"},
        ]
        real = self.gh.pr_view
        def view(number):
            v = real(number)
            if number == 291:
                return {**v, "state": "OPEN",
                        "statusCheckRollup": [{"name": "checks", "status": "COMPLETED",
                                               "conclusion": "SUCCESS"}]}
            return v
        self.gh.pr_view = view
        self.ship()
        blocker = json.loads(self.led.get_kv("ci_blocker:x"))
        self.assertNotEqual(blocker.get("bot_pr"), 291)
        self.assertEqual(blocker.get("number"), 300)
        self.assertEqual(len(self.gh.issues), 1)

    def test_bot_pr_relevance_matches_check_as_a_whole_word(self):
        renovate = {"title": "Update dependency unrelated-lib to latest"}
        self.assertFalse(ship._bot_pr_relevant("test", renovate, {}))
        self.assertTrue(ship._bot_pr_relevant("test", {"title": "Fix test failure"}, {}))
        self.assertTrue(ship._bot_pr_relevant("test", {"title": "Unrelated change"},
                                               {"headRefName": "fix-test-job"}))
        self.assertTrue(ship._bot_pr_relevant("test", {"title": "Unrelated change"},
                                               {"body": "Fixes the test job"}))
        self.assertTrue(ship._bot_pr_relevant("checks", {"title": "Fix checks failure"}, {}))

    def test_pending_base_does_not_release_hold(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.required_checks = {"checks"}
        self.gh.rollup = [{"name": "checks", "status": "COMPLETED", "conclusion": "FAILURE"}]
        self.gh.create_issue = lambda title, body="", labels=(): "https://github.com/x/y/issues/300"
        self.gh.base_checks = lambda branch: [
            {"name": "checks", "status": "COMPLETED", "conclusion": "FAILURE"}]
        self.ship()
        self.assertIsNotNone(self.led.get_kv("ci_blocker:x"))
        self.gh.base_checks = lambda branch: [
            {"name": "checks", "status": "IN_PROGRESS", "conclusion": ""}]
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
        red.assert_not_called()
        self.assertIsNotNone(self.led.get_kv("ci_blocker:x"))

    def test_existing_local_fix_item_is_adopted(self):
        self.two_red_prs()
        self.led.upsert_item("x", 42, state="ready", title="Fix checks audit failure")
        self.ship()
        self.assertEqual(json.loads(self.led.get_kv("ci_blocker:x"))["number"], 42)
        self.assertEqual(self.gh.issues, [])

    def test_existing_ready_item_without_check_name_in_title_is_adopted(self):
        self.two_red_prs()
        self.led.upsert_item("x", 42, state="ready", title="Upgrade Next.js to 16.4.1")
        self.ship()
        self.assertEqual(json.loads(self.led.get_kv("ci_blocker:x"))["number"], 42)
        self.assertEqual(self.gh.issues, [])

    def test_open_item_with_failing_linked_pr_is_not_adopted(self):
        self.two_red_prs()
        self.led.upsert_item("x", 42, state="ready", pr=95, title="Upgrade Next.js to 16.4.1")
        self.ship()
        # Item 42's linked PR fails checks, so it is not adopted; tracker issue 300 is created
        self.assertEqual(json.loads(self.led.get_kv("ci_blocker:x"))["number"], 300)
        self.assertEqual(len(self.gh.issues), 1)

    def test_open_item_with_passing_linked_pr_is_adopted(self):
        self.two_red_prs()
        self.led.upsert_item("x", 42, state="ready", pr=95, title="Upgrade Next.js to 16.4.1")
        real_view = self.gh.pr_view
        self.gh.pr_view = lambda n: (
            {**real_view(n), "statusCheckRollup": [{"name": "checks", "status": "COMPLETED", "conclusion": "SUCCESS"}]}
            if n == 95 else real_view(n)
        )
        self.ship()
        self.assertEqual(json.loads(self.led.get_kv("ci_blocker:x"))["number"], 42)
        self.assertEqual(self.gh.issues, [])

    def test_ci_blocker_detected_from_base_branch_failure(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.required_checks = {"checks"}
        self.gh.base_checks = lambda branch: [
            {"name": "checks", "status": "COMPLETED", "conclusion": "FAILURE"}]
        self.gh.prs = [{"number": 292, "isDraft": False, "author": {"login": "dependabot[bot]"},
                        "title": "Fix checks failure"}]
        self.ship()
        blocker = json.loads(self.led.get_kv("ci_blocker:x"))
        self.assertEqual((blocker["check"], blocker["bot_pr"], blocker["number"]),
                         ("checks", 292, None))

    def test_ci_blocker_hold_prevents_attempt_burn_and_parks(self):
        self.two_red_prs()
        for _ in range(4):
            self.ship()
            self.led.clock = lambda t=self.led.now(): t + timedelta(days=1)
        for n in (5, 6):
            self.assertEqual(self.item(n)["attempts"], 0)
            self.assertEqual(self.item(n)["state"], "verifying")

    def test_ci_blocker_auto_resumes_on_green_base(self):
        self.two_red_prs()
        self.gh.base_checks = lambda branch: [
            {"name": "checks", "status": "COMPLETED", "conclusion": "FAILURE"}]
        self.ship()
        self.assertIsNotNone(self.led.get_kv("ci_blocker:x"))
        self.gh.base_checks = lambda branch: [
            {"name": "checks", "status": "COMPLETED", "conclusion": "SUCCESS"}]
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
        self.assertIsNone(self.led.get_kv("ci_blocker:x"))
        red.assert_called()

    def test_ci_blocker_does_not_hold_for_non_required_failure(self):
        self.led.upsert_item("x", 5, pr=88)
        self.led.upsert_item("x", 289, state="ready")
        self.led.set_kv("ci_blocker:x", json.dumps({"number": 289}))
        self.gh.required_checks = {"checks"}
        self.gh.rollup = [
            {"name": "checks", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"context": "Vercel", "state": "FAILURE"},
        ]

        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()

        red.assert_not_called()
        self.assertEqual(self.gh.merged, [88])
        self.assertEqual(self.item()["state"], "shipped")
        ci_info = json.loads(self.led.get_kv("ci:x#5:88"))
        self.assertEqual(ci_info["state"], "green")
        self.assertEqual(ci_info["non_required_failures"], ["Vercel"])

    def test_named_dependency_holds_fix_without_project_hold(self):
        self.led.upsert_item("x", 5, pr=88, depends="[289]")
        self.led.upsert_item("x", 289, state="ready")
        self.led.set_kv("blocked-deps:x#5", "[289]")
        self.gh.rollup = [{"state": "FAILURE"}]
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
            red.assert_not_called()
            self.led.set_state("x", 289, "done")
            self.ship()
            red.assert_called_once()

    def test_shipped_dependency_releases_hold_without_go(self):
        self.led.upsert_item("x", 5, pr=88, depends="[289]")
        self.led.upsert_item("x", 289, state="shipped")
        self.led.set_kv("blocked-deps:x#5", "[289]")
        self.gh.rollup = [{"state": "FAILURE"}]
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
            red.assert_called_once()
        self.assertEqual(self.item()["state"], "verifying")

    def test_blocker_itself_can_run_ci_fix(self):
        self.led.upsert_item("x", 5, pr=88)
        self.led.set_kv("ci_blocker:x", '{"number": 5}')
        self.gh.rollup = [{"state": "FAILURE"}]
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
            red.assert_called_once()

    def test_legacy_rerun_parking_is_swept_once(self):
        self.led.upsert_item("x", 5, pr=88, state="needs_you",
            question="PR #88: waiting for failed-job rerun attempt after 60 min")
        key = "ci-rerun:x#5:88:abc123"
        self.led.set_kv(key, json.dumps({"runs": [], "since": iso(NOW)}))
        with mock.patch.object(ship, "_ship_item") as watch:
            self.ship()
        self.assertEqual(self.item()["state"], "verifying")
        self.assertFalse(self.item()["question"])
        self.assertTrue(json.loads(self.led.get_kv(key))["unavailable"])
        self.assertTrue(json.loads(self.led.get_kv(key))["done"])
        watch.assert_called_once()

    def resume_builder(self):
        self.led.upsert_item("x", 5, pr=88, branch="mahler/5-x", labels='["size:m"]')
        return self.led.create_run(project="x", number=5, role="build", platform="claude",
            status="ended", outcome="DONE", epoch=1, branch="mahler/5-x", session_id="saved-123")

    def test_resume_all_fix_triggers_keep_current_feedback(self):
        source = self.resume_builder()
        for trigger in ("ci", "review", "conflict"):
            with self.subTest(trigger=trigger), mock.patch.object(ship, "start", return_value=True) as start, \
                    mock.patch.object(self.ctx, "ping"), mock.patch.object(ship, "_repeat_finding", return_value=None):
                view = self.gh.pr_view(88)
                view["headRefOid"] = trigger
                if trigger == "ci":
                    ship._red_ci(self.ctx, "x", self.item(), 88, view)
                else:
                    ship._review_triggered_fix(self.ctx, "x", self.item(), 88, view,
                        "current blocking feedback", base_conflict=trigger == "conflict")
                self.assertEqual(start.call_args.args[2]["branch"], "mahler/5-x")
                self.assertEqual(start.call_args.args[4], "claude")
                self.assertEqual(start.call_args.kwargs["resume_from"], source)
                if trigger != "ci":
                    self.assertIn("current blocking feedback", start.call_args.kwargs["context"])

    def test_ci_launch_rejection_falls_back_once(self):
        self.check_resume_fallback("ci", detached=False)

    def test_review_launch_rejection_falls_back_once(self):
        self.check_resume_fallback("review", detached=False)

    def test_conflict_launch_rejection_falls_back_once(self):
        self.check_resume_fallback("conflict", detached=False)

    def test_ci_detached_rejection_falls_back_once(self):
        self.check_resume_fallback("ci", detached=True)

    def test_review_detached_rejection_falls_back_once(self):
        self.check_resume_fallback("review", detached=True)

    def test_conflict_detached_rejection_falls_back_once(self):
        self.check_resume_fallback("conflict", detached=True)

    def check_resume_fallback(self, trigger, detached):
        source = self.resume_builder()
        self.led.claim("x", 5, CONDUCTOR, "auto", 60, capacity=False)
        view = self.gh.pr_view(88)
        prep = {"worktree": self.tmp, "run_dir": self.tmp, "branch": "mahler/5-x",
                "base_ref": "origin/mahler/5-x"}
        meta = {"pid": 123, "worktree": self.tmp, "branch": "mahler/5-x",
                "log_path": os.path.join(self.tmp, "agent.log"),
                "status_path": os.path.join(self.tmp, "exit")}

        def trigger_fix():
            if trigger == "ci":
                ship._red_ci(self.ctx, "x", self.item(), 88, view)
            else:
                ship._review_triggered_fix(self.ctx, "x", self.item(), 88, view,
                    "current blocking feedback", base_conflict=trigger == "conflict")

        def launch(*args, **kwargs):
            if "resume_from" in kwargs and not detached:
                raise runner.ResumeUnsupported("source session storage is inaccessible")
            return meta

        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"), \
                mock.patch.object(ship, "_repeat_finding", return_value=None), \
                mock.patch.object(runner, "prepare", return_value=prep), \
                mock.patch("mahler.tick.prompt.build", return_value="current full prompt"), \
                mock.patch.object(runner, "launch", side_effect=launch) as launched, \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch("mahler.launch_health.failed") as failed, \
                mock.patch("mahler.launch_health.succeeded"):
            trigger_fix()
            rejected = self.led.last_run("x", 5, roles=("fix",))
            self.assertEqual(launched.call_args.kwargs, {"resume_from": source})
            if detached:
                with open(meta["log_path"], "w") as stream:
                    stream.write("Error: session saved-123 expired\n")
                with open(meta["status_path"], "w") as stream:
                    stream.write("1")
                finalize.finalize(self.ctx, rejected)
                finalize.finalize(self.ctx, rejected)
            self.assertEqual(self.led.run(rejected["id"])["stop_reason"], "resume_rejected")
            self.assertEqual(self.led.lease("x", 5)["holder"], CONDUCTOR)
            self.assertEqual(ship._review_route(self.ctx, "x", self.item(), "abc123")[2], {"claude"})
            failed.assert_not_called()

            # Reopen persisted state, so fallback does not depend on process memory.
            persisted = os.path.join(self.tmp, "restart.db")
            with sqlite3.connect(persisted) as connection:
                self.led.con.backup(connection)
            connection.close()
            restarted = Ledger(persisted, clock=lambda: NOW + timedelta(seconds=1))
            self.addCleanup(restarted.close)
            self.led = restarted
            self.ctx.led = restarted
            # The normal route is free to pick a different platform.
            with mock.patch.object(router, "pick_for_project", return_value=("agy-gemini", [])):
                trigger_fix()
            self.assertEqual(launched.call_count, 2)
            self.assertEqual(launched.call_args.kwargs, {})
            self.assertEqual(launched.call_args.args[4], "agy-gemini")
            self.assertEqual(launched.call_args.args[2]["branch"], "mahler/5-x")
            expected = 0 if trigger == "conflict" else 1
            self.assertEqual((self.item()["attempts"], self.item()["esc_fails"]),
                             (expected, expected))
            # Ordinary shipping ticks cannot launch another fix while it is active.
            self.ship()
            self.ship()
            self.assertEqual(launched.call_count, 2)
            fresh = self.led.last_run("x", 5, roles=("fix",))
            self.led.update_run(fresh["id"], status="ended", outcome="DONE")
            self.cfg["platforms"]["gemini-peer"] = {
                **self.cfg["platforms"]["agy-gemini"], "slot": "agy-gemini"}
            pin, size, exclude = ship._review_route(self.ctx, "x", self.item(), "next")
            for candidate in ("agy-gemini", "gemini-peer"):
                chosen, _ = router.pick(self.cfg, self.led, "review", candidate,
                                        size=size, exclude=exclude)
                self.assertIsNone(chosen)

    def test_successful_resumed_fixer_is_source_and_review_excludes_its_slot(self):
        self.resume_builder()
        fixer = self.led.create_run(project="x", number=5, role="fix", platform="claude",
            status="ended", outcome="DONE", epoch=2, branch="mahler/5-x", session_id="continued")
        self.led.create_run(project="x", number=5, role="review", platform="agy-gemini",
            status="ended", outcome="REVIEW-FAIL", epoch=3, branch="mahler/5-x", session_id="review")
        source = ship._resume_source(self.ctx, "x", self.item(), "mahler/5-x", "new", (), "m", 0)
        self.assertEqual(source["id"], fixer)
        self.cfg["platforms"]["claude-peer"] = {**self.cfg["platforms"]["claude"], "slot": "claude"}
        _, size, exclude = ship._review_route(self.ctx, "x", self.item(), "new")
        for candidate in ("claude", "claude-peer"):
            self.assertIsNone(router.pick(self.cfg, self.led, "review", candidate,
                                         size=size, exclude=exclude)[0])

    def test_resume_source_gates_and_branch_identity(self):
        source = self.resume_builder()
        pol = self.ctx.policy("x")
        for gate in ("missing", "cline", "quota", "tier", "busy", "account", "pin", "branch", "reserved", "size", "disabled",
                     "gh-read"):
            with self.subTest(gate=gate):
                cfg = copy.deepcopy(self.cfg)
                item = dict(self.item())
                busy, tier = set(), 0
                if gate == "size":
                    cfg["platforms"]["claude"]["max_size"] = "s"
                if gate == "disabled":
                    cfg["platforms"]["claude"]["enabled"] = False
                if gate == "missing":
                    self.led.update_run(source, session_id=None)
                if gate == "cline":
                    cfg["platforms"]["claude"]["kind"] = "cline"
                if gate == "quota":
                    self.led.record_usage("claude", router.HOLD, 100, iso(NOW + timedelta(hours=1)))
                if gate == "tier":
                    tier = 100
                if gate == "busy":
                    busy = {"claude"}
                if gate == "account":
                    cfg["platforms"]["claude"]["account"] = "other"
                if gate == "pin":
                    item["pin"] = "agy-gemini"
                if gate == "gh-read":
                    item["labels"] = '["size:m", "needs:gh-read"]'
                if gate == "reserved":
                    self.led.set_kv("cycle:resume", "reserved")
                with mock.patch.object(self.ctx, "cfg", cfg):
                    self.assertIsNone(ship._resume_source(self.ctx, "x", item,
                        "different" if gate == "branch" else "mahler/5-x", "cycle", busy, "m", tier))
                self.led.update_run(source, session_id="saved-123")
                self.led.set_kv("cycle:resume", None)
                self.led.clear_usage("claude", [router.HOLD])

    def test_rejected_resume_does_not_reset_cycle_or_review_identity(self):
        source = self.resume_builder()
        key = "red:x#5:88:abc123"
        self.led.set_kv(key, iso(NOW - timedelta(seconds=1)))
        self.led.set_kv(key + ":charged", "1")
        self.led.set_kv(key + ":resume", "reserved")
        self.led.create_run(project="x", number=5, role="fix", platform="agy-gemini",
            status="ended", outcome="exit 1", stop_reason="resume_rejected", epoch=2,
            branch="mahler/5-x")
        ship._clear_charged_if_fix_completed(self.led, "x", 5, key)
        self.assertEqual(self.led.get_kv(key + ":charged"), "1")
        self.assertIsNone(ship._resume_source(self.ctx, "x", self.item(), "mahler/5-x", key, (), "m", 0))
        self.assertEqual(ship._review_route(self.ctx, "x", self.item(), "abc123")[2], {"claude"})

    def test_capture_after_acceptable_ci_before_review_even_low_risk(self):
        self.led.upsert_item("x", 5, pr=88, labels='["type:chore", "size:s"]')
        for rollup, expected in [([{"state": "SUCCESS"}], ["capture", "review"]),
                                 ([], ["capture", "review"]),
                                 ([{"state": "PENDING"}], []),
                                 ([{"state": "FAILURE"}], [])]:
            with self.subTest(rollup=rollup):
                self.gh.rollup = rollup
                calls = []
                with mock.patch.object(ship.screenshots, "capture", side_effect=lambda *a: calls.append("capture")), \
                        mock.patch.object(ship, "_review_gate", side_effect=lambda *a: calls.append("review")), \
                        mock.patch.object(ship, "_red_ci"):
                    self.ship()
                self.assertEqual(calls, expected)

    def test_capture_failure_still_reaches_review(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.head_sha = "a" * 40
        self.cfg["projects"]["x"].update(
            screenshot="capture", screenshot_environment="Preview")
        self.gh.screenshot_preview = mock.Mock(side_effect=RuntimeError("signed-secret"))
        with mock.patch.object(ship, "_review_gate") as review:
            self.ship()
        review.assert_called_once()
        result = json.loads(self.led.get_kv(f"screenshot:x:88:{self.gh.head_sha}"))
        self.assertEqual(result["state"], "unavailable")
        self.assertNotIn("signed-secret", json.dumps(result))

    def test_delivery_runs_between_capture_and_review_and_never_blocks(self):
        self.led.upsert_item("x", 5, pr=88)
        calls = []
        with mock.patch.object(ship.screenshots, "capture", side_effect=lambda *a: calls.append("capture")), \
                mock.patch.object(ship.screenshot_delivery, "deliver", side_effect=lambda *a: calls.append("deliver")), \
                mock.patch.object(ship, "_review_gate", side_effect=lambda *a: calls.append("review")):
            self.ship()
        self.assertEqual(calls, ["capture", "deliver", "review"])

    def test_delivery_records_final_head_beside_merge_sha(self):
        self.led.upsert_item("x", 5, pr=88)
        self.led.set_kv(f"screenshot:x:88:{self.gh.head_sha}", json.dumps(
            {"sha": self.gh.head_sha, "pr": 88, "state": "success", "reason": "captured"}))
        self.gh.view_state = "MERGED"
        self.ship()
        final = json.loads(self.led.get_kv("screenshot-final:x#5"))
        self.assertEqual((final["head"], final["merge_sha"]),
                         (self.gh.head_sha, "4c1f0abfeed5"))

    # ---------- opening the PR ----------

    def test_pushes_the_branch_and_opens_the_pr(self):
        self.led.upsert_item("x", 5, branch="mahler/snapshot/5-run7")
        ping = self.ship()
        self.assertEqual(self.gh.pushed, [("mahler/5-wired-the-exporter",
                                           "mahler/snapshot/5-run7")])
        head, base, title, body = self.gh.created[0]
        self.assertEqual((head, base, title),
                         ("mahler/5-wired-the-exporter", "main", "Wired the exporter"))
        self.assertTrue(body.startswith("<!-- mahler:agent -->"))
        self.assertIn("Fixes #5", body)
        self.assertIn("wired the exporter", body)
        self.assertIn("## Needs a human to check", body)
        self.assertIn("- the new ping arrives", body)
        item = self.item()
        self.assertEqual((item["pr"], item["state"]), (88, "verifying"))
        self.assertEqual(item["branch"], "mahler/5-wired-the-exporter")
        self.assertEqual(self.gh.merged, [])           # CI is watched from the next tick
        ping.assert_not_called()

    def test_new_pr_contains_durable_normalized_manual_steps(self):
        steps = "1. Open https://example.com and tap Save."
        self.led.upsert_item("x", 5, manual_steps=steps)
        self.ship()
        body = self.gh.created[0][3]
        self.assertEqual(body.count("## Manual steps for the owner"), 1)
        self.assertIn("## Manual steps for the owner\n" + steps, body)
        self.assertIn("## Needs a human to check", body)
        self.assertEqual(self.item()["manual_steps"], steps)

    def test_pr_open_resets_pre_pr_failures_once(self):
        self.led.upsert_item("x", 5, attempts=3, esc_fails=2, esc_tier=2)
        self.ship()
        self.assertEqual((self.item()["attempts"], self.item()["esc_fails"],
                          self.item()["esc_tier"]), (0, 0, 2))
        self.test_review_fail_verdict_starts_a_fix_round_with_findings()

    def test_review_excludes_all_pr_authors(self):
        self.led.upsert_item("x", 5, pr=88, labels='["size:m"]')
        self.led.create_run(project="x", number=5, role="build", platform="agy-claude",
                            epoch=1, status="ended", outcome="DONE")
        self.led.event("pr_opened", "x", 5, {"pr": 88})
        self.led.create_run(project="x", number=5, role="fix", platform="claude",
                            epoch=2, status="ended", outcome="DONE", started_at=iso(NOW))
        self.cfg["routing"]["review"] = ["agy-claude", "claude", "agy-gemini"]
        calls = []
        self.patch_review_start(calls)
        self.ship()
        self.assertEqual(calls[0][1], "agy-gemini")

    def test_risk_preference_does_not_approve_gated_reviewer(self):
        self.cfg["platforms"]["claude"]["approval"] = True
        self.led.upsert_item("x", 5, pr=88, title="Fix credentials handling", labels='["size:m"]')
        calls = []
        self.patch_review_start(calls)
        self.ship()
        self.assertEqual(calls, [])
        self.assertEqual(self.item()["state"], "verifying")

    def test_same_head_running_or_unaccounted_fix_cannot_duplicate(self):
        self.same_head_setup()
        self.ship()
        fix = self.led.last_run("x", 5, roles=("fix",))
        self.assertEqual(len(self.same_head_calls), 1)
        self.ship()
        self.assertEqual(len(self.same_head_calls), 1)
        self.led.update_run(fix["id"], status="ended", outcome=None)
        self.ship()
        self.assertEqual(len(self.same_head_calls), 1)
        self.led.update_run(fix["id"], outcome="failed")
        self.ship()
        self.assertEqual(len(self.same_head_calls), 2)
        self.assertEqual(self.item()["attempts"], 2)
        context = self.same_head_calls[-1][2]["context"]
        self.assertIn("left no new commit", context)
        self.assertIn("commit locally", context)
        self.assertNotIn("git push", context)
        self.ship()
        self.assertEqual(len(self.same_head_calls), 2)
        self.assertEqual(self.item()["attempts"], 2)

    def test_shipping_ignores_failing_non_required_checks_and_merges(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.required_checks = {"checks"}
        self.gh.rollup = [
            {"name": "checks", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "Vercel", "status": "COMPLETED", "conclusion": "FAILURE"},
        ]
        with mock.patch.object(ship, "_red_ci") as mock_red:
            self.ship()
            mock_red.assert_not_called()
        self.assertEqual(self.gh.merged, [88])
        self.assertEqual(self.item()["state"], "shipped")
        ci_raw = self.led.get_kv("ci:x#5:88")
        self.assertIsNotNone(ci_raw)
        ci_info = json.loads(ci_raw)
        self.assertEqual(ci_info.get("state"), "green")
        self.assertIn("Vercel", ci_info.get("non_required_failures", []))

    def test_required_check_discovery_failure_defers_without_charging_then_retries(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [
            {"name": "checks", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "Vercel", "status": "COMPLETED", "conclusion": "FAILURE"},
        ]
        discovery = mock.Mock(side_effect=[
            gh_module.GHError("temporary GitHub outage"),
            {"checks"},
        ])
        self.gh.required_status_checks = discovery

        with mock.patch.object(ship, "_red_ci") as mock_red:
            self.ship()
            mock_red.assert_not_called()
            self.assertEqual(self.gh.merged, [])
            self.assertEqual(self.item()["attempts"], 0)
            pending = json.loads(self.led.get_kv("pr-lookup:x#5:88"))
            self.assertEqual(pending["state"], "pending")
            self.assertIn("required check discovery failed", " ".join(self.ctx.lines).lower())

            self.ship()
            mock_red.assert_not_called()

        self.assertEqual(discovery.call_count, 2)
        self.assertEqual(self.gh.merged, [88])
        self.assertEqual(self.item()["state"], "shipped")
        self.assertEqual(self.item()["attempts"], 0)

    def test_repeated_required_check_discovery_failures_timeout(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.required_status_checks = mock.Mock(
            side_effect=gh_module.GHError("temporary GitHub outage"))

        self.ship()
        self.assertEqual(self.item()["state"], "verifying")
        first = json.loads(self.led.get_kv("pr-lookup:x#5:88"))
        self.assertEqual(first["since"], iso(NOW))

        self.led.now = lambda: NOW + timedelta(minutes=90)
        self.ship()

        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.wait_record()["cause"], "ci_stalled")
        self.assertEqual(self.item()["attempts"], 0)
        self.assertIsNone(self.led.lease("x", 5))
        self.assertIn("required check discovery failed", self.wait_record()["reason"])

    def test_pr_opening_is_idempotent(self):
        """A tick that died after `gh pr create` must not open a second PR."""
        self.led.upsert_item("x", 5, branch="mahler/snapshot/5-run7")
        self.gh.existing_pr = 88
        self.ship()
        self.assertEqual(self.gh.created, [])
        self.assertEqual(self.item()["pr"], 88)
        self.assertEqual(self.item()["branch"], "mahler/5-wired-the-exporter")

    def test_nothing_to_ship_is_a_failed_attempt(self):
        self.led.upsert_item("x", 5, branch=None)
        self.ship()
        item = self.item()
        self.assertEqual((item["state"], item["attempts"]), ("ready", 1))

    # ---------- watching CI, and merging on green ----------

    def test_goal_pr_preserves_parent_until_child_is_merged(self):
        self.led.upsert_item("x", 5, pr=88, labels='["type:goal"]')
        self.led.upsert_item("x", 6, parent=5, state="ready", pr=89)
        self.gh.view_body = "Fixes #5\n\nGoal work"
        states = {5: "OPEN", 6: "OPEN"}
        original_merge = self.gh.pr_merge

        def merge(number, head):
            if ship._fixes_issue(self.gh.view_body) == 5:
                states[5] = "CLOSED"
            original_merge(number, head)

        with mock.patch.object(self.gh, "pr_merge", side_effect=merge), \
                mock.patch.object(self.gh, "issue_body", return_value="## Done when\n- [x] Goal work"), \
                mock.patch.object(self.gh, "issue_state", side_effect=lambda n: states[n]), \
                mock.patch.object(self.gh, "sub_issues", return_value=[6], create=True), \
                mock.patch.object(self.gh, "parent_issue_inventory", return_value=[], create=True), \
                mock.patch.object(self.gh, "issue_comments", return_value=[], create=True), \
                mock.patch.object(self.gh, "pr_merge_info", return_value={"state": "MERGED"}, create=True), \
                mock.patch.object(self.gh, "close_issue", side_effect=lambda n: states.update({n: "CLOSED"})) as close, \
                mock.patch.object(self.ctx, "gh", return_value=self.gh):
            self.ship()
            self.assertEqual(self.gh.view_body, "Refs #5\n\nGoal work")
            self.assertEqual(self.gh.merged, [88])
            self.assertEqual(states[5], "OPEN")
            close.assert_not_called()
            self.assertEqual(self.item()["state"], "parent")
            sync.close_finished_parents(self.ctx, [{"name": "x"}])
            self.assertEqual(states[5], "OPEN")
            states[6] = "CLOSED"
            sync.close_finished_parents(self.ctx, [{"name": "x"}])
            close.assert_called_once_with(5)
            self.assertEqual(self.item()["state"], "done")

    def test_goal_edit_failure_blocks_merge_and_retries(self):
        self.led.upsert_item("x", 5, pr=88, labels='["mahler:parent"]')
        self.gh.view_body = "Fixes #5"
        with mock.patch.object(self.gh, "sub_issues", return_value=[6], create=True), \
                mock.patch.object(self.gh, "pr_edit_body", side_effect=gh_module.GHError("offline")):
            self.ship()
        self.assertEqual(self.gh.merged, [])
        self.assertTrue(any("offline" in line and "merge" in line for line in self.ctx.lines))
        with mock.patch.object(self.gh, "sub_issues", return_value=[6], create=True):
            self.ship()
        self.assertEqual(self.gh.merged, [88])
        self.assertEqual(self.gh.view_body, "Refs #5")

    def test_goal_target_distinct_from_tracked_issue_preserves_other_text(self):
        self.led.upsert_item("x", 5, pr=88, labels='["type:feature"]')
        self.led.upsert_item("x", 10, state="parent")
        self.gh.view_body = ("Fixes #5\nFixes #10\nfixes #10\n"
                             "`Fixes #10`\n> Fixes #10\n<!-- Fixes #10 -->")
        parent_body = "## Children\n- #11: open work"
        with mock.patch.object(self.gh, "issue_body", return_value=parent_body), \
                mock.patch.object(self.gh, "sub_issues", return_value=[], create=True):
            self.ship()
        self.assertEqual(self.gh.view_body, ("Fixes #5\nRefs #10\nRefs #10\n"
                                             "`Fixes #10`\n> Fixes #10\n<!-- Fixes #10 -->"))
        self.assertEqual(self.gh.merged, [88])
        self.assertEqual(self.gh.closed, 5)
        self.assertEqual(self.item(10)["state"], "parent")

    def test_goal_child_lookup_failure_blocks_merge(self):
        self.led.upsert_item("x", 5, pr=88, labels='["type:goal"]')
        self.gh.view_body = "Fixes #5"
        with mock.patch.object(self.gh, "sub_issues", side_effect=gh_module.GHError("offline"),
                               create=True):
            self.ship()
        self.assertEqual(self.gh.merged, [])
        self.assertTrue(any("parent protection failed" in line and "offline" in line
                            for line in self.ctx.lines))

    def test_nonparent_and_finished_parent_prs_are_unchanged(self):
        for labels, children in (('["type:feature"]', [6]), ('["type:goal"]', [])):
            with self.subTest(labels=labels):
                self.led.upsert_item("x", 5, pr=88, state="verifying", labels=labels)
                self.gh.view_state = "OPEN"
                self.gh.view_body = "Fixes #5"
                self.gh.merged.clear()
                self.led.set_kv("queue:x#5:88", "")
                with mock.patch.object(self.gh, "sub_issues", return_value=children, create=True):
                    self.ship()
                self.assertEqual(self.gh.merged, [88])
                self.assertEqual(self.gh.view_body, "Fixes #5")

    def test_green_ci_squash_merges_and_closes_the_loop(self):
        self.led.upsert_item("x", 5, pr=88)
        ping = self.ship()
        self.assertEqual(self.gh.merged, [88])
        self.assertEqual(self.gh.closed, 5)
        self.assertEqual(self.gh.labels, ["type:feature", "mahler:shipped"])
        self.assertEqual(self.item()["state"], "shipped")
        self.assertIsNone(self.led.lease("x", 5))       # conductor lease released
        body = self.gh.comments[-1]
        self.assertTrue(body.startswith("<!-- mahler:agent -->"))
        self.assertIn("wired the exporter", body)
        self.assertIn("## Needs a human to check", body)
        self.assertIn("- the new ping arrives", body)
        ping.assert_called_once()
        self.assertEqual(ping.call_args[0][0], "Shipped — x #5")

    def test_confirmed_merge_registers_post_merge_after_shipped(self):
        from mahler import post_merge
        self.led.upsert_item("x", 5, pr=88)
        observed = []
        with mock.patch.object(post_merge, "register", side_effect=lambda *args:
                               observed.append(self.item()["state"])):
            self.ship()
        self.assertEqual(observed, ["shipped"])

    def test_disabled_contract_keeps_shipment_without_check(self):
        self.led.upsert_item("x", 5, pr=88)
        self.ship()
        self.assertEqual(self.item()["state"], "shipped")
        self.assertEqual(self.led.q("SELECT * FROM post_merge_checks"), [])

    def test_shipped_label_failure_retries_after_issue_leaves_open_poll(self):
        self.led.upsert_item("x", 5, pr=88)
        with mock.patch.object(self.gh, "set_state_label", side_effect=gh_module.GHError("down")):
            self.ship()
        self.assertEqual(self.item()["state"], "shipped")
        self.assertIsNone(self.led.lease("x", 5))
        self.assertNotEqual(self.item()["mirror"], "mahler:shipped")
        self.ctx._labels.clear()
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            sync.mirror_labels(self.ctx, "x")
        self.assertEqual(self.gh.labels, ["type:feature", "mahler:shipped"])
        self.assertEqual(self.item()["mirror"], "mahler:shipped")

    def test_shipped_comment_failure_still_closes_the_loop(self):
        self.led.upsert_item("x", 5, pr=88)
        with mock.patch.object(self.gh, "comment",
                               side_effect=gh_module.GHError("rate limited")):
            ping = self.ship()   # must not raise
        self.assertEqual(self.gh.merged, [88])
        self.assertEqual(self.item()["state"], "shipped")
        self.assertIsNone(self.led.lease("x", 5))
        ping.assert_called_once()
        self.assertIn("couldn't post the shipped comment", " ".join(self.ctx.lines))

    def test_shipped_needs_human_lands_in_the_uat_queue(self):
        self.led.upsert_item("x", 5, pr=88)
        self.ship()
        row = self.led.uat("x", 5)
        self.assertEqual((row["pr"], row["sha"], row["title"]), (88, "4c1f0abfeed5",
                                                                "Wired the exporter"))
        self.assertEqual(row["needs"], "- the new ping arrives")
        self.assertIsNone(row["verdict"])
        self.assertEqual(row["shipped_at"], iso(NOW))

    def test_shipped_issue_lands_in_unreleased_draft(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["type:feature"]))
        self.ship()
        unrel = self.led.unreleased_items("x")
        self.assertEqual(len(unrel), 1)
        row = unrel[0]
        self.assertEqual(row["number"], 5)
        self.assertEqual(row["pr"], 88)
        self.assertEqual(row["title"], "Wired the exporter")
        self.assertEqual(row["summary"], "wired the exporter")
        self.assertEqual(row["merge_sha"], "4c1f0abfeed5")
        self.assertEqual(json.loads(row["labels"]), ["type:feature"])
        self.assertEqual(row["shipped_at"], iso(NOW))

    def assert_nothing_shipped(self, ping):
        self.assertEqual(self.led.unreleased_items("x"), [])
        self.assertIsNone(self.led.uat("x", 5))
        self.assertEqual(self.led.q("SELECT * FROM events WHERE kind='shipped'"), [])
        self.assertFalse(any("**Shipped**" in c for c in self.gh.comments))
        self.assertFalse(any(c.args[0].startswith("Shipped") for c in ping.call_args_list))

    def test_closed_unmerged_pr_returns_to_ready(self):
        self.gh.view_state = "CLOSED"
        self.led.upsert_item("x", 5, pr=88)
        branch = self.item()["branch"]
        ping = self.ship()
        self.assertEqual(self.item()["state"], "ready")
        self.assertEqual(self.item()["attempts"], 1)
        self.assertEqual(self.item()["branch"], branch)
        self.assertIsNone(self.item()["pr"])
        self.assertIsNone(self.led.lease("x", 5))
        self.assertIn("PR #88 was closed without merging", self.last_event())
        self.assertEqual(self.gh.comments, [])
        self.assert_nothing_shipped(ping)
        self.ship()  # Not counted again once it leaves verifying.
        self.assertEqual(self.item()["attempts"], 1)

    def test_closed_deleted_pr_branch_rebuilds_from_latest_snapshot(self):
        def git(*args):
            return subprocess.run(["git", "-C", self.tmp, *args], check=True,
                                  capture_output=True, text=True).stdout.strip()

        origin = os.path.join(self.tmp, "origin.git")
        git("init", "--bare", "-b", "main", origin)
        git("init", "-b", "main")
        git("remote", "add", "origin", origin)
        author = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
        git(*author, "commit", "--allow-empty", "-m", "base")
        git("push", "origin", "main")
        for run in (7, 8):
            git(*author, "commit", "--allow-empty", "-m", f"completed work {run}")
            snapshot = f"mahler/snapshot/5-run{run}"
            git("push", "origin", f"HEAD:refs/heads/{snapshot}")
            self.led.upsert_item("x", 5, branch=snapshot)
            with mock.patch.object(self.gh, "push_branch",
                                   side_effect=gh_module.GH("x/y").push_branch):
                self.ship()
            self.gh.existing_pr = 88
        completed = git("rev-parse", "HEAD")
        head = self.item()["branch"]
        git("push", "origin", "--delete", head)
        self.gh.existing_pr = None
        self.gh.view_state = "CLOSED"
        ping = self.ship()
        self.assertEqual(self.item()["state"], "ready")
        self.assertEqual(self.item()["branch"], snapshot)
        self.assertIsNone(self.item()["pr"])
        git("fetch", "origin", "--prune")
        self.assertFalse(runner.remote_has(self.tmp, head))
        start = runner.start_ref(self.tmp, "main", self.item()["branch"], head)
        self.assertEqual(git("rev-parse", start), completed)
        self.assert_nothing_shipped(ping)

    def test_merged_pr_with_saved_snapshot_records_shipping(self):
        self.led.upsert_item("x", 5, pr=88, branch="mahler/snapshot/5-run7")
        self.gh.view_state = "MERGED"
        self.ship()
        self.assertEqual(self.item()["state"], "shipped")
        self.assertEqual(self.gh.pushed, [])
        self.assertEqual(self.gh.created, [])
        self.assertIsNotNone(self.led.uat("x", 5))
        self.assertEqual(len(self.led.unreleased_items("x")), 1)

    def test_closed_unmerged_pr_fails_at_attempt_limit(self):
        self.gh.view_state = "CLOSED"
        limit = self.ctx.policy("x")["max_attempts"]
        self.led.upsert_item("x", 5, pr=88, attempts=limit - 1)
        ping = self.ship()
        self.assertEqual(self.item()["state"], "failed")
        self.assertEqual(self.item()["attempts"], limit)
        self.assertIsNone(self.led.lease("x", 5))
        self.assertIn("PR #88 was closed without merging", self.last_event())
        self.assertIn("class=pr_closed", self.gh.comments[-1])
        ping.assert_called_once()
        self.assertIn("Stuck", ping.call_args.args[0])
        self.assert_nothing_shipped(ping)

    def test_closed_pr_adopts_replacement_on_actual_pr_head(self):
        self.gh.view_state = "CLOSED"
        self.led.upsert_item("x", 5, pr=88)
        with mock.patch.object(self.gh, "pr_for_head", return_value=99) as lookup:
            ping = self.ship()
        self.assertEqual(lookup.call_args_list[-1], mock.call("mahler/5-x"))
        self.assertEqual((self.item()["pr"], self.item()["state"]), (99, "verifying"))
        self.assertEqual(self.item()["attempts"], 0)
        self.assertIsNone(self.led.lease("x", 5))
        self.assert_nothing_shipped(ping)
        self.gh.view_state = "OPEN"
        self.gh.rollup = [{"state": "PENDING"}]
        with mock.patch.object(self.gh, "pr_view", wraps=self.gh.pr_view) as view:
            self.ship()
        view.assert_called_once_with(99)

    def test_rebuild_adopts_fresh_pr_before_watching_stale_pr(self):
        self.led.upsert_item("x", 5, pr=88, branch="mahler/snapshot/5-run7")
        self.gh.existing_pr = 99
        with mock.patch.object(self.gh, "pr_view", wraps=self.gh.pr_view) as view, mock.patch.object(
                self.gh, "pr_for_head", wraps=self.gh.pr_for_head) as lookup:
            ping = self.ship()
        view.assert_called_once_with(88)
        lookup.assert_called_once_with("mahler/5-x")
        self.assertEqual((self.item()["pr"], self.item()["state"]), (99, "verifying"))
        self.assertEqual(self.item()["branch"], "mahler/5-x")
        self.assertEqual(self.gh.pushed, [("mahler/5-x", "mahler/snapshot/5-run7")])
        self.assertEqual(self.led.lease("x", 5)["holder"], "conductor")
        self.assert_nothing_shipped(ping)

    def test_rebuild_with_snapshot_and_closed_pr_opens_replacement_pr(self):
        self.led.upsert_item("x", 5, pr=88, branch="mahler/snapshot/5-run7")
        self.gh.existing_pr = None
        self.gh.view_state = "CLOSED"
        ping = self.ship()
        self.assertEqual(self.gh.pushed, [("mahler/5-x", "mahler/snapshot/5-run7")])
        self.assertEqual(len(self.gh.created), 1)
        self.assertEqual(self.gh.created[0][0], "mahler/5-x")
        self.assertEqual((self.item()["pr"], self.item()["state"]), (88, "verifying"))
        self.assertEqual(self.item()["branch"], "mahler/5-x")
        self.assertEqual(self.item()["attempts"], 0)
        self.assertEqual(self.led.lease("x", 5)["holder"], "conductor")
        self.assert_nothing_shipped(ping)

    def test_missing_snapshot_ref_queues_rebuild_and_notifies(self):
        ref = "mahler/snapshot/5-run7"
        self.led.upsert_item("x", 5, pr=88, branch=ref)
        self.gh.view_state = "CLOSED"
        missing_ref = gh_module.GHError(
            f"git fetch --quiet --force: fatal: couldn't find remote ref refs/heads/{ref}")
        with mock.patch.object(self.gh, "push_branch", side_effect=missing_ref):
            ping = self.ship()

        item = self.item()
        self.assertEqual(item["state"], "ready")
        self.assertIsNone(item["pr"])
        self.assertIsNone(item["branch"])
        self.assertLessEqual(item["attempts"], self.ctx.policy("x")["max_attempts"])
        self.assertIsNone(self.led.lease("x", 5))
        event = self.led.q("SELECT detail FROM events WHERE project='x' AND number=5 "
                           "AND kind='snapshot_missing'")[0]["detail"]
        self.assertIn(ref, event)
        ping.assert_called_once()
        self.assertIn("clean rebuild from current base", ping.call_args.args[1])
        self.assert_nothing_shipped(ping)

    def test_closed_immediately_after_merge_request_is_not_shipped(self):
        self.led.upsert_item("x", 5, pr=88)
        with mock.patch.object(self.gh, "pr_merge", side_effect=lambda *a: setattr(
                self.gh, "view_state", "CLOSED")):
            ping = self.ship()
        self.assertEqual(self.item()["state"], "ready")
        self.assertIsNone(self.led.lease("x", 5))
        self.assert_nothing_shipped(ping)

    def test_closed_pr_dry_run_reports_retry_without_writes(self):
        self.ctx.dry_run = True
        self.gh.view_state = "CLOSED"
        for attempts, expected in ((0, "ready"), (self.ctx.policy("x")["max_attempts"] - 1, "failed")):
            with self.subTest(expected=expected):
                self.led.upsert_item("x", 5, pr=88, attempts=attempts)
                before = dict(self.item())
                ping = self.ship()
                self.assertIn(f"closed without merging — would go to {expected}", self.ctx.lines[-1])
                self.assertEqual(dict(self.item()), before)
                self.assertIsNone(self.led.lease("x", 5))
                self.assert_nothing_shipped(ping)
                ping.assert_not_called()

    def test_replacement_lookup_failure_does_not_consume_attempt(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.view_state = "CLOSED"
        with mock.patch.object(self.gh, "pr_for_head", side_effect=gh_module.GHError("down")):
            ping = self.ship()
        self.assertEqual((self.item()["state"], self.item()["attempts"]), ("verifying", 0))
        self.assert_nothing_shipped(ping)

    def test_shipped_issue_snapshot_is_idempotent_on_retry(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["type:bug"]))
        self.ship()
        self.assertEqual(len(self.led.unreleased_items("x")), 1)

        view = self.gh.pr_view(88)
        ship._shipped(self.ctx, "x", 5, 88, self.led.item("x", 5), view, merged=True)
        self.assertEqual(len(self.led.unreleased_items("x")), 1)

    def test_shipped_without_a_needs_human_list_gets_default_check(self):
        self.gh.view_body = "plain ship, nothing to check."
        self.led.upsert_item("x", 5, pr=88)
        self.ship()
        self.assertIn("passing evidence", self.led.uat("x", 5)["needs"])

    def test_a_failing_uat_write_does_not_stop_the_ship(self):
        self.led.upsert_item("x", 5, pr=88)
        with mock.patch.object(self.led, "add_uat",
                               side_effect=sqlite3.OperationalError("db locked")):
            self.ship()   # must not raise
        self.assertEqual(self.item()["state"], "shipped")
        self.assertIn("couldn't record the UAT item", " ".join(self.ctx.lines))

    def test_shipped_event_tracks_enabled_maintenance_passes(self):
        self.cfg["projects"]["x"]["maintenance"] = {
            "enabled": True, "passes": ["security", "tests"],
        }
        self.led.upsert_item("x", 5, pr=88)
        self.ship()
        self.assertEqual(
            self.led.maintenance_checkpoint("x", "security")["merged_since"], 1)
        self.assertEqual(
            self.led.maintenance_checkpoint("x", "tests")["merged_since"], 1)
        self.assertEqual(
            self.led.maintenance_checkpoint("x", "health")["merged_since"], 0)

    def test_disabled_maintenance_does_not_track_shipments(self):
        self.cfg["projects"]["x"]["maintenance"] = {"enabled": False}
        self.led.upsert_item("x", 5, pr=88)
        self.ship()
        self.assertEqual(
            self.led.maintenance_checkpoint("x", "security")["merged_since"], 0)

    def test_conductor_holds_the_lease_while_verifying(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{"state": "PENDING"}]
        self.ship()
        self.assertEqual(self.led.lease("x", 5)["holder"], "conductor")

    def test_pending_ci_waits_across_ticks(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{"state": "PENDING"}]
        ping = self.ship()
        self.assertEqual(self.gh.merged, [])
        self.assertEqual(self.item()["state"], "verifying")
        ping.assert_not_called()

    def patch_start(self):
        """A start() stand-in: claims the fix run's lease as the real one would,
        but launches nothing."""
        led = self.led

        def fake_start(ctx, project, it, role, platform, handoff_from=None, size=None,
                       fix_reason="ci"):
            led.claim(project, it["number"], "run:14", "auto", 30,
                      platform=platform, run_id=14, handoff_from=handoff_from)
            led.set_state(project, it["number"], "working")
            ctx.gh(project).comment(it["number"],
                                    f"🔁 **{platform}** started a fix run (run 14) on "
                                    f"branch `{it['branch']}` — CI was red.")
            return True

        patcher = mock.patch.object(ship, "start", side_effect=fake_start)
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def test_ci_fix_records_its_exact_charge_for_finalize(self):
        self.led.upsert_item("x", 5, pr=88, attempts=1, esc_fails=1)
        self.gh.rollup = [{"state": "FAILURE"}]
        def launch(ctx, project, item, role, platform, **kwargs):
            self.fix_id = self.led.create_run(project=project, number=5, role=role,
                                             platform=platform, epoch=1, status="running")
            return True
        with mock.patch.object(ship, "start", side_effect=launch):
            self.ship()
        info = json.loads(self.led.get_kv(f"ci-fix:{self.fix_id}"))
        self.assertEqual(info["cycle"], "red:x#5:88:abc123")
        self.assertEqual(info["before"], {"attempts": 1, "esc_tier": 0, "esc_fails": 1})
        self.assertEqual(info["after"], {k: self.item()[k] for k in info["before"]})
        self.assertEqual(info["after"]["attempts"], 2)

    def retry_setup(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{"conclusion": "FAILURE",
                           "detailsUrl": f"https://github.com/o/r/actions/runs/{run}/job/100"}
                          for run in (10, 11)]
        self.gh.ci_retry_runs = mock.Mock(side_effect=lambda *a: [{"id": 10, "attempt": 1}, {"id": 11, "attempt": 2}])
        self.gh.rerun_failed_jobs = mock.Mock()
        self.gh.actions_run = mock.Mock(return_value={"head_sha": "abc123", "run_attempt": 2,
                                                      "status": "completed", "conclusion": "failure"})
        return "ci-rerun:x#5:88:abc123"

    def test_ci_rerun_checks_without_baseline_precedes_fix_charge(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{"name": "checks", "conclusion": "FAILURE",
                          "detailsUrl": "https://github.com/o/r/actions/runs/10/job/100"}]
        client = gh_module.GH("o/r")
        failed = {"id": 10, "head_sha": "abc123", "workflow_id": 8,
                  "run_attempt": 1, "status": "completed", "conclusion": "failure"}
        def reply(method, path, payload=None):
            if path.startswith("actions/runs?head_sha=abc123"):
                return {"total_count": 1, "workflow_runs": [failed]}
            if path.startswith("actions/runs?head_sha=tip"):
                return {"total_count": 0, "workflow_runs": []}
            return {"total_count": 1, "jobs": [
                {"name": "checks", "conclusion": "failure"}]}
        self.gh.ci_retry_runs = client.ci_retry_runs
        self.gh.rerun_failed_jobs = mock.Mock()
        self.gh.actions_run = mock.Mock(return_value=dict(failed))
        start = self.patch_start()
        key = "ci-rerun:x#5:88:abc123"
        with mock.patch.object(client, "_api_json", side_effect=reply), \
                mock.patch.object(client, "branch_sha", return_value="tip"):
            with mock.patch.object(ship, "_red_ci") as red:
                self.ship()
                self.gh.rerun_failed_jobs.assert_called_once_with(10)
                self.assertTrue(json.loads(self.led.get_kv(key))["runs"][0]["requested"])
                self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
                self.ship()  # stale attempt after a restart
                self.gh.actions_run.return_value.update(run_attempt=2, status="in_progress")
                self.ship()
                red.assert_not_called()
                start.assert_not_called()
                self.assertEqual(self.item()["attempts"], 0)
            self.gh.actions_run.return_value.update(status="completed")
            self.ship()  # rerun is still red: only now charge a fix
            start.assert_called_once()
            self.assertEqual(self.item()["attempts"], 1)
            self.assertTrue(json.loads(self.led.get_kv(key))["done"])
            self.ship()
            self.gh.rerun_failed_jobs.assert_called_once_with(10)

    def test_ci_rerun_fix_run_blocked_ci_retry_lifecycle(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.required_checks = {"checks"}
        self.gh.rollup = [{"name": "checks", "conclusion": "FAILURE",
                          "detailsUrl": "https://github.com/o/r/actions/runs/10/job/100"}]
        self.gh.base_checks = lambda b: [{"name": "checks", "conclusion": "SUCCESS"}]
        client = gh_module.GH("o/r")
        failed = {"id": 10, "head_sha": "abc123", "workflow_id": 8,
                  "run_attempt": 1, "status": "completed", "conclusion": "failure"}
        def reply(method, path, payload=None):
            if path.startswith("actions/runs?head_sha=abc123"):
                return {"total_count": 1, "workflow_runs": [failed]}
            if path.startswith("actions/runs?head_sha=tip"):
                return {"total_count": 0, "workflow_runs": []}
            return {"total_count": 1, "jobs": [
                {"name": "checks", "conclusion": "failure"}]}
        self.gh.ci_retry_runs = client.ci_retry_runs
        self.gh.rerun_failed_jobs = mock.Mock()
        self.gh.actions_run = mock.Mock(return_value=dict(failed))
        fix_id = None
        def launch(ctx, project, item, role, platform, **kwargs):
            nonlocal fix_id
            fix_id = self.led.create_run(project=project, number=5, role=role,
                                         platform=platform, epoch=1, status="running")
            self.led.claim(project, item["number"], f"run:{fix_id}", "auto", 30,
                           platform=platform, run_id=fix_id)
            self.led.set_state(project, item["number"], "working")
            return True
        key = "ci-rerun:x#5:88:abc123"
        with mock.patch.object(client, "_api_json", side_effect=reply), \
                mock.patch.object(client, "branch_sha", return_value="tip"), \
                mock.patch.object(ship, "start", side_effect=launch):
            self.ship()
            self.gh.rerun_failed_jobs.assert_called_once_with(10)
            self.gh.actions_run.return_value.update(run_attempt=2, status="completed", conclusion="failure")
            self.ship()
            self.assertEqual(self.item()["attempts"], 1)
            self.assertTrue(json.loads(self.led.get_kv(key))["done"])

            fix_run = self.led.run(fix_id)
            log_path = Path(self.tmp, "fix.log")
            log_path.write_text("STATUS: BLOCKED CI-RETRY flake during startup\n")
            self.led.update_run(fix_run["id"], log_path=str(log_path))
            fix_run = dict(self.led.run(fix_id))
            fix_run["worktree"] = self.tmp

            with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                    mock.patch.object(runner, "git", side_effect=lambda wt, *args, **kw: "" if args[:1] == ("status",) else "abc123"), \
                    mock.patch.object(runner, "snapshot", return_value={"ref": "mahler/snapshot/5-run1", "sha": "abc123", "ahead": 0, "stat": ""}), \
                    mock.patch.object(runner, "remove_worktree"):
                finalize.finalize(self.ctx, fix_run)

            self.assertEqual(self.item()["attempts"], 0)
            self.assertEqual(self.item()["state"], "verifying")
            rec = json.loads(self.led.get_kv(key))
            self.assertEqual(rec["fix_run"], fix_run["id"])
            self.assertFalse(rec.get("done"))

            self.gh.rerun_failed_jobs.reset_mock()
            self.ship()
            self.gh.rerun_failed_jobs.assert_called_once_with(10)

            # Rerun completes red, so next tick starts a second fix run (attempt 1)
            self.gh.actions_run.return_value.update(run_attempt=3, status="completed", conclusion="failure")
            self.ship()
            self.assertEqual(self.item()["attempts"], 1)
            self.assertTrue(json.loads(self.led.get_kv(key))["done"])

            fix_run2 = dict(self.led.run(fix_id))
            log_path.write_text("STATUS: BLOCKED CI-RETRY second flake\n")
            self.led.update_run(fix_run2["id"], log_path=str(log_path))
            fix_run2 = dict(self.led.run(fix_id))
            fix_run2["worktree"] = self.tmp

            with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                    mock.patch.object(runner, "git", side_effect=lambda wt, *args, **kw: "" if args[:1] == ("status",) else "abc123"), \
                    mock.patch.object(runner, "snapshot", return_value={"ref": "mahler/snapshot/5-run2", "sha": "abc123", "ahead": 0, "stat": ""}), \
                    mock.patch.object(runner, "remove_worktree"):
                finalize.finalize(self.ctx, fix_run2)

            # Second BLOCKED CI-RETRY on same head is rejected, attempt 2 is charged
            self.assertEqual(self.item()["attempts"], 2)

    # mahler#2348: a confirmed CI-RETRY whose rerun GitHub refuses never costs an attempt.
    REFUSED = "gh api --method: gh: Resource not accessible by integration (HTTP 403)"

    def red_checks(self, run):
        return [{"name": "checks", "conclusion": "FAILURE",
                 "detailsUrl": f"https://github.com/o/r/actions/runs/{run}/job/100"}]

    def refused_setup(self, *runs, **counters):
        """A PR red only on a flaky check, on a repo where GitHub refuses every rerun.
        Pushes go through the real empty-commit helper; its commits are push-1, push-2..."""
        self.led.upsert_item("x", 5, pr=88, **counters)
        self.gh.required_checks = {"checks"}
        self.gh.base_checks = lambda b: [{"name": "checks", "conclusion": "SUCCESS"}]
        self.gh.rollup = [check for run in runs or (10,) for check in self.red_checks(run)]
        self.runs = {}

        def observed(run_id):
            return self.runs.setdefault(run_id, {
                "id": run_id, "head_sha": self.gh.head_sha, "run_attempt": 1,
                "status": "completed", "conclusion": "failure"})

        def retry_runs(head, base, *, reported=False):
            ids = [int(gh_module._RUN_URL.search(c["detailsUrl"])[1]) for c in self.gh.rollup]
            return [{"id": i, "attempt": observed(i)["run_attempt"]} for i in ids]

        self.gh.ci_retry_runs = retry_runs
        self.gh.actions_run = mock.Mock(side_effect=lambda run_id: dict(observed(run_id)))
        self.gh.rerun_failed_jobs = mock.Mock(side_effect=gh_module.GHError(self.REFUSED))
        self.pushes = []

        def git(path, *args):
            if args[0] == "commit-tree":
                return f"push-{len(self.pushes) + 1}"
            return {"FETCH_HEAD": self.gh.head_sha}.get(args[-1], "")

        def push_branch(path, branch, sha, *, expected_head=None):
            self.assertEqual((branch, expected_head), ("mahler/5-x", self.gh.head_sha))
            self.pushes.append(sha)
            self.gh.head_sha, self.gh.rollup = sha, []
            return sha

        self.gh._git, self.gh.push_branch = git, push_branch
        self.push = self.enterContext(mock.patch.object(
            ship, "_push_empty_commit_for_rerun", wraps=ship._push_empty_commit_for_rerun))
        self.fixes = []

        def launch(ctx, project, item, role, platform, handoff_from=None, **kwargs):
            self.fixes.append(self.led.create_run(project=project, number=5, role=role,
                                                  platform=platform, epoch=1, status="running"))
            lease, _ = self.led.claim(project, 5, f"run:{self.fixes[-1]}", "auto", 30,
                                      platform=platform, run_id=self.fixes[-1],
                                      handoff_from=handoff_from)
            self.led.update_run(self.fixes[-1], epoch=lease["epoch"])
            self.led.set_state(project, 5, "working")
            return True

        self.enterContext(mock.patch.object(ship, "start", side_effect=launch))

    def finish_ci_retry(self):
        """The running fix run ends with a CI-RETRY and an unchanged, clean worktree."""
        log = Path(self.tmp, f"fix-{self.fixes[-1]}.log")
        # Two runs with one identical blocker text would park the item instead.
        log.write_text(f"STATUS: BLOCKED CI-RETRY flake seen by run {self.fixes[-1]}\n")
        self.led.update_run(self.fixes[-1], log_path=str(log))
        run = {**dict(self.led.run(self.fixes[-1])), "worktree": self.tmp}
        head = self.gh.head_sha
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "git", side_effect=lambda wt, *a, **kw:
                                  "" if a[:1] == ("status",) else head), \
                mock.patch.object(runner, "snapshot", return_value={
                    "ref": "mahler/snapshot/5-run1", "sha": head, "ahead": 0, "stat": ""}), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, run)

    def confirm_flake(self, *runs, **counters):
        """From red CI to the refunded CI-RETRY; the next tick asks GitHub to rerun."""
        self.refused_setup(*runs, **counters)
        self.ship()                 # the proactive rerun is refused too
        self.ship()                 # so a fix run starts, provisionally charged
        self.assertEqual(len(self.fixes), 1)
        self.finish_ci_retry()
        self.assertEqual(self.item()["state"], "verifying")
        self.gh.rerun_failed_jobs.reset_mock()

    def at(self, **delta):
        """Move the clock, with fresh usage samples so a fix run could still be routed."""
        self.led.clock = lambda: NOW + timedelta(**delta)
        self.fresh_usage()

    def counters(self):
        return tuple(self.item()[k] for k in ("attempts", "esc_tier", "esc_fails"))

    def restart(self):
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)

    def rerun_record(self, sha="abc123"):
        return json.loads(self.led.get_kv(f"ci-rerun:x#5:88:{sha}"))

    def hold_refused(self, *runs, **counters):
        """A confirmed flake whose rerun is refused and whose empty commit can't be pushed."""
        self.confirm_flake(*runs, **counters)
        self.gh.push_branch = mock.Mock(side_effect=gh_module.GHError("git push: denied"))
        self.ship()
        self.assertEqual(self.item()["state"], "waiting")

    def assert_real_failure_is_charged(self, before):
        """One more tick starts a fix run, charged, whose own CI-RETRY is rejected."""
        fixes = len(self.fixes)
        self.ship()
        self.assertEqual((self.item()["state"], len(self.fixes)), ("working", fixes + 1))
        self.assertEqual(self.item()["attempts"], before + 1)
        self.finish_ci_retry()
        self.assertEqual(self.item()["attempts"], before + 2)
        rejected = self.led.q1("SELECT detail FROM events WHERE kind='ci_retry_rejected' "
                               "ORDER BY id DESC LIMIT 1")
        self.assertEqual(json.loads(rejected["detail"])["guard"], "spent")

    def test_refused_ci_retry_pushes_one_empty_commit_and_charges_only_a_real_failure(self):
        self.confirm_flake()
        self.assertEqual(self.counters(), (0, 0, 0))
        self.ship()
        self.gh.rerun_failed_jobs.assert_called_once_with(10)
        self.assertEqual(self.pushes, ["push-1"])
        self.assertTrue(self.rerun_record()["refused"])
        self.assertFalse(self.rerun_record().get("done"))
        self.assertEqual(self.rerun_record("push-1")["fix_run"], self.fixes[0])

        # Repeated ticks and a restart, through the new head's first checks.
        self.restart()
        self.ship()
        self.gh.rollup = [{"name": "checks", "status": "IN_PROGRESS"}]
        self.ship()
        self.assertEqual((self.item()["state"], self.counters()), ("verifying", (0, 0, 0)))
        self.assertEqual((len(self.fixes), self.push.call_count), (1, 1))

        # Fresh CI is red as well: this one really ran, so it is charged as before.
        self.gh.rollup = self.red_checks(20)
        self.assert_real_failure_is_charged(before=0)
        self.assertEqual((self.push.call_count, self.pushes), (1, ["push-1"]))
        self.gh.rerun_failed_jobs.assert_called_once_with(10)

    def test_refused_ci_retry_keeps_earlier_attempts_and_escalation(self):
        self.confirm_flake(attempts=1, esc_fails=1)
        before = (1, 0, 1)
        self.assertEqual(self.counters(), before)
        self.ship()
        self.gh.rollup = [{"name": "checks", "conclusion": "SUCCESS",
                           "detailsUrl": "https://github.com/o/r/actions/runs/20/job/100"}]
        with mock.patch.object(ship, "_review_gate") as gate:
            self.ship()
        gate.assert_called_once()
        self.assertEqual((self.item()["state"], self.counters()), ("verifying", before))
        self.assertEqual(len(self.fixes), 1)

    def test_refused_ci_retry_waits_for_the_new_heads_own_checks(self):
        self.confirm_flake()
        old = self.gh.rollup
        self.ship()
        self.gh.required_checks = set()     # nothing else says that a check is missing
        self.restart()
        other = {"name": "docs", "conclusion": "SUCCESS",
                 "detailsUrl": "https://github.com/o/r/actions/runs/21/job/1"}
        with mock.patch.object(ship, "_review_gate") as gate:
            for rollup in ([], old, [other]):
                with self.subTest(rollup=rollup):
                    self.gh.rollup = rollup
                    self.ship()
                    gate.assert_not_called()
                    self.assertEqual((self.item()["state"], len(self.fixes)), ("verifying", 1))
            self.gh.rollup = [other, {**self.red_checks(20)[0], "conclusion": "SUCCESS"}]
            self.ship()
            gate.assert_called_once()

    def test_pushed_ci_from_another_provider_may_reuse_its_url(self):
        old = {"context": "deploy", "state": "FAILURE", "targetUrl": "https://ci.example/x"}
        record = {"awaiting": gh_module.failing_check_urls([old])}
        self.assertTrue(ci_failures._awaiting_pushed_ci({"statusCheckRollup": []}, record))
        self.assertFalse(ci_failures._awaiting_pushed_ci({"statusCheckRollup": [old]}, record))

    def test_refused_ci_retry_tolerates_github_still_showing_the_old_head(self):
        self.confirm_flake()
        old = self.gh.rollup
        self.ship()
        self.gh.head_sha, self.gh.rollup = "abc123", old
        self.restart()
        self.ship()
        self.assertEqual((self.item()["state"], self.push.call_count), ("verifying", 1))
        # It never shows up: wait instead of pushing again or charging a fix run.
        self.at(minutes=ship.RERUN_ATTEMPT_GRACE_MINUTES)
        self.ship()
        self.assertEqual(self.wait_record()["cause"], "ci_rerun_refused")
        self.assertIn("already tried", self.wait_record()["reason"])
        self.assertEqual((self.push.call_count, len(self.fixes)), (1, 1))
        self.assertEqual(self.counters(), (0, 0, 0))

    def test_refused_ci_retry_push_that_landed_despite_an_error_is_not_repeated(self):
        self.confirm_flake()
        landed = self.gh.push_branch

        def lost(*args, **kwargs):
            landed(*args, **kwargs)
            raise gh_module.GHError("response lost")

        self.gh.push_branch = lost
        self.ship()
        self.assertEqual((self.item()["state"], self.gh.head_sha), ("verifying", "push-1"))
        self.gh.rollup = self.red_checks(20)
        self.assert_real_failure_is_charged(before=0)
        self.assertEqual(self.pushes, ["push-1"])

    def test_refused_ci_retry_resumes_after_an_interruption_before_the_push(self):
        self.confirm_flake()
        view = self.gh.pr_view

        def fails_after_the_refusal(number):
            if self.gh.rerun_failed_jobs.called:
                raise gh_module.GHError("HTTP 403")
            return view(number)

        with mock.patch.object(self.gh, "pr_view", side_effect=fails_after_the_refusal):
            self.ship()
        self.assertTrue(self.rerun_record()["refused"])
        self.push.assert_not_called()
        self.assertEqual(self.item()["state"], "verifying")
        self.restart()
        self.ship()
        self.assertEqual((self.pushes, len(self.fixes)), (["push-1"], 1))
        self.gh.rerun_failed_jobs.assert_called_once_with(10)

    def test_refused_ci_retry_waits_when_the_push_fails(self):
        self.hold_refused(attempts=1, esc_fails=1)
        record = self.wait_record()
        self.assertEqual((record["cause"], record["resume"], record["checks"]),
                         ("ci_rerun_refused", "verifying", 0))
        self.assertEqual(record["wake"], {"pr": 88, "sha": "abc123"})
        self.assertIn("Actions: write", record["reason"])
        self.assertIn("git push: denied", record["reason"])
        self.assertIsNone(self.led.lease("x", 5))
        self.assertEqual((self.counters(), len(self.fixes)), ((1, 0, 1), 1))

    def test_refused_ci_retry_that_never_reached_the_push_may_push_after_the_wait(self):
        self.confirm_flake()
        with mock.patch.object(self.gh, "_git", side_effect=gh_module.GHError("git fetch: timed out")):
            self.ship()
        self.assertEqual((self.item()["state"], self.pushes), ("waiting", []))
        expire_waits(self.led)
        self.ship()
        self.assertEqual((self.item()["state"], self.pushes), ("verifying", ["push-1"]))
        self.assertEqual((self.counters(), len(self.fixes)), ((0, 0, 0), 1))

    def test_refused_ci_retry_without_a_head_branch_waits(self):
        self.confirm_flake()
        view = {**self.gh.pr_view(88), "headRefName": ""}
        with mock.patch.object(self.gh, "pr_view", return_value=view):
            self.ship()
        self.push.assert_not_called()
        self.assertEqual(self.wait_record()["cause"], "ci_rerun_refused")

    def test_refused_ci_retry_wait_asks_once_per_wake_and_keeps_its_backstop(self):
        self.hold_refused()
        since = self.wait_record()["since"]
        for checks in (1, 2):
            self.gh.rerun_failed_jobs.reset_mock()
            self.ship()                     # not due yet
            self.gh.rerun_failed_jobs.assert_not_called()
            self.at(hours=checks)
            expire_waits(self.led)
            self.ship()
            self.gh.rerun_failed_jobs.assert_called_once_with(10)
            self.assertEqual((self.item()["state"], self.wait_record()["since"],
                              self.wait_record()["checks"]), ("waiting", since, checks))
            self.restart()
        self.assertEqual((self.push.call_count, len(self.fixes)), (1, 1))
        self.assertEqual(self.counters(), (0, 0, 0))

        self.at(hours=self.ctx.policy("x")["wait_escalate_hours"])
        self.ship()
        self.assertEqual(self.item()["state"], "needs_you")
        # "Retry now" after granting the permission must ask GitHub, not just wait again.
        self.gh.rerun_failed_jobs = mock.Mock()
        sync.resume_item(self.led, "x", 5)
        self.ship()
        self.gh.rerun_failed_jobs.assert_called_once_with(10)
        self.assertEqual(self.item()["state"], "verifying")

    def test_refused_ci_retry_rerun_accepted_after_the_wait_counts_as_usual(self):
        for conclusion in ("success", "failure"):
            with self.subTest(conclusion=conclusion):
                self.setUp()
                self.hold_refused()
                self.gh.rerun_failed_jobs = mock.Mock()     # the permission was granted
                # Longer than the CI timeout: waiting must not count as slow CI.
                self.at(hours=5)
                expire_waits(self.led)
                self.ship()
                self.ship()
                self.gh.rerun_failed_jobs.assert_called_once_with(10)
                self.assertEqual((self.item()["state"], self.counters()),
                                 ("verifying", (0, 0, 0)))
                self.runs[10].update(run_attempt=2, conclusion=conclusion)
                if conclusion == "failure":
                    self.assert_real_failure_is_charged(before=0)
                    continue
                self.gh.rollup = [{"name": "checks", "conclusion": "SUCCESS"}]
                with mock.patch.object(ship, "_review_gate") as gate:
                    self.ship()
                gate.assert_called_once()
                self.assertEqual((self.counters(), len(self.fixes)), ((0, 0, 0), 1))

    def test_refused_ci_retry_rerun_by_hand_is_followed_and_charged_if_it_fails(self):
        self.hold_refused()
        self.gh.rerun_failed_jobs.reset_mock()
        self.at(hours=5)
        self.runs[10].update(run_attempt=2, status="in_progress", conclusion=None)
        red, self.gh.rollup = self.gh.rollup, [{"name": "checks", "status": "IN_PROGRESS"}]
        expire_waits(self.led)
        self.ship()
        self.assertEqual((self.item()["state"], self.counters()), ("verifying", (0, 0, 0)))
        self.gh.rollup = red        # the rollup can lag behind the run
        self.ship()
        self.assertEqual((self.item()["state"], len(self.fixes)), ("verifying", 1))
        self.runs[10].update(status="completed", conclusion="failure")
        self.assert_real_failure_is_charged(before=0)
        self.gh.rerun_failed_jobs.assert_not_called()

    def test_refused_ci_retry_with_two_runs_charges_only_a_run_that_ran(self):
        for conclusion in ("success", "failure"):
            with self.subTest(conclusion=conclusion):
                self.setUp()
                self.hold_refused(10, 11)
                self.gh.rerun_failed_jobs.assert_called_once_with(10)   # one 403 is enough
                self.runs[10].update(run_attempt=2, conclusion=conclusion)   # by hand
                if conclusion == "failure":
                    expire_waits(self.led)
                    self.assert_real_failure_is_charged(before=0)
                    continue
                for hours in (1, 2):        # run 11 still never ran
                    self.at(hours=hours)
                    self.gh.rerun_failed_jobs.reset_mock()
                    expire_waits(self.led)
                    self.ship()
                    self.gh.rerun_failed_jobs.assert_called_once_with(11)
                    self.assertEqual((self.item()["state"], self.counters()),
                                     ("waiting", (0, 0, 0)))
                    self.assertEqual(len(self.fixes), 1)

    def test_refused_ci_retry_with_two_runs_charges_later_run_rerun_by_hand(self):
        self.hold_refused(10, 11)
        self.gh.rerun_failed_jobs.assert_called_once_with(10)
        record = self.rerun_record()
        self.assertTrue(record["waiting"])
        self.assertEqual([(run["id"], bool(run.get("requested"))) for run in record["runs"]],
                         [(10, True), (11, False)])
        self.runs[11].update(run_attempt=2, conclusion="failure")
        self.at(hours=1)
        self.gh.rerun_failed_jobs.reset_mock()
        expire_waits(self.led)
        fixes = len(self.fixes)
        self.ship()
        self.assertEqual((self.item()["state"], len(self.fixes), self.item()["attempts"]),
                         ("working", fixes + 1, 1))
        self.assertIn(mock.call(11), self.gh.actions_run.call_args_list)
        self.gh.rerun_failed_jobs.assert_called_once_with(10)

    def test_refused_ci_retry_charges_fresh_failure_even_if_awaited_check_never_reports(self):
        self.confirm_flake()
        self.gh.required_checks = {"build", "checks"}
        self.ship()
        self.restart()
        record = self.rerun_record("push-1")
        self.assertTrue(record["done"])
        self.assertEqual(record["awaiting"], {"checks": self.red_checks(10)[0]["detailsUrl"]})
        self.gh.rollup = [{"name": "build", "conclusion": "FAILURE",
                           "detailsUrl": "https://github.com/o/r/actions/runs/20/job/101"}]
        fixes = len(self.fixes)
        self.ship()
        self.assertEqual((self.item()["state"], len(self.fixes), self.item()["attempts"]),
                         ("working", fixes + 1, 1))

    def test_refused_ci_retry_never_waits_over_a_session_that_took_the_item(self):
        self.confirm_flake()

        def claimed(*args, **kwargs):
            self.led.claim("x", 5, "session:human", "interactive", 30)
            raise gh_module.GHError("git push: denied")

        self.gh.push_branch = claimed
        self.ship()
        self.assertEqual(self.item()["state"], "working")
        self.assertEqual(self.led.lease("x", 5)["holder"], "session:human")
        self.assertFalse(self.led.get_kv("wait:x#5"))

    def test_rate_limited_ci_retry_rerun_is_asked_again_without_the_fallback(self):
        for error in (gh_module.GHError("gh api: API rate limit exceeded (HTTP 403)"),
                      gh_module.GHRateLimit(1)):
            with self.subTest(error=error):
                self.setUp()
                self.confirm_flake()
                self.gh.rerun_failed_jobs.side_effect = error
                ping = self.ship()
                self.assertFalse(any("rerun refused" in str(c) for c in ping.call_args_list))
                self.at(minutes=ship.RERUN_ATTEMPT_GRACE_MINUTES + 1)
                self.ship()     # nothing ran, so the grace period must not charge a fix run
                self.assertEqual(self.gh.rerun_failed_jobs.call_count, 2)
                self.assertEqual((self.item()["state"], self.counters()),
                                 ("verifying", (0, 0, 0)))
                self.gh.rerun_failed_jobs.side_effect = None
                self.ship()
                self.ship()
                self.assertEqual(self.gh.rerun_failed_jobs.call_count, 3)
                self.push.assert_not_called()
                self.assertEqual(len(self.fixes), 1)

    # mahler#2411 meets mahler#2348: a billing stop looks like red CI, but never ran.
    def billing_stops(self, run):
        """GitHub shows ``run`` red without having started it. The item must wait for
        the allowance: no rerun, no other empty commit, no charge."""
        self.gh.rollup = self.red_checks(run)
        self.gh.actions_job = lambda job: {"conclusion": "failure", "runner_id": 0, "steps": []}
        self.gh.check_run_annotations = lambda job: [{
            "message": "The job was not started because recent account payments have failed "
                       "or your spending limit needs to be increased."}]
        self.gh.repo_is_private = lambda: True
        self.gh.rerun_run = mock.Mock()
        before = (self.push.call_count, len(self.fixes), self.gh.rerun_failed_jobs.call_count)
        self.ship()
        self.ship()
        self.assertEqual((self.item()["state"], self.wait_record()["cause"], self.counters()),
                         ("waiting", "ci_billing", (0, 0, 0)))
        self.assertEqual((self.push.call_count, len(self.fixes),
                          self.gh.rerun_failed_jobs.call_count), before)

    def allowance_returns(self, run):
        """The next month's reset: the refused run is requested again, once."""
        self.at(days=32)
        expire_waits(self.led)
        self.ship()
        self.gh.rerun_run.assert_called_once_with(run)
        self.assertEqual((self.item()["state"], self.counters()), ("verifying", (0, 0, 0)))
        self.gh.actions_job = lambda job: {"conclusion": "failure", "runner_id": 9,
                                           "steps": [{"name": "t", "conclusion": "failure"}]}

    def test_billing_stop_on_the_empty_commit_is_not_the_second_real_failure(self):
        self.confirm_flake()
        self.ship()
        self.assertEqual(self.pushes, ["push-1"])
        self.billing_stops(20)
        self.allowance_returns(20)
        self.assert_real_failure_is_charged(before=0)
        self.assertEqual(self.pushes, ["push-1"])

    def test_billing_stop_of_a_confirmed_flakes_rerun_is_not_its_second_failure(self):
        self.confirm_flake()
        self.gh.rerun_failed_jobs.side_effect = None    # GitHub accepts the rerun...
        self.ship()
        self.runs[10].update(run_attempt=2)             # ...then refuses to start it
        self.billing_stops(10)
        self.allowance_returns(10)
        self.runs[10].update(run_attempt=3)
        self.assert_real_failure_is_charged(before=0)
        self.assertEqual(self.pushes, [])

    def test_billing_stop_after_a_refused_rerun_wait_changes_to_the_billing_wait(self):
        self.hold_refused()
        self.runs[10].update(run_attempt=2)             # rerun by hand, never started
        self.gh.rerun_failed_jobs.reset_mock()
        expire_waits(self.led)
        self.billing_stops(10)
        self.allowance_returns(10)
        self.runs[10].update(run_attempt=3)
        self.assert_real_failure_is_charged(before=0)
        self.gh.rerun_failed_jobs.assert_not_called()

    def test_unchanged_head_at_attempt_limit_reruns_with_sibling_workflow(self):
        # A no-change build (or /mahler go) returns the same red head to shipping.
        self.led.upsert_item("x", 5, pr=88, attempts=2)
        self.led.create_run(project="x", number=5, role="build", platform="claude",
                            epoch=1, status="done", outcome="DONE no change")
        self.gh.required_checks = {"checks"}
        self.gh.rollup = [{"name": "checks", "conclusion": "FAILURE",
                          "detailsUrl": "https://github.com/o/r/actions/runs/10/job/100"}]
        client = gh_module.GH("o/r")
        failed = {"id": 10, "head_sha": "abc123", "workflow_id": 8,
                  "run_attempt": 1, "status": "completed", "conclusion": "failure"}
        def reply(method, path, payload=None):
            if path.startswith("actions/runs?"):
                return {"total_count": 2, "workflow_runs": [
                    failed, {**failed, "id": 11, "conclusion": "success"}]}
            return {"total_count": 1, "jobs": [{"name": "checks", "conclusion": "failure"}]}
        self.gh.ci_retry_runs = client.ci_retry_runs
        self.gh.rerun_failed_jobs = mock.Mock()
        self.gh.actions_run = mock.Mock(return_value=failed)
        start = self.patch_start()
        with mock.patch.object(client, "_api_json", side_effect=reply):
            self.ship()
            self.ship()  # The old red observation cannot spend another attempt.
        self.gh.rerun_failed_jobs.assert_called_once_with(10)
        self.assertEqual((self.item()["state"], self.item()["attempts"]), ("verifying", 2))
        start.assert_not_called()

    # mahler#1530: cancelled-only CI is rerun by the conductor, never charged.
    def cancelled_setup(self, rollup=None):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = rollup or [{
            "name": "verify", "status": "COMPLETED", "conclusion": "CANCELLED",
            "detailsUrl": "https://github.com/o/r/actions/runs/42/job/7"}]
        self.gh.rerun_run = mock.Mock()
        self.run42 = {"id": 42, "head_sha": "abc123", "run_attempt": 1,
                      "status": "completed", "conclusion": "cancelled"}
        self.gh.actions_run = mock.Mock(side_effect=lambda run_id: dict(self.run42))
        return "ci-cancel:x#5:88:abc123"

    def cancel_again(self):
        """The requested rerun ran and was cancelled again."""
        self.run42["run_attempt"] += 1

    def test_cancelled_ci_reruns_without_fix_run_or_attempt(self):
        key = self.cancelled_setup()
        start = self.patch_start()
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
            self.gh.rerun_run.assert_called_once_with(42)
            rec = json.loads(self.led.get_kv(key))
            self.assertEqual(rec["reruns"][0]["runs"], [{"id": 42, "attempt": 1}])
            self.assertEqual(self.item()["state"], "verifying")
            self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)  # restart
            self.ship()  # the new attempt has not shown up yet: no second POST
            self.gh.rerun_run.assert_called_once_with(42)
            self.cancel_again()
            self.ship()
            self.assertEqual(self.gh.rerun_run.call_count, 2)
            self.cancel_again()
            self.ship()  # budget spent: wait, never a fix run
            self.assertEqual(self.gh.rerun_run.call_count, 2)
            red.assert_not_called()
        start.assert_not_called()
        self.assertEqual((self.item()["attempts"], self.item()["esc_fails"]), (0, 0))
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.wait_record()["cause"], "ci_cancelled")
        self.assertIn("not a code failure", self.wait_record()["reason"])

    def test_cancelled_ci_grace_elapsed_counts_the_rerun(self):
        self.cancelled_setup()
        self.ship()
        self.led.clock = lambda: NOW + timedelta(minutes=ship.RERUN_ATTEMPT_GRACE_MINUTES)
        self.ship()  # GitHub never showed a new attempt: the request still counts
        self.assertEqual(self.gh.rerun_run.call_count, 2)

    def test_cancelled_ci_wait_wakes_with_one_more_rerun_and_keeps_backstop(self):
        key = self.cancelled_setup()
        start = self.patch_start()
        for _ in range(ship.CANCELLED_RERUN_LIMIT):
            self.ship()
            self.cancel_again()
        self.ship()
        first = self.wait_record()
        self.assertEqual(first["checks"], 0)
        expire_waits(self.led)
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            waits.recheck(self.ctx, "x")
        self.assertEqual(self.item()["state"], "verifying")
        self.assertEqual(json.loads(self.led.get_kv(key))["limit"],
                         ship.CANCELLED_RERUN_LIMIT + 1)
        self.ship()
        self.assertEqual(self.gh.rerun_run.call_count, ship.CANCELLED_RERUN_LIMIT + 1)
        self.cancel_again()
        self.ship()
        again = self.wait_record()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(again["since"], first["since"])  # backstop clock not reset
        self.assertEqual(again["checks"], 1)
        start.assert_not_called()
        self.assertEqual(self.item()["attempts"], 0)
        self.led.clock = lambda: NOW + timedelta(
            hours=self.ctx.policy("x")["wait_escalate_hours"] + 1)
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"):
            waits.recheck(self.ctx, "x")
        self.assertEqual(self.item()["state"], "needs_you")

    def test_superseded_cancelled_rollups_resume_and_merge_on_due_wake(self):
        pairs = [
            (253, 309, "2026-12-02T08:42:34Z", "2026-12-02T08:42:38Z", 3091),
            (263, 286, "2026-12-02T02:23:35Z", "2026-12-02T02:23:39Z", 2861),
            (282, 310, "2026-12-02T09:54:18Z", "2026-12-02T09:54:21Z", 3101),
            (308, 316, "2026-12-02T11:36:04Z", "2026-12-02T11:36:09Z", 3161),
        ]
        sha = self.gh.head_sha
        self.led.set_state("x", 5, "parked")
        for number, pr, *_ in pairs:
            self.led.upsert_item("x", number, pr=pr, state="verifying")
            waits.hold(self.led, "x", number, "ci_cancelled",
                       "CI was cancelled before it could report",
                       resume="verifying", wake={"sha": sha})
            self.led.set_kv(f"ci-cancel:x#{number}:{pr}:{sha}", json.dumps({
                "reruns": [{"runs": [{"id": number * 10, "attempt": 1}]}],
                "limit": 1,
            }))

        expire_waits(self.led)
        waits.recheck(self.ctx, "x")
        self.assertTrue(all(self.led.item("x", number)["state"] == "verifying"
                            for number, *_ in pairs))
        start = self.patch_start()
        for number, pr, old_created, new_created, run in sorted(pairs):
            def execution(conclusion, run_id, created):
                return {
                    "name": "verify", "status": "COMPLETED",
                    "conclusion": conclusion,
                    "detailsUrl": f"https://github.com/x/y/actions/runs/{run_id}/job/1",
                    "_mahler_execution": {
                        "provider": "github.com", "repository": "x/y",
                        "workflow_id": 7, "head_sha": sha,
                        "created_at": created, "run_id": run_id, "run_attempt": 1,
                    },
                }

            self.gh.rollup = [
                execution("CANCELLED", run, old_created),
                {"context": "Cloudflare Pages", "state": "SUCCESS"},
                execution("SUCCESS", run + 1, new_created),
            ]
            self.gh.view_state = "OPEN"
            self.ship()
            self.assertEqual(self.led.item("x", number)["state"], "shipped")
            self.assertEqual(self.led.item("x", number)["attempts"], 0)
            self.assertEqual(self.gh.merged[-1], pr)

        self.assertEqual(self.gh.merged, [309, 286, 310, 316])
        self.assertFalse(any(self.led.get_kv(
            f"wait:x#{number}") for number, *_ in pairs))
        self.assertFalse(hasattr(self.gh, "rerun_run"))
        start.assert_not_called()

    def test_new_head_gets_a_fresh_cancelled_budget(self):
        self.cancelled_setup()
        for _ in range(ship.CANCELLED_RERUN_LIMIT):
            self.ship()
            self.cancel_again()
        self.ship()
        self.assertEqual(self.item()["state"], "waiting")
        self.led.set_state("x", 5, "verifying")
        self.gh.head_sha = self.run42["head_sha"] = "def456"
        self.ship()
        self.assertEqual(self.gh.rerun_run.call_count, ship.CANCELLED_RERUN_LIMIT + 1)
        self.assertTrue(self.led.get_kv("ci-cancel:x#5:88:def456"))

    def test_cancelled_plus_real_failure_still_starts_a_fix(self):
        self.cancelled_setup(rollup=[
            {"name": "verify", "conclusion": "CANCELLED",
             "detailsUrl": "https://github.com/o/r/actions/runs/42/job/7"},
            {"name": "lint", "conclusion": "FAILURE",
             "detailsUrl": "https://github.com/o/r/actions/runs/43/job/8"}])
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
        red.assert_called_once()
        self.gh.rerun_run.assert_not_called()

    def test_cancelled_optional_check_does_not_matter_when_required_green(self):
        self.gh.required_checks = {"verify"}
        self.cancelled_setup(rollup=[
            {"name": "verify", "conclusion": "SUCCESS"},
            {"name": "extra", "conclusion": "CANCELLED",
             "detailsUrl": "https://github.com/o/r/actions/runs/42/job/7"}])
        with mock.patch.object(ship, "_review_gate") as gate:
            self.ship()
        gate.assert_called_once()
        self.gh.rerun_run.assert_not_called()

    def test_cancelled_external_check_waits_without_rerun_or_charge(self):
        self.cancelled_setup(rollup=[{"context": "ci/external", "state": "CANCELLED"}])
        start = self.patch_start()
        self.ship()
        self.gh.rerun_run.assert_not_called()
        start.assert_not_called()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.wait_record()["cause"], "ci_cancelled")
        self.assertEqual(self.item()["attempts"], 0)

    def test_cancelled_rerun_refused_waits_and_does_not_repost(self):
        self.cancelled_setup()
        self.gh.rerun_run.side_effect = gh_module.GHError("gh api --method POST: HTTP 403")
        with mock.patch.object(ship, "_red_ci") as red:
            ping = self.ship()
        red.assert_not_called()
        self.gh.rerun_run.assert_called_once_with(42)
        self.assertEqual(self.item()["state"], "waiting")
        self.assertTrue(any("rerun refused" in c.args[0] for c in ping.call_args_list))

    def test_cancelled_rerun_lost_response_is_not_replayed(self):
        key = self.cancelled_setup()
        self.gh.rerun_run.side_effect = gh_module.GHError("response lost")
        self.ship()
        self.gh.rerun_run.side_effect = None
        self.ship()  # reserved before the POST: reconcile, never repeat
        self.gh.rerun_run.assert_called_once_with(42)
        self.assertEqual(len(json.loads(self.led.get_kv(key))["reruns"]), 1)
        self.assertEqual(self.item()["state"], "verifying")

    def test_ci_rerun_stale_pending_green_keeps_review_gate(self):
        key = self.retry_setup()
        start = self.patch_start()
        self.ship()
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)  # restart: only durable state survives
        self.ship()  # second workflow still has its old attempt
        self.assertEqual(self.gh.rerun_failed_jobs.call_count, 2)
        self.gh.actions_run.return_value.update(run_attempt=3, status="in_progress")
        self.ship()
        self.gh.actions_run.return_value.update(status="completed", conclusion="success")
        self.ship()  # old rollup must not launch a fix
        start.assert_not_called()
        self.assertEqual((self.item()["attempts"], self.item()["esc_fails"]), (0, 0))
        self.gh.rollup = [{"state": "SUCCESS"}]
        with mock.patch.object(ship, "_review_gate") as gate:
            self.ship()
        gate.assert_called_once()
        self.assertTrue(json.loads(self.led.get_kv(key))["done"])
        self.assertEqual(self.gh.merged, [])

    def assert_unmatched_failure_starts_fix(self, unmatched):
        key = self.retry_setup()
        self.gh.rollup.append(unmatched)
        start = self.patch_start()
        self.ship()
        start.assert_not_called()
        self.gh.actions_run.return_value.update(run_attempt=3, conclusion="success")
        self.gh.rollup = [unmatched]
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.ship()
        start.assert_called_once()
        self.assertEqual((self.item()["attempts"], self.item()["esc_fails"]), (1, 1))
        self.assertTrue(json.loads(self.led.get_kv(key))["done"])
        self.ship()
        start.assert_called_once()
        self.assertEqual(self.gh.rerun_failed_jobs.call_count, 2)
        self.assertEqual(self.gh.merged, [])

    def test_ci_rerun_success_with_unmatched_workflow_starts_normal_fix(self):
        self.assert_unmatched_failure_starts_fix({
            "conclusion": "FAILURE",
            "detailsUrl": "https://github.com/o/r/actions/runs/12/job/101"})

    def test_ci_rerun_success_with_external_failure_starts_normal_fix(self):
        self.assert_unmatched_failure_starts_fix({
            "state": "FAILURE", "targetUrl": "https://external.example/check"})

    def test_ci_rerun_terminal_red_dedup_and_new_head(self):
        key = self.retry_setup()
        start = self.patch_start()
        self.ship()
        self.gh.actions_run.return_value.update(run_attempt=3)
        self.ship()
        start.assert_called_once()
        self.assertEqual((self.item()["attempts"], self.item()["esc_fails"]), (1, 1))
        self.led.release("x", 5)
        self.led.set_state("x", 5, "verifying", "re-shipped")
        self.led.set_kv("red:x#5:88:abc123", None)
        self.led.set_kv("red:x#5:88:abc123:charged", None)
        with mock.patch.object(ship, "_red_ci"):
            self.ship()
        self.assertEqual(self.gh.rerun_failed_jobs.call_count, 2)
        self.gh.head_sha = "new-head"
        self.ship()
        self.assertEqual(self.gh.rerun_failed_jobs.call_count, 4)

    def test_ci_rerun_post_403_notifies_and_starts_fix_run_next_tick(self):
        self.retry_setup()
        self.gh.rerun_failed_jobs.side_effect = gh_module.GHError(
            "gh api --method POST: gh: Resource not accessible by integration (HTTP 403)"
        )
        start = self.patch_start()
        ping = self.ship()
        start.assert_not_called()
        self.assertEqual(self.item()["state"], "verifying")
        rerun_pings = [c for c in ping.call_args_list if "Actions: write" in str(c)]
        self.assertEqual(len(rerun_pings), 1)

        ping2 = self.ship()
        start.assert_called_once()
        self.assertEqual(start.call_args.kwargs["fix_reason"], "ci")
        self.assertNotEqual(self.item()["state"], "needs_you")
        rerun_pings2 = [c for c in ping2.call_args_list if "Actions: write" in str(c)]
        self.assertEqual(len(rerun_pings2), 0)

    def test_ci_rerun_403_ping_throttled_per_project_per_day(self):
        self.retry_setup()
        self.gh.rerun_failed_jobs.side_effect = gh_module.GHError("HTTP 403")
        ping = self.ship()
        self.assertEqual(len([c for c in ping.call_args_list if "Actions: write" in str(c)]), 1)

        self.led.upsert_item("x", 6, pr=89, state="verifying")
        ping2 = self.ship()
        self.assertEqual(len([c for c in ping2.call_args_list if "Actions: write" in str(c)]), 0)

        self.led.clock = lambda: NOW + timedelta(days=1, seconds=1)
        key = "ci-rerun:x#5:88:abc123"
        self.led.set_kv(key, None)
        ping3 = self.ship()
        self.assertEqual(len([c for c in ping3.call_args_list if "Actions: write" in str(c)]), 1)

    def test_ci_rerun_post_permanent_error_404_or_422_starts_fix_run_next_tick_without_permission_ping(self):
        for code in ("HTTP 404", "HTTP 422"):
            with self.subTest(code=code):
                key = self.retry_setup()
                self.gh.rerun_failed_jobs.side_effect = gh_module.GHError(f"gh api --method POST: {code}")
                start = self.patch_start()
                ping = self.ship()
                start.assert_not_called()
                self.assertEqual(len([c for c in ping.call_args_list if "Actions: write" in str(c)]), 0)
                self.ship()
                start.assert_called_once()
                self.assertNotEqual(self.item()["state"], "needs_you")
                self.led.release("x", 5)
                self.led.set_state("x", 5, "verifying", "re-test")
                self.led.set_kv("red:x#5:88:abc123", None)
                self.led.set_kv("red:x#5:88:abc123:charged", None)
                self.led.set_kv("ci-rerun:x#5:88:abc123", None)

    def test_ci_rerun_requested_attempt_never_advances_starts_fix_after_grace_period(self):
        self.retry_setup()
        self.gh.actions_run = mock.Mock(return_value={"head_sha": "abc123", "run_attempt": 1,
                                                      "status": "completed", "conclusion": "failure"})
        start = self.patch_start()
        self.ship()
        start.assert_not_called()
        self.assertEqual(self.item()["state"], "verifying")

        self.led.clock = lambda: NOW + timedelta(minutes=2)
        self.ship()
        start.assert_not_called()
        self.assertEqual(self.item()["state"], "verifying")

        self.led.clock = lambda: NOW + timedelta(minutes=6)
        self.ship()
        start.assert_called_once()
        self.assertEqual(start.call_args.kwargs["fix_reason"], "ci")
        self.assertNotEqual(self.item()["state"], "needs_you")

    def test_ci_rerun_uncertain_post_reconciles_and_times_out(self):
        self.retry_setup()
        self.gh.rerun_failed_jobs.side_effect = gh_module.GHError("response lost")
        self.ship()
        self.gh.rerun_failed_jobs.side_effect = None
        self.ship()
        self.assertEqual(self.gh.rerun_failed_jobs.call_count, 2)
        self.ship()
        self.assertEqual(self.gh.rerun_failed_jobs.call_count, 2)
        self.gh.actions_run.return_value.update(run_attempt=3, status="in_progress")
        self.led.clock = lambda: NOW + timedelta(days=1)
        self.ship()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.wait_record()["cause"], "ci_stalled")
        self.assertEqual(self.item()["attempts"], 0)

    def test_ci_rerun_lost_response_then_completed_attempt_is_not_reposted(self):
        key = self.retry_setup()
        self.gh.rerun_failed_jobs.side_effect = gh_module.GHError("response lost")
        self.ship()
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh.rerun_failed_jobs.side_effect = None
        self.gh.actions_run.return_value.update(run_attempt=3, conclusion="success")
        self.ship()  # reconcile first request; request second workflow
        self.gh.rollup = [{"state": "SUCCESS"}]
        with mock.patch.object(ship, "_review_gate") as gate:
            self.ship()
        gate.assert_called_once()
        self.assertTrue(json.loads(self.led.get_kv(key))["done"])
        self.assertEqual(self.gh.rerun_failed_jobs.call_args_list, [mock.call(10), mock.call(11)])
        self.assertEqual(self.item()["attempts"], 0)

    def test_ci_rerun_dry_run_has_no_mutation(self):
        key = self.retry_setup()
        self.ctx.dry_run = True
        self.ship()
        self.gh.rerun_failed_jobs.assert_not_called()
        self.assertIsNone(self.led.get_kv(key))

    def test_red_ci_pings_once_and_starts_a_fix_run(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{"state": "FAILURE"}]
        self.gh.head_sha = "red1"
        start = self.patch_start()
        ping = self.ship()
        start.assert_called_once()
        self.assertEqual(start.call_args.kwargs["fix_reason"], "ci")
        (it, role) = start.call_args[0][2:4]
        self.assertEqual((it["branch"], role), ("mahler/5-x", "fix"))
        self.assertEqual(self.item()["state"], "working")        # the fix run's lease
        self.assertEqual(self.item()["attempts"], 1)             # a red cycle counts
        self.assertEqual(self.led.lease("x", 5)["holder"], "run:14")
        body = self.gh.comments[-1]
        self.assertIn("fix run", body)
        self.assertTrue(body.startswith("<!-- mahler:agent -->"))
        ping.assert_called_once()
        self.assertEqual(ping.call_args[0][0], "CI red — x #5")

    def test_pr_body_only_ci_failure_updates_body_and_reruns_without_attempt_charge(self):
        self.led.upsert_item("x", 5, state="working", pr=88, attempts=1, esc_fails=1,
                             branch="mahler/5-x")
        run_id = self.led.create_run(project="x", number=5, role="fix",
                                     platform="claude", epoch=1, status="running")
        cycle = f"red:x#5:88:{self.gh.head_sha}"
        before = {"attempts": 0, "esc_tier": 0, "esc_fails": 0}
        after = {"attempts": 1, "esc_tier": 0, "esc_fails": 1}
        self.led.set_kv(cycle, iso(NOW))
        self.led.set_kv(cycle + ":before", json.dumps(before))
        self.led.set_kv(cycle + ":charged", "1")
        self.led.set_kv(f"ci-fix:{run_id}", json.dumps({
            "cycle": cycle, "before": before, "after": after}))
        self.led.claim("x", 5, f"run:{run_id}", "auto", 30,
                       platform="claude", run_id=run_id)
        run_dir = Path(self.tmp, "run")
        run_dir.mkdir()
        log_path = run_dir / "agent.log"
        log_path.write_text("## Manual steps for the owner\nNone\nSTATUS: DONE supplied the required PR section\n")
        (run_dir / "exit").write_text("0\n")
        (run_dir / "pr-body.md").write_text(
            "## Existing tests changed (and why)\n- test_old.py: updated coverage")
        run = dict(self.led.run(run_id))
        run.update(log_path=str(log_path), status_path=str(run_dir / "exit"),
                   worktree=self.tmp, branch="mahler/5-x", stop_reason=None)
        with mock.patch.object(runner, "snapshot", return_value={
                "ref": "mahler/snapshot/5-run1", "sha": self.gh.head_sha,
                "ahead": 1, "stat": "1 file"}), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, run)
        self.gh.existing_pr = 88

        self.gh.rollup = [{
            "name": "checks", "conclusion": "FAILURE",
            "detailsUrl": "https://github.com/x/y/actions/runs/123/job/456",
        }]
        self.gh.job_logs = (
            "Existing tests changed without an explanation naming each file.\n"
            "Explain each changed test under 'Existing tests changed (and why)' "
            "in the PR body, or revert the test change."
        )

        def push_trigger(gh, path, branch, head):
            self.assertEqual((path, branch, head), (self.tmp, "mahler/5-x", "abc123"))
            self.gh.head_sha = "new-sha"
            self.gh.pushed.append((branch, "new-sha"))
            return "new-sha"

        with mock.patch.object(ship, "_push_empty_commit_for_rerun", side_effect=push_trigger), \
                mock.patch.object(ship, "start") as start:
            self.ship()
            self.ship()
            self.assertIsNotNone(self.led.get_kv("pr-body-rerun:x#5:88"))
            self.gh.actions_run = mock.Mock(return_value={
                "run_attempt": 2, "status": "in_progress"})
            self.ship()

        start.assert_not_called()
        self.assertEqual(self.gh.edited_bodies[0][0], 88)
        self.assertIn("## Existing tests changed (and why)", self.gh.view_body)
        self.assertEqual(self.gh.pushed, [
            ("mahler/5-x", "mahler/snapshot/5-run1"), ("mahler/5-x", "new-sha")])
        self.assertFalse(getattr(self.gh, "rerun_jobs", []))
        self.assertEqual(self.item()["attempts"], 0)
        self.assertEqual(self.item()["state"], "verifying")

    def test_pending_pr_body_is_delivered_before_merged_shipment(self):
        addition = "## Commits ported\n- abc123"
        for path in ("watch", "open"):
            for forbidden in (False, True):
                with self.subTest(path=path, forbidden=forbidden):
                    self.gh = FakeGH()
                    self.gh.view_state = "MERGED"
                    self.led.upsert_item("x", 5, pr=88)
                    self.led.set_kv("pr-body:x#5", addition)
                    if forbidden:
                        self.gh.pr_edit_body = mock.Mock(side_effect=gh_module.GHError("HTTP 403"))
                    with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                            mock.patch.object(ship, "_ship_lease", return_value=True), \
                            mock.patch.object(ship, "_shipped") as shipped:
                        if path == "watch":
                            ship._watch_pr(self.ctx, "x", self.item(), 88)
                        else:
                            ship._open_pr(self.ctx, "x", self.item(), self.gh,
                                          self.cfg["projects"]["x"])
                    shipped.assert_called_once()
                    self.assertIsNone(self.led.get_kv("pr-body:x#5"))
                    if forbidden:
                        self.assertTrue(any(addition in c for c in self.gh.comments))
                        self.assertNotIn(addition, shipped.call_args.args[5]["body"])
                    else:
                        self.assertIn(addition, shipped.call_args.args[5]["body"])

    def test_pr_body_and_manual_steps_are_redacted_on_create_and_edit(self):
        from mahler import redact
        registered = "registered-secret-value-456"
        redact.register(registered)
        self.addCleanup(redact._REGISTERED.discard, registered)
        ghp = "ghp_" + "b" * 36
        for mode in ("create", "edit"):
            with self.subTest(mode=mode):
                self.gh = FakeGH()
                self.led.upsert_item("x", 5, state="verifying",
                                     manual_steps=f"1. use {registered}",
                                     branch="mahler/snapshot/5-run7")
                self.led.set_kv("pr-body:x#5", f"## Evidence\n{ghp}")
                if mode == "edit":
                    self.led.upsert_item("x", 5, pr=88)
                    self.gh.pr_for_head = lambda branch: 88
                self.ship()
                written = (self.gh.created[0][3] if mode == "create"
                           else self.gh.edited_bodies[-1][1])
                self.assertNotIn(ghp, written)
                self.assertNotIn(registered, written)
                self.assertIn(redact.MARK, written)

    def test_open_existing_pr_forbidden_edit_posts_pending_section(self):
        self.led.upsert_item("x", 5, pr=88)
        self.led.set_kv("pr-body:x#5", "## Evidence\nDetails")
        self.gh.existing_pr = 88
        self.gh.pr_edit_body = mock.Mock(side_effect=gh_module.GHError("HTTP 403"))
        ship._open_pr(self.ctx, "x", self.item(), self.gh, self.cfg["projects"]["x"])
        self.assertTrue(any("## Evidence\nDetails" in c for c in self.gh.comments))
        self.assertIsNone(self.led.get_kv("pr-body:x#5"))
        self.assertEqual(self.item()["state"], "verifying")

    def test_pr_body_fresh_push_uses_updated_body_and_new_head(self):
        repo = Path(self.tmp, "repo")
        remote = Path(self.tmp, "remote.git")
        subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)

        def git(*args):
            return subprocess.run(["git", "-C", str(repo), *args], check=True,
                                  capture_output=True, text=True).stdout.strip()

        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.com")
        git("remote", "add", "origin", str(remote))
        git("commit", "--allow-empty", "-m", "initial")
        old_sha = git("rev-parse", "HEAD")
        git("push", "origin", f"HEAD:refs/heads/mahler/5-x")
        self.cfg["projects"]["x"]["path"] = str(repo)
        self.gh.head_sha = old_sha
        self.led.upsert_item("x", 5, pr=88)
        self.led.set_kv("pr-body:x#5",
                        "## Existing tests changed (and why)\n- test_old.py: updated coverage")
        self.gh.rollup = [{
            "name": "checks", "conclusion": "FAILURE",
            "detailsUrl": "https://github.com/x/y/actions/runs/123/job/456",
        }]
        self.gh.job_logs = ("Existing tests changed without an explanation naming each file.\n"
                            "Explain each changed test under 'Existing tests changed (and why)' "
                            "in the PR body, or revert the test change.")
        event_body = self.gh.view_body
        real_gh = gh_module.GH("x/y")
        self.gh._git = real_gh._git
        events = []

        def push(path, branch, ref, **kwargs):
            sha = real_gh.push_branch(path, branch, ref, **kwargs)
            self.gh.head_sha = sha
            events.append(self.gh.view_body)
            return sha

        self.gh.push_branch = mock.Mock(side_effect=push)
        self.gh.rerun_failed_jobs = mock.Mock()
        with mock.patch.object(ship, "start") as start:
            self.ship()
            new_sha = self.gh.head_sha
            self.assertNotEqual(new_sha, old_sha)
            self.assertEqual(git("rev-parse", f"{new_sha}^"), old_sha)
            self.assertEqual(git("rev-parse", f"{new_sha}^{{tree}}"),
                             git("rev-parse", f"{old_sha}^{{tree}}"))
            self.assertNotIn("## Existing tests changed (and why)", event_body)
            self.assertIn("## Existing tests changed (and why)", events[0])
            self.assertEqual(self.gh.pr_view(88)["body"], events[0])
            pending = json.loads(self.led.get_kv("pr-body-rerun:x#5:88"))
            self.assertEqual(pending["sha"], new_sha)
            self.assertEqual(pending["checks"], ["checks"])
            self.ship()  # old check results can still be returned briefly
            start.assert_not_called()
            old_rollup = self.gh.rollup
            self.gh.rollup = [{"name": "checks", "status": "IN_PROGRESS"}]
            self.ship()
            self.gh.rollup = old_rollup
            self.ship()
            start.assert_not_called()
            self.gh.rollup = [{"name": "checks", "conclusion":
                               "SUCCESS" if "## Existing tests changed (and why)" in events[0]
                               else "FAILURE",
                               "detailsUrl": "https://github.com/x/y/actions/runs/124/job/457"}]
            with mock.patch.object(ship, "_review_gate") as gate:
                self.ship()
            gate.assert_called_once()
        self.gh.push_branch.assert_called_once()
        self.gh.rerun_failed_jobs.assert_not_called()
        with self.assertRaisesRegex(gh_module.GHError, "PR branch changed"):
            ship._push_empty_commit_for_rerun(real_gh, str(repo), "mahler/5-x", old_sha)
        self.assertEqual(git("ls-remote", "origin", "refs/heads/mahler/5-x").split()[0],
                         new_sha)

    def test_pr_body_fresh_run_must_appear_before_review(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.head_sha = "new-sha"
        self.led.set_kv("pr-body-rerun:x#5:88", json.dumps({
            "sha": "new-sha", "previous_sha": "old-sha",
            "runs": [{"id": 123, "attempt": 1}], "checks": ["checks"],
            "since": iso(NOW)}))
        with mock.patch.object(ship, "_review_gate") as gate:
            for rollup in (
                    [],
                    [{"name": "other", "conclusion": "SUCCESS",
                      "detailsUrl": "https://github.com/x/y/actions/runs/125/job/1"}],
                    [{"name": "checks", "conclusion": "SUCCESS",
                      "detailsUrl": "https://github.com/x/y/actions/runs/123/job/456"}]):
                with self.subTest(rollup=rollup):
                    self.gh.rollup = rollup
                    self.ship()
                    gate.assert_not_called()
                    self.assertIsNotNone(self.led.get_kv("pr-body-rerun:x#5:88"))
            self.led.clock = lambda: NOW + timedelta(minutes=6)
            self.gh.rollup = []
            self.ship()
            gate.assert_not_called()
            self.assertIsNotNone(self.led.get_kv("pr-body-rerun:x#5:88"))
            self.gh.rollup = [{
                "name": "checks", "conclusion": "SUCCESS",
                "detailsUrl": "https://github.com/x/y/actions/runs/124/job/457"}]
            self.ship()
            gate.assert_called_once()
            self.assertIsNone(self.led.get_kv("pr-body-rerun:x#5:88"))

    def test_pr_body_fresh_failure_is_not_mistaken_for_stale_red(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.head_sha = "new-sha"
        self.gh.rollup = [{
            "name": "checks", "conclusion": "FAILURE",
            "detailsUrl": "https://github.com/x/y/actions/runs/124/job/456",
        }]
        self.gh.job_logs = ("Explain each changed test under "
                            "'Existing tests changed (and why)' in the PR body.")
        self.gh.view_body += "\n## Existing tests changed (and why)\nupdated"
        self.led.set_kv("pr-body-rerun:x#5:88", json.dumps({
            "sha": "new-sha", "previous_sha": "old-sha",
            "runs": [{"id": 123, "attempt": 1}], "since": iso(NOW)}))
        self.led.set_kv("pr-body-rerun-done:x#5:88:new-sha", "1")
        start = self.patch_start()
        self.ship()
        start.assert_called_once()
        self.assertIsNone(self.led.get_kv("pr-body-rerun:x#5:88"))

    def test_missing_pr_body_section_can_start_fix_at_attempt_limit(self):
        self.led.upsert_item("x", 5, pr=88, attempts=2)
        self.gh.rollup = [{
            "name": "checks", "conclusion": "FAILURE",
            "detailsUrl": "https://github.com/x/y/actions/runs/123/job/456",
        }]
        self.gh.job_logs = (
            "##[error]Existing tests changed without an explanation naming each file.\n"
            "Explain each changed test under 'Existing tests changed (and why)' "
            "in the PR body, or revert the test change.\n"
            "##[error]Process completed with exit code 1."
        )
        start = self.patch_start()

        self.ship()

        start.assert_called_once()
        self.assertEqual(start.call_args.kwargs["fix_reason"], "ci")
        # The provisional charge is refunded when the supplied section is
        # merged and CI is rerun (covered by the end-to-end test above).
        self.assertEqual(self.item()["attempts"], 3)
        self.assertEqual(self.item()["state"], "working")

    def _assert_inaccessible_failed_logs_fall_back_to_red_ci_fix(self, status):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{
            "name": "checks", "conclusion": "FAILURE",
            "detailsUrl": "https://github.com/x/y/actions/runs/123/job/456",
        }]
        self.gh.failed_job_logs = mock.Mock(side_effect=gh_module.GHError(
            f"failed to get run log: HTTP {status}"))
        start = self.patch_start()

        self.ship()

        start.assert_called_once()
        self.assertEqual(start.call_args.kwargs["fix_reason"], "ci")
        self.assertEqual(self.item()["attempts"], 1)
        self.assertEqual(self.item()["state"], "working")

    def test_forbidden_failed_logs_fall_back_to_ordinary_red_ci_fix(self):
        self._assert_inaccessible_failed_logs_fall_back_to_red_ci_fix(403)

    def test_expired_failed_logs_fall_back_to_ordinary_red_ci_fix(self):
        self._assert_inaccessible_failed_logs_fall_back_to_red_ci_fix(404)

    def test_red_ci_ping_is_not_repeated_per_sha(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{"state": "FAILURE"}]
        self.gh.head_sha = "red1"
        self.ship()
        self.led.set_state("x", 5, "verifying", "launch wait over")   # failed launches now wait
        self.ship()
        self.led.set_state("x", 5, "verifying", "launch wait over")
        self.gh.head_sha = "red2"          # the fix pushed, CI failed again
        p3 = self.ship()
        reds = [c for c in p3.call_args_list if c[0][0] == "CI red — x #5"]
        self.assertEqual(len(reds), 1)     # once per failing head SHA

    def test_red_ci_with_no_free_slot_waits_for_the_next_tick(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{"state": "FAILURE"}]
        with mock.patch.object(platforms, "available", return_value=False):
            self.ship()
        self.assertEqual(self.item()["state"], "verifying")     # unchanged, retried next tick
        self.assertIsNone(self.led.lease("x", 5))

    def test_legacy_capacity_pauses_recover_only_when_route_returns(self):
        for role, question in (
            ("fix", "No fix run could start for PR #88 after 120 minutes: no platform"),
            ("review", "Review waiting — PR #88 is CI-green but no review could start "
                       "for over 120 minutes: no platform"),
        ):
            with self.subTest(role=role):
                self.led.set_kv("capacity-stranded-migrated:x", "")
                self.led.set_state("x", 5, "needs_you", pr=88, question=question)
                self.led.set_kv("wait:x#5", "")
                self.led.now = lambda: NOW
                with mock.patch.object(platforms, "available", return_value=False):
                    self.ship()
                self.assertEqual(self.item()["state"], "waiting")
                record = json.loads(self.led.get_kv("wait:x#5"))
                self.assertEqual((record["cause"], record["wake"]), ("capacity", {"role": role}))
                self.assertFalse(self.led.get_kv("capacity-stranded:x#5"))
                self.led.now = lambda: NOW + timedelta(minutes=16)
                with mock.patch.object(platforms, "available", return_value=False):
                    self.ship()
                self.assertEqual(self.item()["state"], "waiting")
                # The wake check, not the user-facing text, decides when the route is back.
                self.led.now = lambda: NOW + timedelta(minutes=47)
                self.fresh_usage()      # routing ignores samples older than 5 minutes
                with mock.patch.object(ship, "_ship_item") as ordinary:
                    self.ship()
                self.assertEqual(self.item()["state"], "verifying")
                self.assertIsNone(self.item()["question"])
                self.assertEqual(self.item()["options"], "[]")
                ordinary.assert_called_once()

    def test_new_capacity_escalation_waits_and_recovers(self):
        self.led.upsert_item("x", 5, pr=88)
        ship.migrate_capacity_waits(self.ctx, "x")
        with mock.patch.object(self.ctx, "ping") as ping:
            ship._capacity_wait(self.ctx, "x", self.item(), "reviewfix-status:x#5",
                                "cycle", "no route", "fix", ([], None, None), 2)
        ping.assert_not_called()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.wait_record()["wake"], {"role": "fix"})
        with mock.patch.object(ship, "_ship_item"):
            expire_waits(self.led)
            self.ship()
        self.assertEqual(self.item()["state"], "verifying")
        self.assertFalse(self.led.get_kv("reviewfix-status:x#5"))

    def test_capacity_recovery_preserves_decisions_and_later_pauses(self):
        self.led.set_state("x", 5, "needs_you", pr=88, question="Which product should we build?")
        with mock.patch.object(ship, "_ship_item") as ordinary:
            self.ship()
        ordinary.assert_not_called()
        self.assertEqual(self.item()["question"], "Which product should we build?")
        ship._mark_capacity_wait(self.led, "x", self.item(), "fix")
        self.led.now = lambda: NOW + timedelta(seconds=1)
        self.led.set_state("x", 5, "needs_you", question="Please supply credentials")
        self.ship()
        self.assertEqual(self.item()["state"], "needs_you")
        self.assertEqual(self.item()["question"], "Please supply credentials")
        self.assertFalse(self.led.get_kv("capacity-stranded:x#5"))

    def test_capacity_recovery_respects_review_independence(self):
        self.led.set_state("x", 5, "needs_you", pr=88, labels='["size:m"]')
        ship._mark_capacity_wait(self.led, "x", self.item(), "review")
        self.cfg["routing"]["review"] = ["agy-gemini"]
        with mock.patch.object(ship, "_code_source", return_value={"platform": "agy-gemini"}):
            self.ship()
        self.assertEqual(self.item()["state"], "waiting")
        self.cfg["routing"]["review"].append("agy-claude")
        with mock.patch.object(ship, "_code_source", return_value={"platform": "agy-gemini"}), \
                mock.patch.object(ship, "_ship_item"):
            expire_waits(self.led)
            self.ship()
        self.assertEqual(self.item()["state"], "verifying")

    def test_review_route_keeps_the_only_github_reader(self):
        # agy-gemini wrote an earlier head, claude the current one. agy-claude is
        # independent of both, but only agy-gemini can serve a needs:gh-read item.
        self.cfg["routing"]["review"] = ["agy-gemini", "agy-claude", "claude"]
        self.cfg["platforms"]["agy-gemini"]["reads_github"] = True
        for epoch, (role, platform) in enumerate((("build", "agy-gemini"), ("fix", "claude")), 1):
            self.led.create_run(project="x", number=5, role=role, platform=platform, epoch=epoch,
                                status="ended", outcome="DONE", branch=self.item()["branch"])
        for labels, exclude in (('["size:m"]', {"agy-gemini", "claude"}),
                                ('["size:m", "needs:gh-read"]', {"claude"})):
            with self.subTest(labels=labels):
                self.led.upsert_item("x", 5, labels=labels)
                self.assertEqual(ship._review_route(self.ctx, "x", self.item(), "abc123"),
                                 (None, "m", exclude))

    def test_waits_ignore_the_recovery_of_a_platform_that_cannot_read_github(self):
        soon, later = NOW + timedelta(hours=1), NOW + timedelta(hours=3)
        self.cfg["routing"]["review"] = ["agy-claude", "agy-gemini"]
        self.cfg["platforms"]["agy-gemini"]["reads_github"] = True
        self.led.record_usage("agy-claude", router.HOLD, 100, iso(soon))
        self.led.record_usage("agy-gemini", router.HOLD, 100, iso(later))
        for labels, retry in (('["size:m"]', soon), ('["size:m", "needs:gh-read"]', later)):
            with self.subTest(labels=labels):
                self.led.upsert_item("x", 5, pr=88, labels=labels)
                self.ship()
                self.assertEqual(json.loads(self.led.get_kv("review-wait:x#5"))["retry_at"],
                                 iso(retry))

    def test_fix_and_design_report_no_route_when_no_platform_reads_github(self):
        self.cfg["routing"].update(build=["claude"], plan=["claude"])
        self.led.record_usage("claude", router.HOLD, 100, iso(NOW + timedelta(hours=2)))
        view = self.gh.pr_view(88)
        launches = {
            "ci": lambda: ship._red_ci(self.ctx, "x", self.item(), 88, view),
            "review": lambda: ship._review_triggered_fix(
                self.ctx, "x", self.item(), 88, view, "blocking finding"),
            "design": lambda: ship._maybe_start_design(
                self.ctx, "x", self.item(), 88, view, "abc123", {}),
        }
        self.led.set_kv("reviewdrift:x#5:88", "1")
        for kind, launch in launches.items():
            for labels, state in (('["size:m"]', "capacity_wait"),
                                  ('["size:m", "needs:gh-read"]', "missing_tier")):
                with self.subTest(kind=kind, labels=labels):
                    self.led.upsert_item("x", 5, pr=88, state="verifying", labels=labels)
                    key = "design-wait:x#5" if kind == "design" else "reviewfix-status:x#5"
                    self.led.set_kv(key, "")
                    with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                            mock.patch.object(self.ctx, "ping"), \
                            mock.patch.object(ship, "_repeat_finding", return_value=None), \
                            mock.patch("mahler.review.round_number", return_value=2), \
                            mock.patch.object(ship, "start") as start:
                        launch()
                    start.assert_not_called()
                    wait = json.loads(self.led.get_kv(key))
                    self.assertEqual(wait["state"], state)
                    self.assertEqual(bool(wait["recovery_at"]), state == "capacity_wait")

    def test_capacity_recovery_waits_for_quota_and_required_fix_tier(self):
        self.cfg["routing"]["build"] = ["agy-gemini"]
        self.led.set_state("x", 5, "needs_you", pr=88, labels='["size:s"]',
                           title="Fix authentication", esc_tier=2)
        ship._mark_capacity_wait(self.led, "x", self.item(), "fix")
        self.led.record_usage("agy-gemini", "weekly", 100, iso(NOW + timedelta(hours=2)))
        self.ship()
        self.assertEqual(self.item()["state"], "waiting")
        self.led.record_usage("agy-gemini", "weekly", 10, iso(NOW + timedelta(hours=2)))
        with mock.patch.object(ship, "_ship_item"):
            expire_waits(self.led)
            self.ship()
        self.assertEqual(self.item()["state"], "verifying")

    def test_capacity_recovery_leaves_session_and_dry_run_alone(self):
        self.led.set_state("x", 5, "needs_you", pr=88)
        ship._mark_capacity_wait(self.led, "x", self.item(), "fix")
        self.ctx.dry_run = True
        self.ship()
        self.assertEqual(self.item()["state"], "needs_you")      # dry run leaves the marker alone
        self.ctx.dry_run = False
        self.led.claim("x", 5, "human", "session", 30)
        self.ship()
        self.assertEqual(self.item()["state"], "waiting")
        expire_waits(self.led)
        self.ship()
        self.assertEqual(self.item()["state"], "waiting")      # held by the session

    def test_review_capacity_wait_uses_its_own_backstop_and_resets_per_head(self):
        self.led.upsert_item("x", 5, pr=88, labels='["size:l"]')
        self.led.set_kv("review-pinged:x#5", "1")    # the 30-minute stall ping is tested separately
        now = [NOW]
        self.led.now = lambda: now[0]
        with mock.patch("mahler.router.pick_for_project", return_value=(None, [])):
            self.ship().assert_not_called()
            now[0] += timedelta(hours=3)
            self.ship().assert_not_called()
            self.assertEqual(self.item()["state"], "verifying")
            self.gh.head_sha = "def456"
            self.ship().assert_not_called()
            now[0] += timedelta(hours=23)
            self.ship().assert_not_called()
            now[0] += timedelta(hours=1)
            ping = self.ship()
            ping.assert_not_called()
            self.assertIn("no known recovery", self.wait_record()["reason"])
            self.assertEqual(self.item()["state"], "waiting")

    def test_fix_capacity_waits_retry_and_only_unknown_backstop_escalates(self):
        for review in (False, True):
            with self.subTest(review=review):
                self.led.upsert_item("x", 5, pr=88, state="verifying", labels='["size:m"]')
                self.gh.rollup = [{"state": "SUCCESS" if review else "FAILURE"}]
                self.led.set_kv("review:x#5", json.dumps({"sha": "abc123", "verdict": "fail", "pr": 88})
                                if review else None)
                self.led.set_kv("reviewfix-status:x#5", None)
                now = [NOW]
                self.led.now = lambda: now[0]
                with mock.patch("mahler.router.pick_for_project", return_value=(None, ["stale usage"])):
                    self.ship()
                    now[0] += timedelta(hours=3)
                    self.ship().assert_not_called()
                    self.assertEqual(self.item()["state"], "verifying")
                    now[0] += timedelta(hours=21)
                    ping = self.ship()
                    ping.assert_not_called()
                    self.assertIn("no known recovery", self.wait_record()["reason"])
                    self.assertEqual(self.item()["state"], "waiting")

    def test_busy_only_review_and_fix_routes_do_not_expire_on_another_reset(self):
        self.cfg["routing"]["build"] = ["claude", "agy-gemini"]
        self.cfg["routing"]["review"] = ["claude", "agy-gemini"]
        self.led.record_usage("agy-gemini", "5h", 100, iso(NOW + timedelta(hours=48)))
        self.led.record_usage("agy-gemini", "weekly", 100, iso(NOW + timedelta(hours=48)))
        self.led.create_run(project="other", number=1, role="build", platform="claude",
                            epoch=1, status="running")
        busy = ship.busy_platforms(self.cfg, self.led.active_runs())
        for role in ("fix", "review"):
            with self.subTest(role=role):
                item = self.item()
                if role == "review":
                    route = ship._review_route(self.ctx, "x", item, "abc123")
                    pin, size, exclude = route
                else:
                    pin, size, exclude = item["pin"], "m", set()
                capacity = router.capacity_recovery(
                    self.cfg, self.led, config.project_policy(self.cfg, "x"), role,
                    pin=pin, busy=busy, size=size, exclude=exclude, item=item)
                status = f"{role}-wait:x#5" if role == "review" else "reviewfix-status:x#5"
                ship._capacity_wait(self.ctx, "x", item, status, "abc123",
                                    "busy plus a distant reset", role, capacity)
                saved = json.loads(self.led.get_kv(status))
                self.assertEqual(saved["state"], "capacity_wait")
                self.assertTrue(saved["busy_only"])
                self.assertEqual(self.item()["state"], "verifying")
                self.led.set_kv(status, None)

    def test_busy_route_with_quota_blocker_keeps_genuine_long_reset_wait(self):
        self.cfg["routing"]["build"] = ["claude", "agy-gemini"]
        self.cfg["routing"]["review"] = ["claude", "agy-gemini"]
        for name in ("claude", "agy-gemini"):
            self.led.record_usage(name, "5h", 100, iso(NOW + timedelta(hours=48)))
            self.led.record_usage(name, "weekly", 100, iso(NOW + timedelta(hours=48)))
        self.led.create_run(project="other", number=1, role="build", platform="claude",
                            epoch=1, status="running")
        busy = ship.busy_platforms(self.cfg, self.led.active_runs())
        for role in ("fix", "review"):
            with self.subTest(role=role):
                item = self.item()
                if role == "review":
                    pin, size, exclude = ship._review_route(self.ctx, "x", item, "abc123")
                else:
                    pin, size, exclude = item["pin"], "m", set()
                capacity = router.capacity_recovery(
                    self.cfg, self.led, config.project_policy(self.cfg, "x"), role,
                    pin=pin, busy=busy, size=size, exclude=exclude, item=item)
                status = f"{role}-wait:x#5" if role == "review" else "reviewfix-status:x#5"
                ship._capacity_wait(self.ctx, "x", item, status, "abc123",
                                    "quota-blocked route", role, capacity)
                saved = json.loads(self.led.get_kv(status))
                self.assertEqual(saved["state"], "capacity_wait_expired")
                self.assertFalse(saved["busy_only"])
                self.assertEqual(self.item()["state"], "waiting")
                self.led.set_kv(status, None)
                self.led.set_state("x", 5, "verifying")

    def test_review_launch_order_is_global_and_oldest_wait_competes_first(self):
        self.cfg["projects"]["y"] = {"path": self.tmp, "repo": "y/z", "max_parallel": 3}
        self.cfg["projects"]["x"]["max_parallel"] = 3
        self.cfg["concurrency"]["total"] = 3
        projects = [{"name": "y"}, {"name": "x"}]
        candidates = (("x", 5), ("y", 1), ("x", 6))
        for project, number in candidates:
            self.led.upsert_item(project, number, state="verifying", pr=80 + number,
                                 priority=2, labels='["size:m"]',
                                 state_changed_at=iso(NOW))
            self.led.set_kv(f"ci:{project}#{number}:{80 + number}",
                            json.dumps({"state": "green", "sha": "head"}))
        self.led.set_kv("review-wait:x#5", json.dumps({
            "state": "capacity_wait", "role": "review", "sha": "head",
            "at": iso(NOW - timedelta(hours=3))}))
        self.led.set_kv("review-wait:y#1", json.dumps({
            "state": "capacity_wait", "role": "review", "sha": "head",
            "at": iso(NOW - timedelta(hours=2))}))
        ordered = []

        def start(_ctx, project, item, role, platform, **_kwargs):
            ordered.append((project, item["number"], role, platform))
            self.led.create_run(project=project, number=item["number"], role=role,
                                platform=platform, epoch=1, status="running")
            self.led.release(project, item["number"], holder="conductor")
            return True

        from mahler import ship_reserve
        state = tick._init_schedule_state(self.ctx, projects)
        reserved = ship_reserve.reservations(self.ctx, projects, state)
        self.assertEqual((reserved[0]["project"], reserved[0]["number"]), ("x", 5))
        groups = [router.platform_slot(self.cfg, entry["platform"]) for entry in reserved]
        self.assertEqual(len(groups), len(set(groups)))
        with mock.patch.object(ship, "_prepare_ship_project"), \
                mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "start", side_effect=start), \
                mock.patch.object(ship.review_stall, "refresh"), \
                mock.patch.object(ship, "_dependency_prs"), \
                mock.patch.object(ship, "_close_superseded_bot_prs"), \
                mock.patch.object(ship, "_unowned_prs"):
            ship.ship(self.ctx, projects)
        self.assertEqual([(project, number) for project, number, _, _ in ordered],
                         [("x", 5), ("y", 1), ("x", 6)])
        self.assertEqual(len({router.platform_slot(self.cfg, platform)
                              for _, _, _, platform in ordered}), len(ordered))

    def test_global_ship_order_keeps_boost_priority_role_and_project_precedence(self):
        from mahler import ship_reserve

        self.cfg["scheduling"]["priority_projects"] = ["preferred"]
        projects = {name: {"name": name} for name in ("old", "preferred", "boosted")}

        def candidate(project, number, priority, role, age):
            return (projects[project], {
                "number": number, "priority": priority, "queue_rank": None,
                "state_changed_at": iso(age),
            }, role)

        old = NOW - timedelta(hours=5)
        new = NOW
        boost_case = [
            candidate("old", 1, 1, "fix", old),
            candidate("boosted", 2, 3, "review", new),
        ]
        self.led.start_priority_boost("boosted", "1h")
        self.assertEqual(ship_reserve.order_candidates(self.ctx, boost_case)[0][1]["number"], 2)
        self.led.set_kv("priority_boost", "")

        priority_case = [
            candidate("old", 3, 2, "fix", old),
            candidate("old", 4, 1, "review", new),
        ]
        self.assertEqual(ship_reserve.order_candidates(self.ctx, priority_case)[0][1]["number"], 4)

        role_case = [
            candidate("old", 5, 2, "review", old),
            candidate("old", 6, 2, "fix", old),
        ]
        self.assertEqual(ship_reserve.order_candidates(self.ctx, role_case)[0][1]["number"], 6)

        project_case = [
            candidate("old", 7, 2, "review", old),
            candidate("preferred", 8, 2, "review", new),
        ]
        self.assertEqual(ship_reserve.order_candidates(self.ctx, project_case)[0][1]["number"], 8)

    def test_legacy_busy_capacity_wait_wakes_and_launches_when_slot_frees(self):
        self.cfg["routing"]["review"] = ["claude", "agy-gemini"]
        self.led.record_usage("agy-gemini", "5h", 100, iso(NOW + timedelta(hours=48)))
        self.led.record_usage("agy-gemini", "weekly", 100, iso(NOW + timedelta(hours=48)))
        self.led.upsert_item("x", 5, state="waiting", pr=88, labels='["size:m"]')
        self.led.set_kv("ci:x#5:88", json.dumps({"state": "green", "sha": "head"}))
        since = iso(NOW - timedelta(hours=80))
        waits.hold(self.led, "x", 5, "capacity", "legacy long recovery",
                   resume="verifying", wake={"role": "review"}, since=since, checks=7)
        record = self.wait_record()
        record["next_at"] = iso(NOW + timedelta(hours=6))
        self.led.set_kv("wait:x#5", json.dumps(record))
        busy_run = self.led.create_run(project="other", number=1, role="review",
                                       platform="claude", epoch=1, status="running")
        starts = []

        def start(_ctx, project, candidate, role, platform, **_kwargs):
            starts.append((project, candidate["number"], role, platform,
                           self.led.get_kv("review-wait:x#5")))
            self.led.create_run(project=project, number=candidate["number"], role=role,
                                platform=platform, epoch=2, status="running")
            self.led.release(project, candidate["number"], holder="conductor")
            return True

        projects = [{"name": "x"}]
        with mock.patch.object(ship, "_prepare_ship_project",
                               side_effect=lambda _ctx, project: waits.recheck(self.ctx, project)), \
                mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "pr_view", wraps=self.gh.pr_view) as pr_view, \
                mock.patch.object(ship, "start", side_effect=start), \
                mock.patch.object(ship.review_stall, "refresh"), \
                mock.patch.object(ship, "_dependency_prs"), \
                mock.patch.object(ship, "_close_superseded_bot_prs"), \
                mock.patch.object(ship, "_unowned_prs"):
            ship.ship(self.ctx, projects)
            self.assertEqual(self.item()["state"], "waiting")
            self.assertEqual(starts, [])
            pr_view.assert_not_called()
            self.led.update_run(busy_run, status="ended", outcome="DONE",
                                ended_at=iso(NOW))
            ship.ship(self.ctx, projects)
        self.assertTrue(starts, "expected the capacity waiter to launch")
        self.assertEqual(starts[0][:3], ("x", 5, "review"))
        self.assertEqual(json.loads(starts[0][4])["at"], since)
        self.assertEqual(self.item()["state"], "verifying")
        self.assertFalse(self.led.get_kv("wait:x#5"))

    def test_red_ci_fix_launches_after_busy_platform_frees_despite_distant_reset(self):
        self.cfg["routing"]["build"] = ["claude", "agy-gemini"]
        self.gh.rollup = [{"state": "FAILURE"}]
        self.led.upsert_item("x", 5, state="verifying", pr=88, labels='["size:m"]')
        self.led.record_usage("agy-gemini", "5h", 100, iso(NOW + timedelta(hours=48)))
        self.led.record_usage("agy-gemini", "weekly", 100, iso(NOW + timedelta(hours=48)))
        busy_run = self.led.create_run(project="other", number=1, role="build",
                                       platform="claude", epoch=1, status="running")
        start = mock.Mock(return_value=True)
        projects = [{"name": "x"}]
        with mock.patch.object(ship, "_prepare_ship_project"), \
                mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "start", start), \
                mock.patch.object(ship.review_stall, "refresh"), \
                mock.patch.object(ship, "_dependency_prs"), \
                mock.patch.object(ship, "_close_superseded_bot_prs"), \
                mock.patch.object(ship, "_unowned_prs"):
            ship.ship(self.ctx, projects)
            start.assert_not_called()
            self.assertEqual(self.item()["state"], "verifying")
            self.assertEqual(json.loads(self.led.get_kv("reviewfix-status:x#5"))["state"],
                             "capacity_wait")
            self.led.update_run(busy_run, status="ended", outcome="DONE", ended_at=iso(NOW))
            ship.ship(self.ctx, projects)
        start.assert_called_once()
        self.assertEqual(start.call_args.args[3:5], ("fix", "claude"))
        self.assertFalse(self.led.get_kv("wait:x#5"))

    def test_fix_start_clears_wait_only_on_success(self):
        for review in (False, True):
            with self.subTest(review=review):
                self.led.upsert_item("x", 5, pr=88, attempts=0, labels='["size:m"]')
                self.gh.rollup = [{"state": "SUCCESS" if review else "FAILURE"}]
                verdict = {"sha": "abc123", "verdict": "fail", "pr": 88}
                self.led.set_kv("review:x#5", json.dumps(verdict) if review else None)
                key = f"{'reviewfix' if review else 'red'}:x#5:88:abc123"
                with mock.patch("mahler.router.pick_for_project", return_value=(None, [])):
                    self.ship()
                wait = self.led.get_kv("reviewfix-status:x#5")
                self.assertEqual(json.loads(wait)["state"], "capacity_wait")
                cycle = self.led.get_kv(key)
                with mock.patch("mahler.router.pick_for_project", return_value=("claude", [])), \
                        mock.patch.object(ship, "start", return_value=False) as start:
                    self.ship()
                    start.assert_called_once()
                self.assertEqual(self.led.get_kv("reviewfix-status:x#5"), wait)
                self.assertEqual(self.led.get_kv(key), cycle)
                self.assertEqual(self.item()["attempts"], 0)
                self.assertFalse(self.led.get_kv(f"{key}:charged"))

                def launch(ctx, project, item, role, platform, **kwargs):
                    self.led.create_run(project=project, number=item["number"],
                                        role=role, platform=platform, epoch=1)
                    return True

                with mock.patch("mahler.router.pick_for_project", return_value=("claude", [])), \
                        mock.patch.object(ship, "start", side_effect=launch) as start:
                    self.ship()
                    start.assert_called_once()
                self.assertFalse(self.led.get_kv("reviewfix-status:x#5"))
                self.assertEqual(self.led.get_kv(key), cycle)
                self.assertEqual(self.item()["attempts"], 1)
                self.assertEqual(self.led.get_kv(f"{key}:charged"), "1")
                run = self.led.last_run("x", 5, roles=("fix",))
                if review:
                    self.assertEqual(json.loads(self.led.get_kv(f"{key}:run")),
                                     {"run_id": run["id"], "verdict": verdict})
                self.led.update_run(run["id"], status="ended")

    def _stale_review_wait(self):
        self.cfg["routing"]["review"] = ["agy-claude"]
        self.led.upsert_item("x", 5, pr=88, labels='["size:m"]')
        now = [NOW]
        self.led.now = lambda: now[0]
        now[0] += timedelta(minutes=10)      # samples (taken at NOW) are now stale
        return now

    def test_stale_review_wait_marks_candidates_and_next_tick_probes_them(self):
        from mahler import usage
        now = self._stale_review_wait()
        # Only the persisted wait can add this project-specific reviewer to
        # refresh_usage's wanted set; no global route contains it.
        self.cfg["routing"] = {role: [] for role in self.cfg["routing"]}
        self.cfg["projects"]["x"].update(
            account_mode="priority", routing={"review": ["agy-claude"]})
        self.ship().assert_not_called()
        wait = json.loads(self.led.get_kv("review-wait:x#5"))
        self.assertEqual(wait["stale"], ["agy-claude"])
        # Unrelated stale platforms alone must not trigger the aggregate probe.
        # A separate periodic contract check has just run; this assertion is
        # about the review-wait-driven refresh within its cadence.
        self.led.set_kv("agy:contract:checked:personal", iso(now[0]))
        self.led.set_kv("review-wait:x#5", json.dumps({**wait, "stale": []}))
        with mock.patch.object(platforms, "probe_agy", return_value={}) as probe:
            usage.refresh_usage(self.ctx, [{"name": "x"}])
        probe.assert_not_called()
        self.led.set_kv("review-wait:x#5", json.dumps(wait))
        samples = [(w, 10, iso(now[0] + timedelta(hours=2))) for w in ("5h", "weekly")]
        pool = self.cfg["platforms"]["agy-claude"]["pool"]
        with mock.patch.object(platforms, "probe_agy", return_value={pool: samples}) as probe:
            usage.refresh_usage(self.ctx, [{"name": "x"}])
        probe.assert_called_once()
        # The stubbed probe itself records fresh samples -> a reviewer is picked.
        with mock.patch.object(ship, "start", return_value=True) as start:
            self.ship()
            start.assert_called_once()
            self.assertEqual(start.call_args.args[4], "agy-claude")
        self.assertFalse(self.led.get_kv("review-wait:x#5"))

    def test_stale_probe_targets_only_stale_candidates(self):
        self.cfg["routing"]["review"] = ["agy-claude", "agy-gemini"]
        self.led.upsert_item("x", 5, pr=88, labels='["size:m"]')
        now = [NOW]
        self.led.now = lambda: now[0]
        now[0] += timedelta(minutes=10)
        self.led.record_usage("agy-gemini", "5h", 10, iso(now[0] + timedelta(hours=2)))
        self.led.record_usage("agy-gemini", "weekly", 10, iso(now[0] + timedelta(hours=2)))
        with mock.patch("mahler.router.pick_for_project", return_value=(None, [])):
            self.ship()
        self.assertEqual(json.loads(self.led.get_kv("review-wait:x#5"))["stale"], ["agy-claude"])

    def test_stale_probe_skips_platforms_that_cannot_read_github(self):
        self._stale_review_wait()
        self.cfg["routing"]["review"] = ["agy-claude", "agy-gemini"]
        self.cfg["platforms"]["agy-gemini"]["reads_github"] = True
        for labels, stale in (('["size:m"]', ["agy-claude", "agy-gemini"]),
                              ('["size:m", "needs:gh-read"]', ["agy-gemini"])):
            with self.subTest(labels=labels):
                self.led.upsert_item("x", 5, labels=labels)
                self.ship()
                self.assertEqual(json.loads(self.led.get_kv("review-wait:x#5"))["stale"], stale)

    def test_long_review_wait_pings_once_and_clears_on_start(self):
        now = self._stale_review_wait()
        self.ship().assert_not_called()
        now[0] += timedelta(minutes=29)
        self.ship().assert_not_called()
        now[0] += timedelta(minutes=2)
        ping = self.ship()
        ping.assert_called_once()
        self.assertIn("stale", ping.call_args.args[1])
        self.assertTrue(self.led.get_kv("review-pinged:x#5"))
        now[0] += timedelta(minutes=5)
        self.ship().assert_not_called()
        for w in ("5h", "weekly"):
            self.led.record_usage("agy-claude", w, 10, iso(now[0] + timedelta(hours=2)))
        with mock.patch.object(ship, "start", return_value=True):
            self.ship()
        self.assertFalse(self.led.get_kv("review-pinged:x#5"))

    def test_review_wait_never_widens_to_excluded_builder_slot(self):
        self.cfg["routing"]["review"] = ["claude"]
        self.led.upsert_item("x", 5, pr=88, labels='["size:m"]')
        self.led.create_run(project="x", number=5, role="build", platform="claude",
                            status="ended", outcome="DONE", epoch=1)
        with mock.patch.object(ship, "start", return_value=True) as start:
            self.ship()
            for call in start.call_args_list:
                self.assertNotEqual(call.args[4], "claude")
        wait = self.led.get_kv("review-wait:x#5")
        self.assertNotIn("claude", json.loads(wait).get("stale", []) if wait else [])

    def test_known_hold_pings_once_then_recovers(self):
        self.cfg["routing"]["review"] = ["agy-claude"]
        self.led.upsert_item("x", 5, pr=88, labels='["size:m"]')
        now = [NOW]
        self.led.now = lambda: now[0]
        reset = NOW + timedelta(hours=2)
        self.led.record_usage("agy-claude", "hold", 100, iso(reset))
        with mock.patch("mahler.router.pick_for_project") as pick:
            self.ship().assert_not_called()
            now[0] += timedelta(minutes=29)
            self.ship().assert_not_called()
            pick.assert_not_called()
        now[0] += timedelta(minutes=1)
        ping = self.ship()
        ping.assert_called_once()
        self.assertIn("agy-claude", ping.call_args.args[1])
        self.assertTrue(self.led.get_kv("review-pinged:x#5"))
        now[0] += timedelta(minutes=5)
        self.ship().assert_not_called()
        self.assertEqual(self.item()["state"], "verifying")
        self.assertEqual(json.loads(self.led.get_kv("review-wait:x#5"))["retry_at"], iso(reset))
        now[0] = reset
        with mock.patch("mahler.router.pick_for_project", return_value=("agy-claude", [])), \
                mock.patch.object(ship, "start", return_value=True) as start:
            self.ship()
            start.assert_called_once()
        self.assertFalse(self.led.get_kv("review-wait:x#5"))
        self.assertFalse(self.led.get_kv("review-pinged:x#5"))

    def test_missing_required_fix_tier_escalates_distinctly(self):
        self.cfg["routing"]["build"] = ["kilo"]
        self.led.upsert_item("x", 5, pr=88, title="credentials fix", labels='["size:s"]')
        self.gh.rollup = [{"state": "FAILURE"}]
        ping = self.ship()
        self.assertFalse([c for c in ping.call_args_list if "needs you" in c[0][0]])
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.wait_record()["cause"], "capacity")
        self.assertIn("No configured eligible platform", self.wait_record()["reason"])
        self.assertIn("required tier 2", self.wait_record()["reason"])

    def test_failed_review_launch_keeps_the_wait_clock(self):
        self.led.upsert_item("x", 5, pr=88, labels='["size:m"]')
        with mock.patch("mahler.router.pick_for_project", return_value=(None, [])):
            self.ship()
        before = self.led.get_kv("review-wait:x#5")
        self.assertTrue(before)
        with mock.patch("mahler.router.pick_for_project", return_value=("claude", [])), \
                mock.patch.object(ship, "start", return_value=False):
            self.ship()
        self.assertEqual(self.led.get_kv("review-wait:x#5"), before)

    def test_failed_review_releases_capacity_for_another_green_pr(self):
        self.led.upsert_item("x", 5, pr=88, labels='["size:m"]')
        self.led.set_kv("review:x#5", json.dumps({"sha": "abc123", "verdict": "fail", "pr": 88}))
        self.led.upsert_item("x", 6, pr=89, state="verifying", title="small fix",
                             labels='["size:s"]', branch="mahler/6-fix")
        # Enforce canonical max_parallel=1 with the real ledger claim path.
        claim = self.led.claim
        def bounded_claim(*args, **kwargs):
            return claim(*args, **kwargs, max_parallel=1)
        with mock.patch.object(self.led, "claim", side_effect=bounded_claim), \
             mock.patch("mahler.router.pick_for_project", return_value=(None, ["no quota"])):
            self.ship()
        self.assertEqual(self.item()["state"], "verifying")
        self.assertIsNone(self.led.lease("x", 5))
        self.assertEqual(self.gh.merged, [89])

    def test_review_quota_wait_does_not_block_another_review_or_merge(self):
        self.led.upsert_item("x", 5, pr=88, labels='["size:m"]')
        self.led.upsert_item("x", 6, pr=89, state="verifying", title="another change",
                             labels='["size:m"]', branch="mahler/6-fix")
        # Upgrade an idle lease left by the previous daemon release.
        old, _ = self.led.claim("x", 5, "conductor", "auto", 10)
        claim = self.led.claim
        def bounded_claim(*args, **kwargs):
            return claim(*args, **kwargs, max_parallel=1)
        started = []
        def review_start(ctx, project, item, role, platform, **kwargs):
            lease, _ = ctx.led.claim(project, item["number"], "run:99", "auto", 10,
                                    handoff_from=kwargs["handoff_from"])
            self.assertIsNotNone(lease)
            started.append(item["number"])
            ctx.led.claim(project, item["number"], "conductor", "auto", 10,
                          capacity=False, handoff_from=("run:99", lease["epoch"]))
            ctx.led.set_kv("review:x#6", json.dumps({"sha": "abc123", "verdict": "pass", "pr": 89}))
            return True
        with mock.patch.object(self.led, "claim", side_effect=bounded_claim), \
             mock.patch("mahler.router.pick_for_project",
                        side_effect=[(None, ["no quota"]), ("claude", [])]), \
             mock.patch.object(ship, "start", side_effect=review_start):
            self.ship()
        self.led.set_kv("review:x#6", json.dumps({"sha": "abc123", "verdict": "pass", "pr": 89}))
        self.assertEqual(started, [6])
        lease = self.led.lease("x", 5)
        self.assertEqual(lease["capacity"], 0)
        self.assertEqual(lease["epoch"], old["epoch"])
        with mock.patch("mahler.router.pick_for_project", return_value=(None, ["no quota"])):
            self.ship()
        self.assertEqual(self.gh.merged, [89])
        self.assertEqual(self.item()["state"], "verifying")

    def test_only_one_merge_request_per_project_per_tick(self):
        self.led.upsert_item("x", 5, pr=88)
        self.led.upsert_item("x", 6, pr=89, state="verifying", title="small fix",
                             branch="mahler/6-fix")
        self.gh.queue = True
        self.ship()
        self.assertEqual(self.gh.merged, [88])
        self.ship()
        self.assertEqual(self.gh.merged, [88, 89])

    def test_second_merge_rechecks_base_after_first_tick(self):
        self.led.upsert_item("x", 5, pr=88)
        self.led.upsert_item("x", 6, pr=89, state="verifying", title="small fix",
                             branch="mahler/6-fix")
        self.gh.queue = True
        self.ship()
        with mock.patch.object(self.gh, "base_in_head", return_value=False), \
                mock.patch.object(self.gh, "update_reviewed_branch", create=True,
                                  return_value=("updated", True)) as update:
            self.ship()
        update.assert_called_once()
        self.assertEqual(self.gh.merged, [88])
        self.assertEqual((self.led.item("x", 6)["state"], self.led.item("x", 6)["pr"]),
                         ("verifying", 89))

    def test_failed_review_launch_restores_watch_lease_without_capacity(self):
        from mahler import tick
        self.led.upsert_item("x", 5, pr=88)
        lease, _ = self.led.claim("x", 5, "conductor", "auto", 10, capacity=False)
        with mock.patch.object(runner, "prepare", side_effect=RuntimeError("setup failed")):
            self.assertFalse(tick.start(self.ctx, "x", self.item(), "review", "agy-claude",
                                        handoff_from=("conductor", lease["epoch"])))
        restored = self.led.lease("x", 5)
        self.assertEqual(restored["holder"], "conductor")
        self.assertEqual(restored["capacity"], 0)
        self.assertFalse(self.led.lease_check("x", 5, lease["epoch"]))

    def test_run_capacity_refuses_review_and_fix_until_holder_finishes(self):
        from mahler import tick
        self.cfg["projects"]["x"]["max_parallel"] = 1
        self.led.upsert_item("x", 6, state="verifying", branch="mahler/6-fix")
        run = self.led.create_run(project="x", number=5, role="review",
                                  platform="claude", epoch=1)
        self.led.claim("x", 5, f"run:{run}", "auto", 10,
                       platform="claude", run_id=run)
        claim = self.led.claim
        def bounded_claim(*args, **kwargs):
            return claim(*args, **kwargs, max_parallel=1)
        with mock.patch.object(self.led, "claim", side_effect=bounded_claim), \
             mock.patch.object(self.ctx, "say") as say, \
             mock.patch.object(runner, "prepare", return_value={}), \
             mock.patch("mahler.prompt.build", return_value="prompt"), \
             mock.patch.object(runner, "launch", return_value={}):
            for role in ("build", "review", "fix"):
                self.assertFalse(tick.start(self.ctx, "x", self.led.item("x", 6),
                                            role, "agy-claude"))
            self.assertIn(f"x#5 — claude review run {run}", str(say.call_args_list))
            self.led.update_run(run, status="ended")
            self.led.release("x", 5)
            self.assertTrue(tick.start(self.ctx, "x", self.led.item("x", 6),
                                       "review", "agy-claude"))

    def test_red_ci_does_not_reescalate_every_tick_on_the_same_sha(self):
        """mahler#232 — a tick that can't start a fix run (no free slot, no
        platform) must not re-count the same red CI cycle: esc_fails/esc_tier
        and attempts stay put across repeated ticks on one head sha, and only
        move again once a genuinely new cycle (a new sha) is observed."""
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{"state": "FAILURE"}]
        self.gh.head_sha = "red1"
        with mock.patch.object(platforms, "available", return_value=False):
            for _ in range(3):
                self.ship()
        item = self.item()
        self.assertEqual((item["state"], item["esc_fails"], item["esc_tier"], item["attempts"]),
                         ("verifying", 1, 0, 0))

        # a second failing sha (as if a fix run had pushed and failed again)
        # is one more cycle, not two more.
        self.gh.head_sha = "red2"
        with mock.patch.object(platforms, "available", return_value=False):
            for _ in range(3):
                self.ship()
        item = self.item()
        self.assertEqual((item["esc_fails"], item["esc_tier"]), (0, 2))

    def exhausted(self, classified, *, fresh=False, rollup=None):
        """Drive _review_triggered_fix to max_attempts with a classified history."""
        self.led.upsert_item("x", 5, pr=88, attempts=2, branch="mahler/5-x")
        self.led.claim("x", 5, CONDUCTOR, "auto", 30, capacity=False)
        self.led.set_kv("reviewfindings:x#5", json.dumps([
            {"sha": "head1", "findings": "app.py: broken authorization", "pr": 88,
             "run_id": 1, "classified": classified}]))
        if fresh:
            self.led.set_kv("fresh-rebuild:x#5", "70@old")
        if rollup is not None:
            self.gh.rollup = rollup
        self.gh.pr_close = mock.Mock()
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping") as ping, \
                mock.patch.object(ship, "_merge_queued") as merge, \
                mock.patch.object(ship.review, "file_followups", return_value=True), \
                mock.patch.object(ship, "start") as start:
            ship._review_triggered_fix(self.ctx, "x", self.item(), 88,
                                       self.gh.pr_view(88), "app.py: broken authorization")
        return ping, merge, start

    def blocker(self, **fields):
        return {**dict(severity="blocking", category="behavior", location="app.py:12",
                       scenario="Retry is lost", consequence="Data skew"), **fields}

    def test_exhausted_review_with_only_nonprotected_findings_merges_with_followups(self):
        ping, merge, start = self.exhausted([self.blocker()])
        merge.assert_called_once()
        start.assert_not_called()
        self.assertNotEqual(self.item()["state"], "failed")
        self.assertTrue(self.led.get_kv("design:x#5:88:" + (self.gh.pr_view(88).get("headRefOid") or "")))

    def test_exhausted_review_with_protected_finding_rebuilds_fresh_once(self):
        ping, merge, start = self.exhausted([self.blocker(category="security")])
        merge.assert_not_called()
        start.assert_not_called()
        item = self.item()
        self.assertEqual((item["state"], item["attempts"], item["esc_fails"], item["pr"]),
                         ("waiting", 0, 0, None))
        self.assertEqual(waits.load(self.led, "x", 5)["cause"], "review_nonconvergent")
        self.assertEqual(waits.load(self.led, "x", 5)["resume"], "ready")
        self.assertEqual(item["esc_tier"], router.cap_escalation(
            self.cfg, self.ctx.policy("x"), 99, None, pin=item["pin"]))
        self.gh.pr_close.assert_called_once()
        self.assertEqual(self.gh.deleted_branches, [self.gh.pr_view(88)["headRefName"]])
        self.assertIsNone(item["branch"])     # the next build starts from base, not the old branch
        self.assertIn("broken authorization", self.led.get_kv("rebuild-context:x#5"))
        self.assertTrue(self.led.get_kv("fresh-rebuild:x#5"))
        ping.assert_not_called()

    def test_fresh_rebuild_drops_rejected_agent_steps_before_replacement_pr(self):
        def finish(report, role="build"):
            run = {"id": 1, "project": "x", "number": 5, "role": role,
                   "platform": "claude"}
            ending = finalize.Ending(
                self.ctx, run, self.item(), self.ctx.policy("x"),
                {"final": report + "\nSTATUS: DONE"}, "claude", "DONE", "done", None, "DONE")
            ending.pr_body = ""
            ending.saved = {"ref": "mahler/snapshot/5-run1"}
            finalize._ended_done(ending)

        owner = "## Manual steps for the owner\nNone\n"
        agent = "## Post-merge steps for an agent\n1. Load com.old.plist\n"
        finish(owner + agent)
        self.ship()
        self.assertIn("Load com.old.plist", self.gh.created[-1][3])
        self.assertEqual(finalize.stored_agent_steps(self.led, "x", 5), ["Load com.old.plist"])

        # A fix can leave an undelivered PR-body update at the time review rejects the PR.
        finish(owner, role="fix")
        self.exhausted([self.blocker(category="security")])
        self.assertIsNone(self.led.get_kv("agent_steps:x#5"))
        self.led.upsert_item("x", 5, branch="mahler/snapshot/5-run2")
        finish(owner)
        self.ship()
        self.assertEqual(len(self.gh.created), 2)
        self.assertIsNone(self.led.get_kv("agent_steps:x#5"))
        self.assertNotIn("Load com.old.plist", self.gh.created[-1][3])

    def test_failed_pr_close_defers_rebuild_without_spending_it(self):
        self.gh.pr_view = lambda n: {**FakeGH.pr_view(self.gh, n), "state": "OPEN"}
        self.led.upsert_item("x", 5, pr=88, attempts=2, branch="mahler/5-x")
        self.led.set_kv("reviewfindings:x#5", json.dumps([
            {"sha": "head1", "findings": "f", "pr": 88, "run_id": 1,
             "classified": [self.blocker(category="security")]}]))
        self.gh.pr_close = mock.Mock(side_effect=gh_module.GHError("boom"))
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"), mock.patch.object(ship, "start"):
            ship._review_triggered_fix(self.ctx, "x", self.item(), 88,
                                       self.gh.pr_view(88), "f")
        item = self.item()
        self.assertEqual((item["pr"], item["branch"]), (88, "mahler/5-x"))
        self.assertNotEqual(item["state"], "waiting")
        self.assertIsNone(self.led.get_kv("fresh-rebuild:x#5"))
        self.assertFalse(self.led.get_kv("reviewfix:x#5:88:" + (self.gh.pr_view(88).get("headRefOid") or "")))

    def test_branch_cleanup_failure_after_close_still_reaches_fresh_rebuild(self):
        self.led.upsert_item("x", 5, pr=88, attempts=2, branch="mahler/5-x")
        self.led.claim("x", 5, CONDUCTOR, "auto", 30, capacity=False)
        self.led.set_kv("reviewfindings:x#5", json.dumps([
            {"sha": "head1", "findings": "f", "pr": 88, "run_id": 1,
             "classified": [self.blocker(category="security")]}]))
        self.gh.pr_close = mock.Mock()
        self.gh.delete_branch = mock.Mock(side_effect=gh_module.GHError("boom"))
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"), mock.patch.object(ship, "start"):
            ship._review_triggered_fix(self.ctx, "x", self.item(), 88, self.gh.pr_view(88), "f")
        self.assertEqual(self.item()["state"], "verifying")
        self.assertIsNone(self.led.get_kv("fresh-rebuild:x#5"))
        # The PR is now closed; the next ship tick must finish the rebuild, not fail it.
        self.gh.view_state = "CLOSED"
        self.gh.delete_branch = mock.Mock()
        self.led.claim("x", 5, CONDUCTOR, "auto", 30, capacity=False)
        self.ship()
        item = self.item()
        self.assertEqual((item["state"], item["attempts"], item["pr"]), ("waiting", 0, None))
        self.gh.delete_branch.assert_called_once_with("mahler/5-x")
        self.assertTrue(self.led.get_kv("fresh-rebuild:x#5"))
        self.assertIn("f", self.led.get_kv("rebuild-context:x#5"))

    def owner_answer(self, login, assoc):
        from mahler.sync import _process_comments
        self.led.upsert_item("x", 5, state="needs_you", pr=88)
        self.led.set_kv("fresh-rebuild:x#5", "70@old")
        _process_comments(self.ctx, "x", self.item(), [{
            "createdAt": iso(self.led.now()), "body": "merge with follow-ups",
            "authorAssociation": assoc, "author": {"login": login}}])

    def test_owner_merge_with_followups_answer_routes_to_followup_merge(self):
        owner = self.ctx.policy("x")["repo"].split("/", 1)[0]
        self.owner_answer(owner, "OWNER")
        self.assertEqual(self.item()["state"], "verifying")
        self.assertEqual(self.led.get_kv("owner-followups:x#5"), "88")
        # The review gate then files follow-ups and merges despite the protected finding.
        self.led.set_kv("reviewfindings:x#5", json.dumps([
            {"sha": "abc123", "findings": "f", "pr": 88, "run_id": 1,
             "classified": [self.blocker(category="security")]}]))
        self.led.set_kv("review:x#5", json.dumps({
            "sha": "abc123", "verdict": "fail", "pr": 88, "findings": "f",
            "classified": [self.blocker(category="security")]}))
        self.led.set_kv("reviewed-pr:x#5", "88")      # the gate really runs, no low-risk shortcut
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "_merge_queued") as merge, \
                mock.patch.object(ship.review, "file_followups", return_value=False) as filing:
            ship._review_gate(self.ctx, "x", self.item(), 88, self.gh.pr_view(88))
            merge.assert_not_called()           # filing incomplete: merge deferred
            filing.return_value = True
            ship._review_gate(self.ctx, "x", self.item(), 88, self.gh.pr_view(88))
        merge.assert_called_once()
        filed = [f for rec in json.loads(self.led.get_kv("reviewresults:x#5")).values()
                 for f in rec["findings"]]
        self.assertEqual([(f["category"], f["severity"]) for f in filed], [("security", "follow-up")])

    def test_non_owner_merge_with_followups_answer_is_only_a_resort(self):
        self.owner_answer("stranger", "NONE")
        self.assertEqual(self.item()["state"], "inbox")
        self.assertIsNone(self.led.get_kv("owner-followups:x#5"))

    def test_non_owner_merge_with_followups_answer_does_not_take_owner_route(self):
        from mahler.sync import _process_comments

        self.led.upsert_item("x", 5, state="needs_you", pr=88)
        self.led.set_kv("fresh-rebuild:x#5", "70@old")
        _process_comments(self.ctx, "x", self.item(), [{
            "createdAt": iso(self.led.now()),
            "body": "merge with follow-ups",
            "authorAssociation": "NONE",
            "author": {"login": "another-user"},
        }])

        self.assertEqual(self.item()["state"], "inbox")
        self.assertIsNone(self.led.get_kv("owner-followups:x#5"))

    def interrupted_rebuild(self, fault):
        """Close the PR, then break the local handoff at `fault`; return the next-tick result."""
        self.led.upsert_item("x", 5, pr=88, attempts=2, branch="mahler/5-x", esc_fails=1)
        self.led.set_kv("agent_steps:x#5", json.dumps(["Load old job"]))
        self.led.set_kv("pr-body:x#5", "## Post-merge steps for an agent\n1. Load old job")
        self.led.claim("x", 5, CONDUCTOR, "auto", 30, capacity=False)
        self.led.set_kv("reviewfindings:x#5", json.dumps([
            {"sha": "head1", "findings": "f", "pr": 88, "run_id": 1,
             "classified": [self.blocker(category="security")]}]))
        self.gh.pr_close = mock.Mock()
        real_upsert, real_hold, real_set = self.led.upsert_item, waits.hold, self.led.set_kv

        def upsert(*a, **kw):
            if fault == "upsert":
                raise sqlite3.OperationalError("injected")
            return real_upsert(*a, **kw)

        def hold(*a, **kw):
            real_hold(*a, **kw)
            if fault == "hold":
                raise sqlite3.OperationalError("injected")

        def set_kv(key, value):
            real_set(key, value)
            if fault == "marker" and key == "fresh-rebuild-closing:x#5" and value is None:
                raise sqlite3.OperationalError("injected")

        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"), mock.patch.object(ship, "start"), \
                mock.patch.object(self.led, "upsert_item", upsert), \
                mock.patch.object(waits, "hold", hold), \
                mock.patch.object(self.led, "set_kv", set_kv):
            with self.assertRaises(sqlite3.OperationalError):
                ship._review_triggered_fix(self.ctx, "x", self.item(), 88,
                                           self.gh.pr_view(88), "f")
        item = self.item()
        self.assertEqual((item["state"], item["pr"], item["attempts"]), ("verifying", 88, 2))
        self.assertTrue(self.led.get_kv("fresh-rebuild-closing:x#5"))
        self.assertIsNone(self.led.get_kv("fresh-rebuild:x#5"))
        self.assertIsNone(waits.load(self.led, "x", 5))
        self.assertEqual(finalize.stored_agent_steps(self.led, "x", 5), ["Load old job"])
        self.assertIn("Load old job", self.led.get_kv("pr-body:x#5"))
        # Next normal tick: PR is closed, branch already absent.
        self.gh.view_state = "CLOSED"
        self.led.release("x", 5, holder=CONDUCTOR)
        self.led.claim("x", 5, CONDUCTOR, "auto", 30, capacity=False)
        ping = self.ship()
        item = self.item()
        self.assertEqual((item["state"], item["pr"], item["branch"], item["attempts"],
                          item["esc_fails"]), ("waiting", None, None, 0, 0))
        rec = waits.load(self.led, "x", 5)
        self.assertEqual((rec["cause"], rec["resume"]), ("review_nonconvergent", "ready"))
        self.assertEqual(parse(rec["next_at"]) - self.led.now(), timedelta(minutes=30))
        self.assertIn("f", self.led.get_kv("rebuild-context:x#5"))
        self.assertFalse(self.led.get_kv("fresh-rebuild-closing:x#5"))
        self.assertIsNone(self.led.get_kv("agent_steps:x#5"))
        self.assertIsNone(self.led.get_kv("pr-body:x#5"))
        ping.assert_not_called()

    def test_interrupted_fresh_rebuild_handoff_is_atomic_and_retried(self):
        for fault in ("upsert", "hold", "marker"):
            with self.subTest(fault=fault):
                self.setUp()
                self.interrupted_rebuild(fault)
                self.assertNotEqual(self.item()["state"], "failed")

    def test_second_exhaustion_asks_owner_once_and_never_fails(self):
        ping, merge, start = self.exhausted([self.blocker(category="security")], fresh=True)
        item = self.item()
        self.assertEqual(item["state"], "needs_you")
        self.assertIn("Review keeps blocking PR #88 on: app.py:12", item["question"])
        self.assertEqual(json.loads(item["options"]), ["merge with follow-ups", "rethink issue"])
        ping.assert_called_once()
        self.gh.pr_close.assert_not_called()

    def test_red_ci_gives_up_after_max_attempts(self):
        self.led.upsert_item("x", 5, pr=88, attempts=2)
        self.gh.rollup = [{"state": "FAILURE"}]
        start = self.patch_start()
        ping = self.ship()
        start.assert_not_called()
        self.assertIn("class=ci_failed", self.gh.comments[-1])
        self.assertIn("CI assertion failed", self.gh.comments[-1])
        self.assertEqual(self.item()["state"], "failed")
        self.assertIsNone(self.led.lease("x", 5))               # the slot is given back
        ping.assert_called_once()
        self.assertIn("Stuck", ping.call_args[0][0])

    def test_max_tier_retries_for_review_and_red_ci(self):
        """A capped escalation still gets a fix attempt in either path.

        Size ``m`` makes tier 3 the highest eligible configured fix tier;
        reaching it must not turn the second failure into an immediate Stuck
        result while the attempt budget still has room.
        """
        max_attempts = self.cfg["defaults"]["max_attempts"]
        for trigger, n in (("ci", 5), ("review", 6)):
            with self.subTest(trigger=trigger):
                self.led.upsert_item(
                    "x", n, pr=88, state="verifying", attempts=max_attempts - 2,
                    esc_tier=3, esc_fails=1, labels='["size:m"]',
                    branch=f"mahler/{n}-change")
                view = {"headRefName": f"mahler/{n}-change",
                        "headRefOid": f"max-tier-{trigger}-{n}"}
                with mock.patch.object(ship, "start", return_value=True) as start, \
                        mock.patch.object(ship.router, "explore_for_project",
                                           return_value="agy-gemini"), \
                        mock.patch.object(ship, "_repeat_finding", return_value=None), \
                        mock.patch.object(self.ctx, "ping") as ping:
                    item = self.led.item("x", n)
                    if trigger == "ci":
                        ship._red_ci(self.ctx, "x", item, 88, view)
                    else:
                        ship._review_triggered_fix(
                            self.ctx, "x", item, 88, view, "blocking finding")

                item = self.led.item("x", n)
                self.assertEqual((item["state"], item["esc_tier"], item["esc_fails"]),
                                 ("verifying", 3, 0))
                start.assert_called_once()
                self.assertNotIn("Stuck", ping.call_args.args[0])

    def test_deferred_exploration_failures_preserve_retry_and_escalation_budgets(self):
        """DONE is provisional: later CI/review failure is still the explored
        attempt's failure and must leave room for a normal fix at the cap."""
        max_attempts = self.cfg["defaults"]["max_attempts"]
        for trigger, n in (("ci", 5), ("review", 6)):
            with self.subTest(trigger=trigger):
                self.led.upsert_item(
                    "x", n, pr=88, state="verifying", title="Low risk change",
                    branch=f"mahler/{n}-change", sorted_at=iso(NOW),
                    labels='["size:s"]', attempts=max_attempts - 1,
                    esc_tier=1, esc_fails=1)
                self.led.create_run(
                    project="x", number=n, role="build", platform="agy-gemini",
                    size="s", epoch=1, status="ended", outcome="DONE", explore=1,
                    ended_at=iso(NOW))
                view = {"headRefName": f"mahler/{n}-change",
                        "headRefOid": f"failed-{trigger}"}
                with mock.patch.object(ship, "start", return_value=True) as start, \
                        mock.patch.object(self.ctx, "ping"):
                    item = self.led.item("x", n)
                    if trigger == "ci":
                        ship._red_ci(self.ctx, "x", item, 88, view)
                    else:
                        ship._review_triggered_fix(
                            self.ctx, "x", item, 88, view, "blocking finding")
                item = self.led.item("x", n)
                self.assertEqual((item["state"], item["attempts"], item["esc_tier"],
                                  item["esc_fails"]),
                                 ("verifying", max_attempts - 1, 1, 1))
                start.assert_called_once()
                self.assertNotIn("explore", start.call_args.kwargs)

    def test_exploration_attribution_survives_a_failed_fix_launch(self):
        """A fix that never launched (or died on quota) leaves a newer run row
        with explore=0; the failing head still came from the explored DONE
        run, so the next tick must not spend an attempt on it."""
        max_attempts = self.cfg["defaults"]["max_attempts"]
        for trigger, n in (("ci", 7), ("review", 8)):
            with self.subTest(trigger=trigger):
                self.led.upsert_item(
                    "x", n, pr=88, state="verifying", title="Low risk change",
                    branch=f"mahler/{n}-change", sorted_at=iso(NOW),
                    labels='["size:s"]', attempts=max_attempts - 1,
                    esc_tier=1, esc_fails=1)
                self.led.create_run(
                    project="x", number=n, role="build", platform="agy-gemini",
                    size="s", epoch=1, status="ended", outcome="DONE", explore=1,
                    ended_at=iso(NOW))
                for outcome in ("launch failed: boom", "exit 1"):
                    self.led.create_run(
                        project="x", number=n, role="fix", platform="agy-gemini",
                        size="s", epoch=0, status="ended", outcome=outcome, explore=0,
                        ended_at=iso(NOW))
                view = {"headRefName": f"mahler/{n}-change",
                        "headRefOid": f"failed-{trigger}"}
                with mock.patch.object(ship, "start", return_value=True) as start, \
                        mock.patch.object(self.ctx, "ping"):
                    item = self.led.item("x", n)
                    if trigger == "ci":
                        ship._red_ci(self.ctx, "x", item, 88, view)
                    else:
                        ship._review_triggered_fix(
                            self.ctx, "x", item, 88, view, "blocking finding")
                item = self.led.item("x", n)
                self.assertEqual((item["state"], item["attempts"]),
                                 ("verifying", max_attempts - 1))
                start.assert_called_once()

    # ---------- independent review before merge (DESIGN D11) ----------

    def patch_review_start(self, role_seen):
        """A start() stand-in for review/review-triggered-fix runs: records
        every call's (role, platform, context) and claims the run lease like
        the real one would, but launches nothing."""
        led = self.led

        def fake_start(ctx, project, it, role, platform, handoff_from=None,
                       size=None, context=None, fix_reason="ci"):
            role_seen.append((role, platform, context))
            led.claim(project, it["number"], "run:14", "auto", 30,
                      platform=platform, run_id=14, handoff_from=handoff_from)
            return True

        patcher = mock.patch.object(ship, "start", side_effect=fake_start)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_low_risk_item_merges_without_a_review(self):
        """No size:m/l label and nothing risk-flagged in the title: unchanged
        from before D11 existed."""
        self.led.upsert_item("x", 5, pr=88, labels="[]")
        self.ship()
        self.assertEqual(self.gh.merged, [88])

    def test_size_m_item_on_green_ci_starts_a_review_instead_of_merging(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        self.gh.head_sha = "greensha1"
        calls = []
        self.patch_review_start(calls)
        self.ship()
        self.assertEqual(self.gh.merged, [])            # not merged yet
        self.assertEqual(len(calls), 1)
        role, platform, context = calls[0]
        self.assertEqual(role, "review")
        info = json.loads(self.led.get_kv("review:x#5"))
        self.assertEqual(info, {"sha": "greensha1", "pr": 88, "run_id": None})

    def test_review_start_delivers_effective_operating_context_in_prompt(self):
        from mahler import prompt
        default = config.DEFAULTS["defaults"]["review_context"]
        for value in (None, "Multiple users upgrade independently.", ""):
            with self.subTest(value=value):
                if value is not None:
                    self.cfg["projects"]["x"]["review_context"] = value
                self.led.set_kv("review:x#5", None)
                with mock.patch.object(ship, "start", return_value=True) as start:
                    ship._start_review_run(self.ctx, "x", self.item(), 88,
                                           self.gh.pr_view(88), self.gh.head_sha)
                context = start.call_args.kwargs["context"]
                rendered = prompt.build(self.ctx, "x", self.item(), "review", "copilot",
                                        {"worktree": "/tmp/review", "branch": "b"},
                                        context=context)
                if value == "":
                    self.assertIn("review_context is empty", rendered)
                    self.assertNotIn(default, rendered)
                else:
                    self.assertIn(default if value is None else value, rendered)
                    if value is not None:
                        self.assertNotIn(default, rendered)
                self.assertIn("Green review round: 1", rendered)
                self.assertIn("Security, normal-flow data loss", rendered)

    def test_review_excludes_the_builder_platform(self):
        """DESIGN D11: the reviewer must be a different platform than
        whichever one produced the PR — even when that platform would
        otherwise be first in the review routing order."""
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        rid = self.led.create_run(project="x", number=5, role="build",
                                  platform="agy-claude", epoch=1, status="running")
        self.led.update_run(rid, status="ended")
        calls = []
        self.patch_review_start(calls)
        self.ship()
        self.assertEqual(len(calls), 1)
        _, platform, _ = calls[0]
        self.assertNotEqual(platform, "agy-claude")

    def test_review_retry_still_excludes_the_builder_not_the_failed_reviewer(self):
        """A prior review did not produce the PR head and cannot replace the
        builder as the platform that DESIGN D11 requires us to exclude."""
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        build = self.led.create_run(project="x", number=5, role="build",
                                    platform="agy-claude", epoch=1, status="running")
        self.led.update_run(build, status="ended")
        review = self.led.create_run(project="x", number=5, role="review",
                                     platform="agy-gemini", epoch=2, status="running")
        self.led.update_run(review, status="ended")
        calls = []
        self.patch_review_start(calls)
        self.ship()
        self.assertEqual(len(calls), 1)
        self.assertNotEqual(calls[0][1], "agy-claude")

    def test_data_touching_item_pins_claude_for_review(self):
        self.led.upsert_item("x", 5, pr=88, title="database migration for users",
                             labels="[]")
        rid = self.led.create_run(project="x", number=5, role="build",
                                  platform="agy-claude", epoch=1, status="running")
        self.led.update_run(rid, status="ended")
        calls = []
        self.patch_review_start(calls)
        self.ship()
        self.assertEqual(len(calls), 1)
        _, platform, _ = calls[0]
        self.assertEqual(platform, "claude")

    def test_claude_never_pinned_as_its_own_reviewer(self):
        """Would otherwise deadlock: pin=claude plus exclude={claude} leaves
        no candidate at all."""
        self.led.upsert_item("x", 5, pr=88, title="database migration for users",
                             labels="[]")
        rid = self.led.create_run(project="x", number=5, role="build",
                                  platform="claude", epoch=1, status="running")
        self.led.update_run(rid, status="ended")
        calls = []
        self.patch_review_start(calls)
        self.ship()
        self.assertEqual(len(calls), 1)
        _, platform, _ = calls[0]
        self.assertNotEqual(platform, "claude")

    def test_claude_variant_never_pins_its_own_slot_for_review(self):
        """A D33 variant is still the Claude platform that built the PR.

        High-risk review must fall back to another platform rather than pin
        the base Claude slot or deadlock after slot-wide exclusion.
        """
        variant = "claude/claude-sonnet-5/high"
        self.cfg["platforms"][variant] = dict(
            self.cfg["platforms"]["claude"], slot="claude",
            build_model="claude-sonnet-5", effort="high")
        self.cfg["projects"]["x"]["routing_mode"] = "measured"
        self.led.upsert_item("x", 5, pr=88, title="database migration for users",
                             labels="[]")
        rid = self.led.create_run(project="x", number=5, role="build",
                                  platform=variant, epoch=1, status="running")
        self.led.update_run(rid, status="ended")
        calls = []
        self.patch_review_start(calls)

        self.ship()

        self.assertEqual(len(calls), 1)
        _, platform, _ = calls[0]
        self.assertNotEqual(router.platform_slot(self.cfg, platform), "claude")

    def test_review_in_flight_just_waits(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        self.led.create_run(project="x", number=5, role="review",
                            platform="agy-gemini", epoch=1, status="running")
        calls = []
        self.patch_review_start(calls)
        self.ship()
        self.assertEqual(calls, [])
        self.assertEqual(self.gh.merged, [])

    def reviewed_pr(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        self.led.set_kv("review:x#5", json.dumps({"sha": self.gh.head_sha, "verdict": "pass", "pr": 88}))

    def test_reviewed_stale_pr_updates_then_waits_for_ci_and_fresh_base(self):
        self.reviewed_pr()
        with mock.patch.object(self.gh, "base_in_head", return_value=False), \
                mock.patch.object(self.gh, "update_reviewed_branch", create=True,
                                  return_value=("updated", True)) as update, \
                mock.patch("mahler.ship.start") as start:
            self.ship()
        self.assertEqual(self.item()["pr"], 88)
        self.assertEqual(self.item()["state"], "verifying")
        self.assertEqual(self.item()["attempts"], 0)
        self.assertEqual(self.gh.merged, [])
        start.assert_not_called()
        self.assertEqual(update.call_args.args[1:4], ("mahler/5-x", "main", "abc123"))
        self.assertEqual(json.loads(self.led.get_kv("review:x#5"))["sha"], "updated")
        self.gh.head_sha = "updated"
        self.gh.rollup = [{"state": "PENDING"}]
        self.ship()
        self.assertEqual(self.gh.merged, [])
        self.gh.rollup = [{"state": "SUCCESS"}]
        with mock.patch.object(self.gh, "base_in_head", return_value=True) as ancestry:
            self.ship()
        ancestry.assert_called_once()
        self.assertEqual(self.gh.merged, [88])

    def test_reviewed_update_changed_patch_requires_review(self):
        self.reviewed_pr()
        with mock.patch.object(self.gh, "base_in_head", return_value=False), \
                mock.patch.object(self.gh, "update_reviewed_branch", create=True,
                                  return_value=("updated", False)):
            self.ship()
        self.gh.head_sha = "updated"
        calls = []
        self.patch_review_start(calls)
        self.ship()
        self.assertEqual(calls[0][0], "review")
        self.assertEqual(self.item()["pr"], 88)
        self.assertEqual(self.gh.merged, [])

    def test_reviewed_conflict_fixes_same_pr_and_reviews_resolved_head(self):
        self.reviewed_pr()
        self.gh.mergeable = "CONFLICTING"
        calls = []
        self.patch_review_start(calls)
        with mock.patch.object(self.gh, "update_reviewed_branch", create=True,
                               return_value=None):
            self.ship()
        self.assertEqual(calls[0][0], "fix")
        self.assertIn("Merge origin/main", calls[0][2])
        self.assertEqual(self.item()["pr"], 88)
        self.assertEqual(self.item()["branch"], "mahler/5-x")
        self.gh.head_sha = "resolved"
        self.gh.mergeable = "MERGEABLE"
        self.led.release("x", 5, holder="run:14")
        self.led.set_state("x", 5, "verifying", "fix completed")
        self.ship()
        self.assertEqual(calls[-1][0], "review")
        self.assertEqual(self.gh.merged, [])

    def test_reviewed_update_error_preserves_pr_and_pass(self):
        self.reviewed_pr()
        with mock.patch.object(self.gh, "base_in_head", return_value=False), \
                mock.patch.object(self.gh, "update_reviewed_branch", create=True,
                                  side_effect=gh_module.GHError("push refused")):
            self.ship()
        self.assertEqual(self.item()["pr"], 88)
        self.assertEqual(self.item()["state"], "verifying")
        self.assertEqual(json.loads(self.led.get_kv("review:x#5"))["sha"], "abc123")
        self.assertEqual(self.gh.merged, [])

    def test_reviewed_conflict_rechecks_head_before_starting_fix(self):
        self.reviewed_pr()
        self.gh.mergeable = "CONFLICTING"
        def changed_head(*args, **kwargs):
            self.gh.head_sha = "new-head"
            return None
        with mock.patch.object(self.gh, "update_reviewed_branch", create=True,
                               side_effect=changed_head), \
                mock.patch("mahler.ship.start") as start:
            self.ship()
        start.assert_not_called()
        self.assertEqual(self.item()["pr"], 88)
        self.assertEqual(self.item()["state"], "verifying")
        self.assertEqual(self.gh.merged, [])

    def test_review_pass_verdict_merges(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        self.led.set_kv("review:x#5", json.dumps({"sha": self.gh.head_sha, "verdict": "pass", "pr": 88}))
        self.ship()
        self.assertEqual(self.gh.merged, [88])

    def test_manual_reship_review_budget_is_fresh_once_and_still_bounded(self):
        self.led.upsert_item("x", 5, state="failed", pr=88, attempts=6,
                             labels='["size:m"]')
        key = "reviewfix:x#5:88:abc123"
        self.led.set_kv(key, iso(NOW))
        self.led.set_kv(key + ":charged", "1")
        args = SimpleNamespace(item=("x", 5), pr=88, branch=None, summary=None, holder="me")
        with mock.patch.object(cli, "project_client", return_value=self.gh):
            self.assertEqual(cli.cmd_ship(args, self.cfg, self.led), 0)
        with mock.patch.object(ship, "start", return_value=True) as start, \
                mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"):
            for _ in range(2):
                ship._review_triggered_fix(self.ctx, "x", self.item(), 88,
                                           self.gh.pr_view(88), "blocking finding")
                self.assertEqual(self.item()["attempts"], 1)
            self.assertEqual(start.call_count, 2)
            # A new failing head consumes the next attempt; the third exhausts it
            # into one fresh rebuild, never `failed` (mahler#1262).
            self.gh.head_sha = "head-2"
            ship._review_triggered_fix(self.ctx, "x", self.item(), 88,
                                       self.gh.pr_view(88), "blocking finding")
            self.assertEqual(self.item()["attempts"], 2)
            self.gh.head_sha = "head-3"
            rid = self.led.create_run(project="x", number=5, role="review",
                                      platform="claude", epoch=1)
            self.led.update_run(rid, status="ended", outcome="REVIEW-FAIL")
            self.led.set_kv("review:x#5", json.dumps({
                "run_id": rid, "sha": "head-3", "pr": 88, "verdict": "fail"}))
            ship._review_triggered_fix(self.ctx, "x", self.item(), 88,
                                       self.gh.pr_view(88), "blocking finding")
            self.assertEqual(start.call_count, 3)
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.item()["attempts"], 0)

    def test_review_fail_verdict_starts_a_fix_round_with_findings(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        self.led.set_kv("review:x#5", json.dumps({
            "sha": self.gh.head_sha, "verdict": "fail",
            "findings": "auth.py: missing null check on session token", "pr": 88}))
        calls = []
        self.patch_review_start(calls)
        self.ship()
        self.assertEqual(self.gh.merged, [])
        self.assertEqual(len(calls), 1)
        role, platform, context = calls[0]
        self.assertEqual(role, "fix")
        self.assertIn("auth.py: missing null check on session token", context)
        self.assertIn("commit locally", context.lower())
        for instruction in ("git push", "push to the PR head", "verify, push"):
            with self.subTest(instruction=instruction):
                self.assertNotIn(instruction, context)
        self.assertEqual(self.item()["attempts"], 1)

    def test_review_fix_trigger_links_verdict_and_distinguishes_cases(self):
        # 1. Successful launch records review_fix_trigger with exact verdict and fix ID
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        rev1 = self.led.create_run(project="x", number=5, role="review",
                                   platform="agy-claude", epoch=1, status="ended",
                                   outcome="REVIEW-FAIL")
        self.led.set_kv("review:x#5", json.dumps({
            "pr": 88, "sha": "head-sha-1", "run_id": rev1, "verdict": "fail",
            "findings": "blocking finding 1"}))
        view = {"headRefOid": "head-sha-1", "headRefName": "feat", "baseRefName": "main",
                "statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}]}

        fix_runs_created = []
        def fake_start(ctx, project, item, role, platform, **kwargs):
            frid = self.led.create_run(project=project, number=item["number"],
                                       role=role, platform=platform, epoch=1,
                                       status="running")
            fix_runs_created.append(frid)
            return True

        with mock.patch.object(ship, "start", side_effect=fake_start), \
                mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"):
            ship._review_triggered_fix(self.ctx, "x", self.item(), 88, view, "blocking finding 1")

        triggers = [dict(r) for r in self.led.q("SELECT * FROM events WHERE kind='review_fix_trigger'")]
        self.assertEqual(len(triggers), 1)
        t1 = json.loads(triggers[0]["detail"])
        self.assertEqual(t1["fix_run"], fix_runs_created[0])
        self.assertEqual(t1["review_run"], rev1)
        self.assertEqual(t1["reviewed_sha"], "head-sha-1")
        self.assertEqual(t1["pr"], 88)

        # 2. Retry with same fix run does not duplicate link
        with mock.patch.object(ship, "start", return_value=True), \
                mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"):
            ship._review_triggered_fix(self.ctx, "x", self.item(), 88, view, "blocking finding 1")

        triggers_after_retry = self.led.q("SELECT * FROM events WHERE kind='review_fix_trigger'")
        self.assertEqual(len(triggers_after_retry), 1)

        self.led.update_run(fix_runs_created[-1], status="ended", outcome="failed")

        # 3. Failed launch does not record review_fix_trigger
        with mock.patch.object(ship, "start", return_value=False), \
                mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"):
            ship._review_triggered_fix(self.ctx, "x", self.item(), 88, view, "blocking finding 1")

        triggers_after_fail = self.led.q("SELECT * FROM events WHERE kind='review_fix_trigger'")
        self.assertEqual(len(triggers_after_fail), 1)

        # 4. Same-SHA different reviewer links to that reviewer's run ID
        rev2 = self.led.create_run(project="x", number=5, role="review",
                                   platform="claude", epoch=1, status="ended",
                                   outcome="REVIEW-FAIL")
        self.led.set_kv("review:x#5", json.dumps({
            "pr": 88, "sha": "head-sha-1", "run_id": rev2, "verdict": "fail",
            "findings": "blocking finding 2"}))
        self.led.set_kv("reviewdup:x#5", None)
        with mock.patch.object(ship, "start", side_effect=fake_start), \
                mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"):
            ship._review_triggered_fix(self.ctx, "x", self.item(), 88, view, "blocking finding 2")

        triggers_after_rev2 = [dict(r) for r in self.led.q("SELECT * FROM events WHERE kind='review_fix_trigger' ORDER BY id")]
        self.assertEqual(len(triggers_after_rev2), 2)
        t2 = json.loads(triggers_after_rev2[1]["detail"])
        self.assertEqual(t2["fix_run"], fix_runs_created[1])
        self.assertEqual(t2["review_run"], rev2)
        self.assertEqual(t2["reviewed_sha"], "head-sha-1")

        self.led.update_run(fix_runs_created[-1], status="ended", outcome="failed")

        # 5. Base-conflict fix does not record review_fix_trigger
        with mock.patch.object(ship, "start", side_effect=fake_start), \
                mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"):
            ship._review_triggered_fix(self.ctx, "x", self.item(), 88, view, "conflict", base_conflict=True)

        triggers_after_conflict = self.led.q("SELECT * FROM events WHERE kind='review_fix_trigger'")
        self.assertEqual(len(triggers_after_conflict), 2)

        # 6. CI fix does not record review_fix_trigger
        ci_view = {"headRefOid": "head-sha-1", "headRefName": "feat", "baseRefName": "main",
                   "statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}]}
        with mock.patch.object(ship, "start", side_effect=fake_start), \
                mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"):
            ship._red_ci(self.ctx, "x", self.item(), 88, ci_view)

        triggers_after_ci = self.led.q("SELECT * FROM events WHERE kind='review_fix_trigger'")
        self.assertEqual(len(triggers_after_ci), 2)

    def same_head_setup(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        self.cfg["routing"]["review"] = ["agy-claude", "claude", "agy-gemini"]
        rid = self.led.create_run(project="x", number=5, role="review",
                                  platform="agy-claude", epoch=1)
        self.led.update_run(rid, status="ended", outcome="REVIEW-FAIL")
        self.led.set_kv("review:x#5", json.dumps({
            "pr": 88, "sha": "abc123", "run_id": rid, "verdict": "fail",
            "findings": "app.py:1: missing evidence"}))
        self.same_head_calls = []

        def start(ctx, project, item, role, platform, **kwargs):
            self.same_head_calls.append((role, platform, kwargs))
            rid = self.led.create_run(project=project, number=item["number"],
                                      role=role, platform=platform, epoch=1)
            # Fix routing is immaterial here; explicitly model an independent fixer.
            self.led.update_run(rid, started_at=iso(self.led.now() + timedelta(seconds=1)),
                                **({"platform": "agy-gemini"} if role == "fix" else {}))
            return True

        patcher = mock.patch.object(ship, "start", side_effect=start)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.same_head_gate()
        self.assertEqual(self.same_head_calls[-1][0], "fix")
        return self.led.last_run("x", 5, roles=("fix",))["id"]

    def same_head_gate(self):
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"):
            ship._review_gate(self.ctx, "x", self.item(), self.item()["pr"],
                              self.gh.pr_view(self.item()["pr"]))

    def same_head_counters(self):
        return tuple(self.item()[k] for k in ("attempts", "esc_fails", "esc_tier"))

    def same_head_verdict(self, verdict):
        info = json.loads(self.led.get_kv("review:x#5"))
        self.led.update_run(info["run_id"], status="ended", outcome="REVIEW-" + verdict.upper())
        info.update(verdict=verdict, findings="app.py:1: missing evidence")
        self.led.set_kv("review:x#5", json.dumps(info))

    def test_same_head_done_reviews_once_then_passes_normal_merge_gate(self):
        from mahler import review
        rid = self.same_head_setup()
        before = self.same_head_counters()
        self.led.update_run(rid, status="ended", outcome="DONE")
        self.same_head_gate()
        self.assertEqual(self.same_head_calls[-1][:2], ("review", "claude"))
        self.assertEqual(self.same_head_counters(), before)
        self.assertEqual(self.gh.merged, [])
        self.assertIn("missing evidence", self.same_head_calls[-1][2]["context"])
        self.same_head_gate()
        self.assertEqual(len(self.same_head_calls), 2)
        self.same_head_verdict("pass")
        self.same_head_gate()
        self.assertEqual(self.gh.merged, [88])
        self.assertEqual(len(review.window(self.led, "x", 5, 88)), 1)

    def test_same_head_second_done_is_charged_and_exhausts_budget(self):
        rid = self.same_head_setup()
        self.led.update_run(rid, status="ended", outcome="DONE")
        self.same_head_gate()
        self.assertEqual(self.same_head_calls[-1][:2], ("review", "claude"))
        self.same_head_verdict("fail")
        self.same_head_gate()
        self.assertEqual(self.same_head_calls[-1][:2], ("fix", "agy-gemini"))
        rid = self.led.last_run("x", 5, roles=("fix",))["id"]
        self.led.update_run(rid, status="ended", outcome="DONE")
        self.same_head_gate()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.item()["attempts"], 0)
        self.assertEqual([c[0] for c in self.same_head_calls], ["fix", "review", "fix"])

    def test_same_head_done_at_last_attempt_still_gets_review(self):
        rid = self.same_head_setup()
        self.led.upsert_item("x", 5, attempts=2, esc_fails=1, esc_tier=2)
        before = self.same_head_counters()
        self.led.update_run(rid, status="ended", outcome="DONE")
        self.same_head_gate()
        self.assertEqual(self.same_head_calls[-1][0], "review")
        self.assertEqual(self.same_head_counters(), before)
        self.same_head_verdict("fail")
        self.same_head_gate()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.item()["attempts"], 0)

    def test_same_head_pending_survives_restart_capacity_and_failed_launch(self):
        rid = self.same_head_setup()
        self.led.update_run(rid, status="ended", outcome="DONE")
        before = self.same_head_counters()
        self.cfg["concurrency"]["total"] = 0
        self.same_head_gate()
        saved = self.led.get_kv("reviewdone:x#5:88:abc123")
        self.assertEqual(json.loads(saved)["fix_run"], rid)
        self.assertIsNone(self.led.get_kv("review:x#5"))
        # Reopen the persisted database, as a new conductor process would.
        path = os.path.join(self.tmp, "restarted.db")
        connection = sqlite3.connect(path)
        try:
            self.led.con.backup(connection)
        finally:
            connection.close()
        self.led = Ledger(path, clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.same_head_gate()
        self.cfg["concurrency"]["total"] = 4
        with mock.patch.object(ship, "start", return_value=False):
            self.same_head_gate()
        self.assertEqual(self.same_head_counters(), before)
        self.assertEqual(self.led.get_kv("reviewdone:x#5:88:abc123"), saved)
        self.same_head_gate()
        self.same_head_gate()
        self.assertEqual([c[0] for c in self.same_head_calls], ["fix", "review"])
        self.assertEqual(self.same_head_counters(), before)

    def test_same_head_replays_invalidation_after_interrupted_tick(self):
        rid = self.same_head_setup()
        self.led.update_run(rid, status="ended", outcome="DONE")
        original = self.led.set_kv

        def interrupted(key, value):
            if key == "review:x#5" and value is None:
                raise RuntimeError("interrupted")
            original(key, value)

        with mock.patch.object(self.led, "set_kv", side_effect=interrupted):
            with self.assertRaises(RuntimeError):
                self.same_head_gate()
        self.same_head_gate()
        self.assertEqual(self.same_head_calls[-1][0], "review")
        self.assertEqual(self.item()["attempts"], 1)

    def test_same_head_reviewer_fallback_keeps_fixer_slot_excluded(self):
        rid = self.same_head_setup()
        self.led.update_run(rid, status="ended", outcome="DONE")
        self.cfg["platforms"]["fixer-variant"] = {
            **self.cfg["platforms"]["agy-gemini"], "slot": "agy-gemini"}
        self.cfg["routing"]["review"] = ["fixer-variant", "agy-gemini", "agy-claude"]
        self.same_head_gate()
        self.assertEqual(self.same_head_calls[-1][:2], ("review", "agy-claude"))

    def test_same_head_eligibility_requires_exact_completed_review_fix(self):
        rid = self.same_head_setup()
        info = json.loads(self.led.get_kv("review:x#5"))
        for outcome, stop, status in (("BLOCKED failed", None, "ended"),
                ("DONE", "quota", "ended"), ("DONE", "preempted", "ended"),
                ("launch failed: no process", None, "ended"),
                ("not claimed", None, "ended"), ("DONE", None, "running")):
            with self.subTest(outcome=outcome, stop=stop, status=status):
                self.led.update_run(rid, status=status, outcome=outcome, stop_reason=stop)
                self.assertFalse(ship._unchanged_done_review(
                    self.ctx, "x", self.item(), 88, "abc123", info))
        self.led.update_run(rid, status="ended", outcome="DONE", stop_reason=None)
        self.led.set_kv("reviewfix:x#5:88:abc123:run", json.dumps({
            "run_id": rid - 1, "verdict": info}))
        self.assertFalse(ship._unchanged_done_review(
            self.ctx, "x", self.item(), 88, "abc123", info))
        self.assertIsNone(self.led.get_kv("reviewdone:x#5:88:abc123"))

    def test_same_head_allowance_is_scoped_to_pr_head_and_survives_reship(self):
        rid = self.same_head_setup()
        self.led.update_run(rid, status="ended", outcome="DONE")
        self.same_head_gate()
        self.same_head_verdict("fail")
        info = json.loads(self.led.get_kv("review:x#5"))
        self.assertFalse(ship._unchanged_done_review(
            self.ctx, "x", self.item(), 88, "abc123", info))
        for pr, sha in ((89, "abc123"), (88, "new-head")):
            with self.subTest(pr=pr, sha=sha):
                key = f"reviewfix:x#5:{pr}:{sha}"
                self.led.set_kv(key, iso(NOW))
                self.led.set_kv(key + ":run", json.dumps({"run_id": rid, "verdict": info}))
                self.assertTrue(ship._unchanged_done_review(
                    self.ctx, "x", self.item(), pr, sha, info))
        # A manual re-ship resets attempt accounting, not the per-head allowance.
        args = SimpleNamespace(item=("x", 5), pr=88, branch=None, holder="test", summary=None)
        with mock.patch.object(cli, "project_client", return_value=self.gh):
            self.assertEqual(cli.cmd_ship(args, self.cfg, self.led), 0)
        self.assertFalse(ship._unchanged_done_review(
            self.ctx, "x", self.item(), 88, "abc123", info))

    def test_fix_announcements_identify_the_trigger(self):
        """Exercise real start() announcements through both shipping paths."""
        for trigger in ("ci", "review"):
            with self.subTest(trigger=trigger):
                self.led.upsert_item("x", 5, state="verifying", pr=88,
                                     labels='["size:m"]', attempts=0)
                self.gh.rollup = [{"state": "FAILURE" if trigger == "ci" else "SUCCESS"}]
                self.led.set_kv("review:x#5", json.dumps({
                    "sha": self.gh.head_sha, "verdict": "fail",
                    "findings": "missing null check", "pr": 88}))
                with mock.patch("mahler.tick.runner.prepare", return_value={}), \
                        mock.patch("mahler.tick.prompt.build", return_value="fix prompt"), \
                        mock.patch("mahler.tick.runner.launch", return_value={"branch": "mahler/5-x"}), \
                        mock.patch("mahler.tick.launch_health.succeeded"):
                    self.ship()
                self.assertEqual(self.item()["state"], "working")
                event = self.led.q1("SELECT detail FROM events WHERE kind='state' ORDER BY id DESC")
                for text in (self.gh.comments[-1], event["detail"]):
                    if trigger == "review":
                        self.assertIn("review found blocking issues", text)
                        self.assertIn("review comment", text)
                        self.assertIn("https://github.com/x/y/pull/88", text)
                        self.assertNotIn("CI was red", text)
                    else:
                        self.assertIn("CI was red", text)
                        self.assertNotIn("review found blocking issues", text)
                for run in self.led.active_runs():
                    self.led.update_run(run["id"], status="ended")
                self.led.release("x", 5)

    def test_stale_review_verdict_on_a_new_sha_re_reviews(self):
        """A fix round (or any new push) changes the head sha: a verdict
        recorded for the old sha must not merge or re-fix on the new one."""
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        self.led.set_kv("review:x#5", json.dumps({"sha": "oldsha", "verdict": "pass", "pr": 88}))
        self.gh.head_sha = "newsha"
        calls = []
        self.patch_review_start(calls)
        self.ship()
        self.assertEqual(self.gh.merged, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "review")

    # ---------- a review run's lifecycle in finalize (DESIGN D11) ----------

    def review_run(self):
        self.led.upsert_item("x", 5, state="verifying", pr=88, branch="mahler/5-wired")
        rid = self.led.create_run(project="x", number=5, role="review", platform="agy-gemini",
                                  epoch=1, status="running")
        self.led.claim("x", 5, f"run:{rid}", "auto", 30, platform="agy-gemini", run_id=rid)
        self.log = os.path.join(self.tmp, "review-agent.log")
        return {"id": rid, "project": "x", "number": 5, "role": "review", "platform": "agy-gemini",
                "epoch": 1, "pid": None, "worktree": os.path.join(self.tmp, "wt"),
                "branch": "mahler/5-wired", "log_path": self.log,
                "status_path": os.path.join(self.tmp, "exit"),
                "started_at": iso(NOW), "stop_reason": None}

    def test_review_pass_posts_a_comment_and_records_the_verdict(self):
        run = self.review_run()
        self.led.set_kv("review:x#5", json.dumps({"sha": "reviewed-head"}))
        with open(self.log, "w") as fh:
            fh.write("STATUS: REVIEW-PASS no findings\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"), mock.patch.object(self.ctx, "say"), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, run)
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        self.assertEqual(self.led.lease("x", 5)["holder"], "conductor")
        self.assertEqual(self.led.lease("x", 5)["capacity"], 0)
        info = json.loads(self.led.get_kv("review:x#5"))
        self.assertEqual(info["verdict"], "pass")
        event = self.led.q1("SELECT detail FROM events WHERE kind='review_verdict'")
        self.assertEqual(json.loads(event['detail']), {
            'verdict': 'pass', 'review_run': run['id'], 'reviewed_sha': 'reviewed-head'})
        self.assertIn("no blocking issues", self.gh.comments[-1])

    def test_pr_review_ignores_old_no_change_claim(self):
        self.led.set_kv("no_change:x#5", json.dumps({"phase": "rejected", "mode": "claim"}))
        self.test_review_pass_posts_a_comment_and_records_the_verdict()
        self.assertEqual(json.loads(self.led.get_kv("no_change:x#5"))["phase"], "rejected")

    def test_review_pass_lists_non_blocking_notes(self):
        run = self.review_run()
        with open(self.log, "w") as fh:
            fh.write("STATUS: REVIEW-PASS a.py: odd filenames miss | b.py: add a test\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"), mock.patch.object(self.ctx, "say"), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, run)
        self.assertEqual(json.loads(self.led.get_kv("review:x#5"))["verdict"], "pass")
        body = self.gh.comments[-1]
        self.assertIn("no blocking issues", body)
        self.assertIn("- a.py: odd filenames miss", body)
        self.assertIn("- b.py: add a test", body)

    def test_review_fail_posts_findings_and_records_the_verdict(self):
        run = self.review_run()
        self.led.set_kv("review:x#5", json.dumps({"sha": "reviewed-head"}))
        with open(self.log, "w") as fh:
            fh.write("STATUS: REVIEW-FAIL auth.py: missing null check | db.py: unindexed query\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"), mock.patch.object(self.ctx, "say"), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, run)
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        info = json.loads(self.led.get_kv("review:x#5"))
        self.assertEqual(info["verdict"], "fail")
        event = self.led.q1("SELECT detail FROM events WHERE kind='review_verdict'")
        self.assertEqual(json.loads(event['detail']), {
            'verdict': 'fail', 'review_run': run['id'], 'reviewed_sha': 'reviewed-head'})
        history = json.loads(self.led.get_kv("reviewfindings:x#5"))
        self.assertEqual(history, [{
            "sha": "reviewed-head",
            "findings": "auth.py: missing null check | db.py: unindexed query",
            "at": iso(NOW),
            "run_id": run["id"],
            "platform": run["platform"], "pr": 88,
        }])
        self.assertIn("missing null check", info["findings"])
        body = self.gh.comments[-1]
        self.assertIn("auth.py: missing null check", body)
        self.assertIn("db.py: unindexed query", body)

    def test_review_run_never_snapshots_the_worktree(self):
        """A review run is read-only (recipes/review.md): finalize must not
        try to save/commit anything from its worktree, unlike build/fix."""
        run = self.review_run()
        with open(self.log, "w") as fh:
            fh.write("STATUS: REVIEW-PASS no findings\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"), mock.patch.object(self.ctx, "say"), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "snapshot") as snap:
            finalize.finalize(self.ctx, run)
        snap.assert_not_called()

    def test_review_run_with_no_status_line_clears_the_pending_verdict(self):
        self.led.set_kv("review:x#5", json.dumps({"sha": "abc123", "verdict": "pending"}))
        run = self.review_run()
        with open(self.log, "w") as fh:
            fh.write("the agent crashed before printing a status line\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"), mock.patch.object(self.ctx, "say"), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, run)
        self.assertIsNone(self.led.get_kv("review:x#5"))

    # ---------- a fix run's lifecycle in finalize (mahler#18) ----------

    def fix_run(self, role="fix"):
        """A live fix run on the item, like test_finalize's, with the run's
        lease held."""
        self.led.upsert_item("x", 5, state="working", pr=88, branch="mahler/5-wired")
        rid = self.led.create_run(project="x", number=5, role=role, platform="cline-free",
                                  epoch=1, status="running")
        self.led.claim("x", 5, f"run:{rid}", "auto", 30, platform="cline-free", run_id=rid)
        self.log = os.path.join(self.tmp, "agent.log")
        return {"id": rid, "project": "x", "number": 5, "role": role, "platform": "cline-free",
                "epoch": 1, "pid": None, "worktree": os.path.join(self.tmp, "wt"),
                "branch": "mahler/5-wired", "log_path": self.log,
                "status_path": os.path.join(self.tmp, "exit"),
                "started_at": iso(NOW), "stop_reason": None}

    def last_event(self):
        rows = self.led.q("SELECT detail FROM events WHERE project='x' AND number=5 "
                          "AND kind='state' ORDER BY at DESC LIMIT 1")
        return rows[0]["detail"] if rows else ""

    def test_a_fix_run_gets_the_pr_branch_in_its_prompt(self):
        run = self.fix_run()
        with open(self.log, "w") as fh:
            fh.write("fixed the failing import\n## Manual steps for the owner\nNone\nSTATUS: DONE done\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"), \
                mock.patch.object(self.ctx, "say"), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "snapshot",
                                  return_value={"ref": "mahler/5-wired", "sha": "z",
                                                "ahead": 1, "stat": None}):
            finalize.finalize(self.ctx, run)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "verifying")     # CI re-runs on the new SHA
        self.assertEqual(item["attempts"], 0)            # a DONE fix is not a failure
        self.assertEqual(self.led.lease("x", 5)["holder"], "conductor")
        self.assertIn("fix pushed", self.last_event())

    def test_a_preempted_fix_leaves_the_pr_alone(self):
        run = self.fix_run()
        self.led.claim("x", 5, "interactive:you", "interactive", 30)
        run["stop_reason"] = "preempted"
        with open(self.log, "w") as fh:
            fh.write("STATUS: DONE almost\n")
        with mock.patch.object(self.ctx, "ping"), mock.patch.object(self.ctx, "say"), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, run)
        self.assertEqual(self.led.item("x", 5)["state"], "working")   # handoff to session

    def test_a_failed_fix_counts_and_retries_like_a_build(self):
        run = self.fix_run()
        with open(self.log, "w") as fh:
            fh.write("STATUS: BLOCKED need prod access\n")
        with mock.patch.object(self.ctx, "ping") as ping, \
                mock.patch.object(self.ctx, "say"), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, run)
        item = self.led.item("x", 5)
        # mahler#2058: an item with an open PR goes back to verifying, not an idle ready.
        self.assertEqual((item["state"], item["attempts"]), ("verifying", 1))
        self.assertIn("attempt 1 failed", self.last_event())
        ping.assert_not_called()

    def test_failed_fix_on_open_pr_with_high_tier_is_not_left_idle_in_ready(self):
        self.led.upsert_item("x", 5, esc_tier=3, esc_fails=1)
        run = self.fix_run()
        with open(self.log, "w") as fh:
            fh.write("STATUS: BLOCKED CI-RETRY run 1 failed at dependency resolution with HTTP 429\n")
        with mock.patch.object(self.ctx, "ping"), mock.patch.object(self.ctx, "say"), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, run)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "verifying")
        self.assertNotEqual(item["state"], "ready")
        events = [r["kind"] for r in self.led.con.execute("SELECT kind FROM events").fetchall()]
        self.assertIn("ci_retry_rejected", events)

    # ---------- pending CI times out to needs-you (mahler#18, part of #14) ----------

    def test_pending_ci_within_the_timeout_just_waits(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{"state": "PENDING"}]
        self.gh.head_sha = "abc"
        self.ship()
        self.assertEqual(self.item()["state"], "verifying")
        self.assertEqual(self.led.lease("x", 5)["holder"], "conductor")

    def test_pending_ci_times_out_to_waiting(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{"state": "PENDING"}]
        self.gh.head_sha = "abc"
        self.ship()                              # stamp "since" for abc
        later = lambda: NOW + timedelta(minutes=90)
        self.led.now = later
        try:
            ping = self.ship()
        finally:
            self.led.now = lambda: NOW
        ping.assert_not_called()                 # a wait, not an owner question (D52)
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.wait_record()["cause"], "ci_stalled")
        self.assertIsNone(self.led.lease("x", 5))               # the slot is released
        self.assertIn("90 min", self.last_event())
        self.assertIn("90 min", self.wait_record()["reason"])
        self.assertIsNone(self.item()["question"])

    def test_pending_ci_timeout_restarts_on_a_new_sha(self):
        """A push to the PR (e.g. the fix run) restarts the wait: CI starts over."""
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{"state": "PENDING"}]
        self.gh.head_sha = "abc"
        self.ship()                              # stamp "since" for abc
        later = lambda: NOW + timedelta(minutes=90)
        self.led.now = later
        try:
            self.gh.head_sha = "def"             # the fix pushed; CI started over
            ping = self.ship()
        finally:
            self.led.now = lambda: NOW
        ping.assert_not_called()
        self.assertEqual(self.item()["state"], "verifying")

    # ---------- a base that moved (D19) ----------

    def test_conflicting_pr_goes_back_for_a_rebuild(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.mergeable = "CONFLICTING"
        self.gh.rollup = []                  # GitHub runs no CI on a conflicting PR
        ping = self.ship()
        self.assertEqual(self.gh.merged, [])
        item = self.item()
        self.assertEqual((item["state"], item["pr"], item["attempts"]), ("ready", None, 0))
        self.assertEqual(item["branch"], "mahler/5-wired-the-exporter")   # the rebuild resumes it
        self.assertIsNone(self.led.lease("x", 5))
        self.assertEqual(ping.call_args[0][0], "Rebuilding — x #5")

    def test_rebuild_pr_is_not_reported_as_unowned(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.mergeable = "CONFLICTING"
        self.gh.rollup = []
        self.gh.prs = [self._open(88, 5)]

        ping = self.ship()

        self.assertEqual(self.unowned_pings(ping), [])
        self.assertEqual(self.item()["pr"], None)
        self.assertIsNotNone(self.led.get_kv("unowned-rebuild:x#88"))

    def test_mergeability_not_known_yet_waits(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.mergeable = "UNKNOWN"
        self.ship()
        self.assertEqual(self.gh.merged, [])
        self.assertEqual(self.item()["state"], "verifying")

    def test_unknown_refresh_dispatches_normal_states(self):
        for result in ("CONFLICTING", "MERGEABLE", "pending", "red", "CLOSED", "MERGED"):
            with self.subTest(result=result):
                self.led.set_state("x", 5, "verifying", pr=88)
                self.gh.view_state = "OPEN"
                self.gh.mergeable = "UNKNOWN"
                self.gh.rollup = [{"state": "SUCCESS"}]
                self.led.set_kv("mergeability:x#5:88", "")
                self.ship()
                self.ship()
                def refresh(_):
                    if result in ("pending", "red"):
                        self.gh.rollup = [{"state": "PENDING" if result == "pending" else "FAILURE"}]
                    elif result in ("CLOSED", "MERGED"):
                        self.gh.view_state = result
                    else:
                        self.gh.mergeable = result
                with mock.patch.object(self.gh, "pr_refresh_mergeability", side_effect=refresh) as force, \
                        mock.patch.object(ship, "_red_ci") as red:
                    self.ship()
                force.assert_called_once_with(88)
                if result == "CONFLICTING":
                    self.assertEqual(self.item()["state"], "ready")
                    self.assertEqual(self.item()["attempts"], 0)
                elif result in ("MERGEABLE", "MERGED"):
                    self.assertEqual(self.item()["state"], "shipped")
                elif result == "CLOSED":
                    self.assertEqual(self.item()["state"], "ready")
                else:
                    self.assertEqual(self.item()["state"], "verifying")
                    self.assertEqual(red.called, result == "red")

    def test_refresh_uses_changed_target_for_conflict_and_keeps_merge_guards(self):
        self.led.upsert_item("x", 5, pr=88, attempts=2)
        self.gh.mergeable = "UNKNOWN"
        self.ship()
        self.ship()
        original = self.gh.pr_view(88)
        fresh = dict(original, mergeable="CONFLICTING", baseRefName="release", headRefOid="new")
        with mock.patch.object(self.gh, "pr_view", side_effect=[original, fresh]):
            self.ship()
        self.assertEqual(self.item()["attempts"], 2)
        self.assertIn("conflicts with release", self.last_event())
        self.assertFalse(self.led.get_kv("mergeability:x#5:88"))
        self.led.set_state("x", 5, "verifying", pr=88)
        self.ship()
        self.ship()
        fresh = dict(original, mergeable="MERGEABLE")
        changed = dict(fresh, headRefOid="changed-again")
        with mock.patch.object(self.gh, "pr_view", side_effect=[original, fresh, changed]), \
                mock.patch.object(self.gh, "base_in_head") as ancestry:
            self.ship()
        ancestry.assert_not_called()
        self.assertEqual(self.gh.merged, [])

    def test_refresh_reread_failure_waits_safely(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.mergeable = "UNKNOWN"
        self.ship()
        self.ship()
        original = self.gh.pr_view(88)
        with mock.patch.object(self.gh, "pr_view", side_effect=[original, gh_module.GHError("reread")]):
            self.ship()
        self.assertEqual(self.item()["state"], "verifying")
        self.assertIn("reread", self.led.get_kv("mergeability:x#5:88"))
        self.assertEqual(self.gh.merged, [])

    def test_unknown_refresh_backoff_survives_context_restart(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.mergeable = "UNKNOWN"
        for rollup in ([{"state": "SUCCESS"}], []):
            with self.subTest(rollup=rollup):
                self.gh.rollup = rollup
                self.led.set_kv("mergeability:x#5:88", "")
                with mock.patch.object(self.gh, "pr_refresh_mergeability") as force, \
                        mock.patch.object(self.ctx, "say") as say:
                    for tick in range(10):
                        self.ship()
                        self.assertEqual(force.call_count, min(max(tick - 1, 0), 3))
                    self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
                    with mock.patch.object(self.led, "now", return_value=NOW + timedelta(days=1)):
                        self.ship()
                        self.ship()
                    self.assertEqual(force.call_count, 4)
                    self.assertNotIn("CI still running", str(say.call_args_list))
                self.assertEqual(self.item()["state"], "verifying")
                self.assertEqual(self.gh.merged, [])
                ci = json.loads(self.led.get_kv("ci:x#5:88"))
                self.assertEqual(ci["state"], "green" if rollup else "none")

    def test_unknown_changed_identity_restarts_observations(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.mergeable = "UNKNOWN"
        with mock.patch.object(self.gh, "pr_refresh_mergeability") as force:
            self.ship()
            self.ship()
            self.gh.head_sha = "new"
            self.ship()
            force.assert_not_called()
            view = dict(self.gh.pr_view(88), baseRefName="release")
            with mock.patch.object(self.gh, "pr_view", return_value=view):
                self.ship()
                self.ship()
                force.assert_not_called()
                self.ship()
                force.assert_called_once()
        self.assertEqual(self.gh.merged, [])

    def test_unknown_refresh_error_is_rate_limited_and_other_items_continue(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.mergeable = "UNKNOWN"
        self.ship()
        self.ship()
        self.led.upsert_item("x", 6, state="verifying", pr=89)
        with mock.patch.object(self.gh, "pr_refresh_mergeability", side_effect=gh_module.GHError("offline")) as force:
            for _ in range(4):
                self.ship()
            self.assertEqual(force.call_count, 2)  # one attempt per item
            with mock.patch.object(self.led, "now", return_value=NOW + timedelta(minutes=5)):
                self.ship()
            self.assertEqual(force.call_count, 4)
        self.assertIn("offline", self.led.get_kv("mergeability:x#5:88"))
        self.assertEqual(self.item(6)["state"], "verifying")

    def test_unknown_refresh_rechecks_session_lease(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.mergeable = "UNKNOWN"
        self.ship()
        self.ship()
        def refresh(_):
            self.gh.mergeable = "CONFLICTING"
            self.led.claim("x", 5, "interactive:mike", "interactive", 30)
        with mock.patch.object(self.gh, "pr_refresh_mergeability", side_effect=refresh):
            self.ship()
        self.assertEqual(self.item()["state"], "working")
        self.assertEqual(self.item()["pr"], 88)
        self.assertEqual(self.gh.merged, [])

    def test_unknown_pending_checks_still_timeout(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.mergeable = "UNKNOWN"
        self.gh.rollup = [{"state": "PENDING"}]
        self.ship()
        with mock.patch.object(self.led, "now", return_value=NOW + timedelta(days=1)):
            self.ship()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertIn("CI still running", self.wait_record()["reason"])

    def test_capacity_recovery_resets_waits_before_real_shipping(self):
        for role in ("fix", "review"):
            for condition in ("pending", "UNKNOWN", "queued"):
                with self.subTest(role=role, condition=condition):
                    self.led.set_state("x", 5, "needs_you", pr=88, question="capacity")
                    self.led.set_kv("capacity-stranded:x#5", json.dumps({
                        "role": role, "pr": 88, "at": self.item()["state_changed_at"]}))
                    old = json.dumps({"sha": "abc123", "since": iso(NOW - timedelta(days=1)),
                                      "state": "pending"})
                    for prefix in ("ci", "mergeability", "queue"):
                        self.led.set_kv(f"{prefix}:x#5:88", old)
                        self.led.set_kv(f"{prefix}:x#6:89", old)
                    self.led.set_kv("review:x#5", json.dumps({"sha": "abc123", "verdict": "pass", "pr": 88}))
                    self.led.set_kv("fix:x#5:88", "evidence")
                    self.gh.mergeable = "UNKNOWN" if condition == "UNKNOWN" else "MERGEABLE"
                    self.gh.rollup = [{"state": "PENDING" if condition == "pending" else "SUCCESS"}]
                    self.ship()
                    self.assertEqual(self.item()["state"], "waiting")
                    expire_waits(self.led)
                    self.ship()
                    self.assertEqual(self.item()["state"], "verifying")
                    self.assertEqual(self.gh.merged, [])
                    queue = json.loads(self.led.get_kv("queue:x#5:88"))
                    self.assertEqual(queue["sha"], "abc123")
                    self.assertEqual(queue["since"], iso(NOW))
                    self.assertEqual(self.led.get_kv("fix:x#5:88"), "evidence")
                    self.assertEqual(json.loads(self.led.get_kv("review:x#5"))["verdict"], "pass")
                    for prefix in ("ci", "mergeability", "queue"):
                        self.assertEqual(self.led.get_kv(f"{prefix}:x#6:89"), old)

    def test_no_ci_configured_counts_as_green(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = []
        self.ship()
        self.assertEqual(self.gh.merged, [88])

    def test_unvettable_catalog_parks_before_review_once_per_head(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        with mock.patch.object(self.gh, "dependency_files", return_value=(
                {}, {"gradle/libs.versions.toml": '[libraries]\nx={module="a:b",version="1.+"}'})), \
                mock.patch.object(ship, "_start_review_run") as review_start, \
                mock.patch.object(ship, "_review_triggered_fix") as fix:
            self.ship()
            self.assertEqual(self.item()["state"], "waiting")
            self.assertEqual(len(self.gh.comments), 1)
            self.assertIn("dependency vetting", self.gh.comments[0])
            self.assertIn("1.+", self.gh.comments[0])
            self.led.set_state("x", 5, "verifying", "retry same head")
            self.ship()
            self.assertEqual(len(self.gh.comments), 1)
            review_start.assert_not_called()
            fix.assert_not_called()
            self.assertEqual(self.gh.merged, [])

    def test_dependency_vetting_block_prevents_merge_request(self):
        self.led.upsert_item("x", 5, pr=88)
        with mock.patch.object(
                self.gh, "dependency_files",
                return_value=({}, {"package.json": '{"dependencies":{"unsafe":"*"}}'})), \
                mock.patch.object(ship.dependency_vetting, "vet",
                                  return_value=((), "recent package publication")) as vet:
            self.ship()
        vet.assert_called_once()
        self.assertEqual(self.gh.merged, [])

    def test_dependency_gate_failures_never_request_merge(self):
        from tests.test_dependency_vetting import npm_files, Response
        from urllib.error import URLError
        for failure in ("missing", "recent", "high", "critical", "unresolved",
                        "ambiguous", "registry", "osv"):
            with self.subTest(failure=failure):
                self.led.upsert_item("x", 5, pr=88)
                files = npm_files()
                if failure == "unresolved":
                    del files["package-lock.json"]
                if failure == "ambiguous":
                    files["yarn.lock"] = "unsupported"
                def opener(request, timeout):
                    if request.full_url == "https://api.osv.dev/v1/query":
                        if failure == "osv":
                            raise URLError("OSV offline")
                        return Response({"vulns": [{"id": "OSV-1", "database_specific": {
                            "severity": failure.upper()}}]} if failure in ("high", "critical") else {})
                    if failure == "registry":
                        raise URLError("registry offline")
                    if failure == "missing":
                        return Response({})
                    return Response({"versions": {"1.2.3": {}}, "time": {
                        "created": "2999-01-01T00:00:00Z" if failure == "recent"
                        else "2020-01-01T00:00:00Z"}})
                with mock.patch.object(self.gh, "dependency_files", return_value=({}, files)), \
                        mock.patch.object(ship.dependency_vetting, "urlopen", side_effect=opener):
                    self.ship()
                self.assertEqual(self.gh.merged, [])

    def _assert_resolved_dependency_gate(self, files):
        from tests.test_dependency_vetting import SwiftGradleTests
        for blocked in (True, False):
            with self.subTest(blocked=blocked):
                self.led.upsert_item("x", 5, pr=88, state="verifying")
                opener = SwiftGradleTests().opener(vulns=[{
                    "id": "OSV-test", "database_specific": {"severity": "HIGH"}
                }] if blocked else [])
                with mock.patch.object(self.gh, "dependency_files", return_value=({}, files())), \
                        mock.patch.object(ship.dependency_vetting, "urlopen", side_effect=opener):
                    self.ship()
                self.assertEqual(self.gh.merged, [] if blocked else [88])

    def test_gate_evidence_comment_includes_gradle_wrapper_line(self):
        dv = ship.dependency_vetting
        dep = dv.Dependency("gradle-wrapper", "gradle",
                            "https://services.gradle.org/distributions/gradle-9.9.1-bin.zip", "9.9.1")
        finding = dv.Finding(dep, "2026-01-01T12:00:00+00:00", "Gradle Inc.", dep.declaration,
                             (), False, False, note="distributionSha256Sum absent")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "dependency_files", return_value=({}, {"x": "y"})), \
                mock.patch.object(dv, "changed_dependencies", return_value=[dep]), \
                mock.patch.object(dv, "vet", return_value=((finding,), None)), \
                mock.patch.object(ship, "_start_review_run"):
            ship._review_gate(self.ctx, "x", self.item(), 88, self.gh.pr_view(88))
        marker = f"<!-- mahler:dependency-vetting sha={self.gh.head_sha} -->"
        comments = [c for c in self.gh.comments if marker in c]
        self.assertEqual(len(comments), 1)
        self.assertIn("- gradle-wrapper gradle@9.9.1: first published", comments[0])
        self.assertIn("distributionSha256Sum absent", comments[0])

    def test_swift_gate_runs_before_merge(self):
        from tests.test_dependency_vetting import swift_files
        self._assert_resolved_dependency_gate(swift_files)

    def test_gradle_gate_runs_before_merge(self):
        from tests.test_dependency_vetting import gradle_files
        self._assert_resolved_dependency_gate(gradle_files)

    def test_clean_dependency_gate_proceeds_to_merge(self):
        from tests.test_dependency_vetting import npm_files, DependencyVettingTests
        self.led.upsert_item("x", 5, pr=88)
        opener, calls = DependencyVettingTests().opener()
        with mock.patch.object(self.gh, "dependency_files", return_value=({}, npm_files())), \
                mock.patch.object(ship.dependency_vetting, "urlopen", side_effect=opener):
            self.ship()
        self.assertEqual(self.gh.merged, [88])
        self.assertEqual(len(calls), 2)

    def test_manifest_formatting_change_skips_vetter(self):
        from tests.test_dependency_vetting import npm_files
        self.led.upsert_item("x", 5, pr=88)
        before = npm_files()
        after = dict(before)
        after["package.json"] += "\n"
        with mock.patch.object(self.gh, "dependency_files", return_value=(before, after)), \
                mock.patch.object(ship.dependency_vetting, "vet") as vet:
            self.ship()
        vet.assert_not_called()
        self.assertEqual(self.gh.merged, [88])

    def test_unchanged_dependency_set_skips_vetter_and_keeps_merge_flow(self):
        self.led.upsert_item("x", 5, pr=88)
        with mock.patch.object(self.gh, "dependency_files", return_value=({}, {})), \
                mock.patch.object(ship.dependency_vetting, "vet") as vet:
            self.ship()
        vet.assert_not_called()
        self.assertEqual(self.gh.merged, [88])

    def test_review_gate_vets_dependencies_stores_evidence_and_posts_comment(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        before = {
            "gradle/libs.versions.toml": '[versions]\ncast = "22.3.1"\n',
            "gradle.lockfile": "com.google.android.gms:play-services-cast-framework:22.3.1=runtimeClasspath\n",
        }
        after = {
            "gradle/libs.versions.toml": '[versions]\ncast = "23.0.0"\n',
            "gradle.lockfile": "com.google.android.gms:play-services-cast-framework:23.0.0=runtimeClasspath\n",
        }
        dep = ship.dependency_vetting.Dependency(
            ecosystem="gradle",
            name="play-services-cast-framework",
            declaration="cast = 23.0.0",
            version="23.0.0",
        )
        finding = ship.dependency_vetting.Finding(
            dependency=dep,
            first_published="2026-10-15T00:00:00+00:00",
            publisher="Google LLC",
            source="https://maven.google.com",
            advisories=(),
            blocked=False,
            recent=False,
        )
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "dependency_files", return_value=(before, after)), \
                mock.patch.object(ship.dependency_vetting, "vet", return_value=((finding,), None)) as mock_vet, \
                mock.patch.object(ship, "_start_review_run") as mock_start:
            ship._review_gate(self.ctx, "x", self.item(), 88, self.gh.pr_view(88))
        mock_vet.assert_called_once()
        mock_start.assert_called_once()

        sha = self.gh.head_sha
        evidence_raw = self.led.get_kv(f"dependency-vetting-evidence:x#5:88:{sha}")
        self.assertIsNotNone(evidence_raw)
        evidence = json.loads(evidence_raw)
        self.assertFalse(evidence.get("clean"))
        self.assertEqual(len(evidence.get("findings", [])), 1)
        self.assertEqual(evidence["findings"][0]["name"], "play-services-cast-framework")
        self.assertEqual(evidence["findings"][0]["version"], "23.0.0")

        marker = f"<!-- mahler:dependency-vetting sha={sha} -->"
        matching_comments = [c for c in self.gh.comments if marker in c]
        self.assertEqual(len(matching_comments), 1)
        self.assertIn("play-services-cast-framework@23.0.0", matching_comments[0])

        context = ship.review.start_context(self.ctx, "x", self.item(), 88, sha)
        self.assertIn(f"Dependency-vetting gate evidence (head {sha}):", context)
        self.assertIn("play-services-cast-framework@23.0.0", context)

    def test_dependency_vetting_failure_parks_once_without_review_or_fix(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        before = {"gradle.lockfile": "org.example:demo:1.2.2=runtimeClasspath\n"}
        after = {"gradle.lockfile": "org.example:demo:1.2.3=runtimeClasspath\n"}
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "dependency_files", return_value=(before, after)), \
                mock.patch.object(ship.dependency_vetting, "vet", return_value=((), "recent package publication")), \
                mock.patch.object(ship, "_start_review_run") as mock_start, \
                mock.patch.object(ship, "_review_triggered_fix") as mock_fix:
            ship._review_gate(self.ctx, "x", self.item(), 88, self.gh.pr_view(88))
        mock_start.assert_not_called()
        mock_fix.assert_not_called()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertIn("dependency vetting blocked", self.last_event())
        self.assertIsNone(self.led.lease("x", 5))
        comment_count = len(self.gh.comments)
        self.assertGreaterEqual(comment_count, 1)

        # Calling again on unchanged head should not post another duplicate comment
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "dependency_files", return_value=(before, after)), \
                mock.patch.object(ship.dependency_vetting, "vet", return_value=((), "recent package publication")):
            ship._vet_pr_dependencies(self.ctx, "x", self.item(), 88, self.gh, self.gh.pr_view(88))
        self.assertEqual(len(self.gh.comments), comment_count)

    def test_dependency_vetting_advisory_block_starts_fix_run_not_wait(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        before = {"package.json": '{"dependencies": {}}'}
        after = {"package.json": '{"dependencies": {"ws": "8.0.0"}}'}
        from mahler.dependency_vetting import VetResult
        vet_res = VetResult((), "high/critical advisory: ws")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "dependency_files", return_value=(before, after)), \
                mock.patch.object(ship.dependency_vetting, "vet", return_value=vet_res), \
                mock.patch.object(ship, "_review_triggered_fix") as fix:
            allowed = ship._vet_pr_dependencies(self.ctx, "x", self.item(), 88, self.gh, self.gh.pr_view(88))
        self.assertFalse(allowed)
        fix.assert_called_once()
        self.assertIn("high/critical advisory: ws", fix.call_args.args[5])
        self.assertFalse(self.led.get_kv("wait:x#5"))
        self.assertNotEqual(self.item()["state"], "waiting")

    def test_dependency_vetting_age_pin_starts_fix_with_exact_version(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        eligible = (self.led.now() + timedelta(days=8)).isoformat()
        vet_res = ship.dependency_vetting.VetResult(
            (), "published less than 14 days ago: child", eligible_at=eligible,
            fix_pins={"child": "1.2.4"})
        with mock.patch.object(self.gh, "dependency_files", return_value=(
                {"package.json": '{"dependencies": {}}'},
                {"package.json": '{"dependencies": {"child": "1.2.5"}}'})), \
                mock.patch.object(ship.dependency_vetting, "vet", return_value=vet_res), \
                mock.patch.object(ship, "_review_triggered_fix") as fix:
            allowed = ship._vet_pr_dependencies(self.ctx, "x", self.item(), 88,
                                                self.gh, self.gh.pr_view(88))
        self.assertFalse(allowed)
        fix.assert_called_once()
        self.assertIn("child", fix.call_args.args[5])
        self.assertIn("1.2.4", fix.call_args.args[5])
        self.assertFalse(self.led.get_kv("wait:x#5"))

    def test_dependency_vetting_real_transitive_pin_reaches_fix_prompt(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        def lock(child):
            packages = {"": {"dependencies": {"parent": "1.0.0"}},
                        "node_modules/parent": {"version": "1.0.0"}}
            if child:
                packages["node_modules/parent"]["dependencies"] = {"child": "^1.2.0"}
                packages["node_modules/child"] = {"version": "1.2.5"}
            return {"package.json": '{"dependencies":{"parent":"1.0.0"}}',
                    "package-lock.json": json.dumps({"lockfileVersion": 3, "packages": packages})}
        now = datetime.now(timezone.utc)
        def request(url, *, data=None, opener=None):
            if "api.osv.dev" in url:
                return {"vulns": []}
            return {"versions": {"1.2.5": {}, "1.2.4": {}},
                    "time": {"1.2.5": (now - timedelta(days=2)).isoformat(),
                             "1.2.4": (now - timedelta(days=30)).isoformat()}}
        with mock.patch.object(self.gh, "dependency_files", return_value=(lock(False), lock(True))), \
                mock.patch.object(ship.dependency_vetting, "_request_json", side_effect=request), \
                mock.patch.object(ship, "_review_triggered_fix") as fix:
            allowed = ship._vet_pr_dependencies(self.ctx, "x", self.item(), 88,
                                                self.gh, self.gh.pr_view(88))
        self.assertFalse(allowed)
        fix.assert_called_once()
        self.assertIn("child@1.2.4", fix.call_args.args[5])
        self.assertNotEqual(self.item()["state"], "waiting")

    def test_dependency_vetting_age_block_still_waits_not_fix(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        from mahler.ledger import iso
        eligible_str = iso(self.led.now() + timedelta(days=8))
        from mahler.dependency_vetting import VetResult
        vet_res = VetResult((), "published less than 14 days ago: ws", eligible_at=eligible_str)
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "dependency_files", return_value=(
                    {"package.json": '{"dependencies": {}}'},
                    {"package.json": '{"dependencies": {"ws": "8.0.0"}}'})), \
                mock.patch.object(ship.dependency_vetting, "vet", return_value=vet_res), \
                mock.patch.object(ship, "_review_triggered_fix") as fix:
            allowed = ship._vet_pr_dependencies(self.ctx, "x", self.item(), 88, self.gh, self.gh.pr_view(88))
        self.assertFalse(allowed)
        fix.assert_not_called()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.wait_record()["cause"], "dependency_vetting")

    def test_dependency_vetting_age_block_sets_next_at_to_eligible_time(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        before = {"package.json": '{"dependencies": {}}'}
        after = {"package.json": '{"dependencies": {"safe-package": "1.2.3"}}'}
        from mahler.ledger import parse, iso
        eligible_str = iso(self.led.now() + timedelta(days=8))

        from mahler.dependency_vetting import VetResult, Finding, Dependency
        dep = Dependency("npm", "safe-package", "1.2.3", "1.2.3")
        finding = Finding(dep, iso(self.led.now() - timedelta(days=6)), "Publisher", "https://example.test",
                          (), True, True, eligible_at=eligible_str)
        vet_res = VetResult((finding,), "published less than 14 days ago: safe-package", eligible_at=eligible_str)

        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "dependency_files", return_value=(before, after)), \
                mock.patch.object(ship.dependency_vetting, "vet", return_value=vet_res):
            allowed = ship._vet_pr_dependencies(self.ctx, "x", self.item(), 88, self.gh, self.gh.pr_view(88))

        self.assertFalse(allowed)
        self.assertEqual(self.item()["state"], "waiting")
        rec = self.wait_record()
        self.assertEqual(rec["cause"], "dependency_vetting")
        self.assertEqual(rec["wake"]["eligible_at"], eligible_str)
        # next_at is set to the eligible time (plus margin), not the 15-minute backoff
        self.assertGreaterEqual(parse(rec["next_at"]), parse(eligible_str))
        self.assertGreater(parse(rec["next_at"]) - self.led.now(), timedelta(days=7))


    def test_review_missing_gate_evidence_suppresses_fix_and_parks(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        finding_text = (
            "lacks required evidence from the conductor's dependency-vetting gate. "
            "The conductor has not posted gate evidence for PR #788"
        )
        self.led.set_kv(
            "review:x#5",
            json.dumps({"sha": self.gh.head_sha, "pr": 88, "verdict": "fail", "findings": finding_text}),
        )
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "start") as mock_start:
            ship._review_triggered_fix(self.ctx, "x", self.item(), 88, self.gh.pr_view(88), finding_text)
            mock_start.assert_not_called()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertIn("missing or disputed", self.last_event())
        self.assertIsNone(self.led.lease("x", 5))

    # ---- mahler#1561: vetting parks become bounded waits ----

    def _clock(self):
        self.t = NOW
        self.led.clock = lambda: self.t

    def _tick(self, **delta):
        self.t += timedelta(**delta)
        return self.ship()

    def test_vetting_gate_failure_waits_then_recovers_on_same_head(self):
        self._clock()
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        self.led.claim("x", 5, ship.CONDUCTOR, "auto", 60, capacity=False)
        with mock.patch.object(self.gh, "dependency_files",
                               side_effect=ship.GHError("fatal: Needed a single revision")):
            self.ship()
            self.assertEqual(self.item()["state"], "waiting")
            rec = self.wait_record()
            self.assertEqual(rec["cause"], "dependency_vetting")
            self.assertEqual((rec["resume"], rec["wake"]["pr"]), ("verifying", 88))
            self.assertIsNone(self.led.lease("x", 5))
            self._tick(minutes=5)                      # not due: nothing happens
            self.assertEqual(self.item()["state"], "waiting")
            self._tick(minutes=15)                     # due, still failing
            self.assertEqual(self.item()["state"], "waiting")
            self.assertEqual(self.wait_record()["checks"], 1)
            self.assertEqual(self.gh.merged, [])
        self.assertEqual(len(self.gh.comments), 1)
        self.t += timedelta(minutes=60)                # repaired: same head, gate passes
        with mock.patch.object(ship, "_review_gate"):
            self.ship()
        self.assertEqual(self.item()["state"], "verifying")
        self.assertFalse(self.led.get_kv("wait:x#5"))
        self.assertEqual(len(self.gh.comments), 1)

    def test_registry_timeout_has_two_attempts_and_bounded_wait_then_recovers(self):
        from tests.test_dependency_vetting import MavenRepositoryTests
        files, clean, _, _ = MavenRepositoryTests().fixture()
        self._clock()
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        attempts = []
        def offline(request, timeout):
            attempts.append(request.full_url)
            raise TimeoutError("registry timed out")
        with mock.patch.object(self.gh, "dependency_files", return_value=({}, files)), \
                mock.patch.object(ship.dependency_vetting, "urlopen", side_effect=offline):
            self.ship()
            self.assertEqual(len(attempts), 2)
            self.assertEqual(self.wait_record()["cause"], "dependency_vetting")
            self.assertEqual(self.gh.merged, [])
            self._tick(minutes=5)
            self.assertEqual(len(attempts), 2)
            self._tick(minutes=15)
            self.assertEqual(len(attempts), 4)
            self.assertEqual(self.wait_record()["checks"], 1)
            self.assertEqual(self.gh.merged, [])
        with mock.patch.object(self.gh, "dependency_files", return_value=({}, files)), \
                mock.patch.object(ship.dependency_vetting, "urlopen", side_effect=clean), \
                mock.patch.object(ship, "_review_gate"):
            self._tick(hours=1)
        self.assertEqual(self.item()["state"], "verifying")
        self.assertFalse(self.led.get_kv("wait:x#5"))

    def test_unsupported_lockfile_names_path_and_recovers_on_corrected_head(self):
        self._clock()
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        bad = ({}, {"pnpm-lock.yaml": "lockfileVersion: 9\n"})
        with mock.patch.object(self.gh, "dependency_files", return_value=bad), \
                mock.patch.object(ship.dependency_vetting, "changed_dependencies", return_value=True), \
                mock.patch.object(ship.dependency_vetting, "vet", side_effect=ship.dependency_vetting.VettingError(
                    "unsupported dependency lockfile change: pnpm-lock.yaml")):
            self.ship()
            reason = self.wait_record()["reason"]
            self.assertIn("pnpm-lock.yaml", reason)
            self.assertIn("PR #88", reason)
            self.assertIn("Revert that dependency/lockfile update together", reason)
            self.assertIn("add vetted support", reason)
            self._tick(minutes=15)
            self.assertEqual(self.item()["state"], "waiting")
        self.gh.head_sha = "def456"                   # corrected head
        self.t += timedelta(hours=1)
        with mock.patch.object(ship, "_review_gate"):
            self.ship()
        self.assertEqual(self.item()["state"], "verifying")

    def test_evidence_wait_failing_on_lockfile_keeps_cause_and_escalates_once(self):
        self._clock()
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        text = ("lacks required evidence from the conductor's dependency-vetting gate. "
                "The conductor has not posted gate evidence")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "start"):
            ship._review_triggered_fix(self.ctx, "x", self.item(), 88, self.gh.pr_view(88), text)
        self.assertEqual(self.wait_record()["wake"]["kind"], "evidence")
        base = len(self.gh.comments)
        bad = ({}, {"pnpm-lock.yaml": "lockfileVersion: 9\n"})
        pings = 0
        with mock.patch.object(self.gh, "dependency_files", return_value=bad), \
                mock.patch.object(ship.dependency_vetting, "changed_dependencies", return_value=True), \
                mock.patch.object(ship.dependency_vetting, "vet", side_effect=ship.dependency_vetting.VettingError(
                    "unsupported dependency lockfile change: pnpm-lock.yaml")):
            pings += self._tick(minutes=15).call_count
            self.assertEqual(self.item()["state"], "waiting")
            since = self.wait_record()["since"]
            for _ in range(2):
                pings += self._tick(hours=1).call_count
            rec = self.wait_record()
            for want in ("pnpm-lock.yaml", "Revert that dependency/lockfile update together",
                         "add vetted support"):
                self.assertIn(want, rec["reason"])
                self.assertIn(want, waits._last_state_reason(self.led, "x", 5))
            self.assertEqual(len(self.gh.comments) - base, 1)
            self.assertIn("pnpm-lock.yaml", self.gh.comments[-1])
            self.assertEqual(rec["since"], since)
            self.t += timedelta(hours=self.ctx.policy("x")["wait_escalate_hours"] + 1)
            pings += self.ship().call_count
        item = self.item()
        self.assertEqual(item["state"], "needs_you")
        self.assertIn("pnpm-lock.yaml", item["question"])
        self.assertIn("Revert that dependency/lockfile update together", item["question"])
        self.assertEqual(pings, 1)

    def test_vetting_wait_persistent_failure_escalates_once_keeping_since(self):
        self._clock()
        self.led.upsert_item("x", 5, pr=88)
        with mock.patch.object(self.gh, "dependency_files", side_effect=ship.GHError("boom")):
            self.ship()
            since = self.wait_record()["since"]
            pings = 0
            for _ in range(60):
                ping = self._tick(hours=2)
                pings += ping.call_count
                if self.item()["state"] != "waiting":
                    break
                self.assertEqual(self.wait_record()["since"], since)
        item = self.item()
        self.assertEqual(item["state"], "needs_you")
        self.assertIn("PR #88", item["question"])
        self.assertIn("boom", item["question"])
        self.assertIn("retry now", item["options"])
        self.assertEqual(pings, 1)
        self._tick(hours=6)
        self.assertEqual(self.item()["state"], "needs_you")
        self.assertEqual(len(self.gh.comments), 1)

    def test_vetting_wait_age_survives_resume_and_fail_again(self):
        self._clock()
        self.led.upsert_item("x", 5, pr=88)
        fail = mock.patch.object(self.gh, "dependency_files", side_effect=ship.GHError("boom"))
        with fail:
            self.ship()
            since = self.wait_record()["since"]
            self.t += timedelta(hours=1)
            self.led.set_state("x", 5, "verifying", "manual resume")   # resumed, fails again
            self.ship()
        rec = self.wait_record()
        self.assertEqual(rec["since"], since)

    def test_vetting_wait_age_and_checks_survive_late_retry_now(self):
        self._clock()
        self.led.upsert_item("x", 5, pr=88)
        fail = mock.patch.object(self.gh, "dependency_files", side_effect=ship.GHError("boom"))
        with fail:
            self.ship()
            since = self.wait_record()["since"]
            expire_waits(self.led)
            self._tick(minutes=15)
            self.assertEqual(self.wait_record()["checks"], 1)

            self.t += timedelta(hours=13)
            sync.resume_item(self.led, "x", 5, "retry now")
            self.ship()

        record = self.wait_record()
        self.assertEqual(record["since"], since)
        self.assertEqual(record["checks"], 1)

    def test_evidence_only_review_failure_gets_fresh_review_on_unchanged_head(self):
        self.cfg["platforms"]["cline-free"]["enabled"] = True
        self.cfg["routing"]["build"].insert(2, "cline-free")
        self.cfg["routing"]["plan-check"].insert(1, "cline-free")
        self._clock()
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        text = ("lacks required evidence from the conductor's dependency-vetting gate. "
                "The conductor has not posted gate evidence")
        self.led.set_kv("review:x#5", json.dumps(
            {"sha": self.gh.head_sha, "pr": 88, "verdict": "fail", "findings": text}))
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "start") as fix:
            ship._review_triggered_fix(self.ctx, "x", self.item(), 88, self.gh.pr_view(88), text)
            fix.assert_not_called()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.wait_record()["wake"]["kind"], "evidence")
        self.t += timedelta(minutes=15)
        self.ship()                                    # wake: gate re-run, stale review dropped
        self.assertEqual(self.item()["state"], "verifying")
        self.assertIsNone(self.led.get_kv("review:x#5"))
        evidence = json.loads(self.led.get_kv(f"dependency-vetting-evidence:x#5:88:{self.gh.head_sha}"))
        self.assertTrue(evidence["clean"])
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "_start_review_run") as review_start:
            ship._review_gate(self.ctx, "x", self.item(), 88, self.gh.pr_view(88))
        review_start.assert_called_once()

    def test_review_start_never_spawns_cline_probe(self):
        self.cfg["platforms"]["cline-free"]["enabled"] = True
        self.cfg["routing"]["review"] = ["cline-free"]
        self.led.upsert_item("x", 5, state="verifying", pr=88,
                             labels=json.dumps(["size:m"]))
        original_run = subprocess.run

        def reject_cline(argv, *args, **kwargs):
            if os.path.basename(argv[0]) == "cline":
                raise AssertionError("ship review-start spawned cline")
            return original_run(argv, *args, **kwargs)

        with mock.patch.object(platforms, "cline_exe", return_value="cline"), \
                mock.patch("subprocess.run", side_effect=reject_cline) as run, \
                mock.patch.object(router, "pick_for_project",
                                  return_value=("cline-free", [])):
            probe = platforms.probe_cline_model
            ship._start_review_run(self.ctx, "x", self.item(), 88,
                                   {"headRefName": self.item()["branch"]}, self.gh.head_sha)
        probe.assert_any_call(self.cfg["platforms"]["cline-free"],
                              "cline-free/solar-mini4")
        run.assert_not_called()

    def _park_legacy(self, n, reason, pr=88):
        self.led.upsert_item("x", n, pr=pr, state="verifying", labels=json.dumps(["size:m"]))
        self.led.set_state("x", n, "parked", reason)

    LEGACY_GATE = ("PR #88 dependency vetting blocked: unsupported dependency lockfile change: "
                   "pnpm-lock.yaml. Provide resolvable exact dependency pins and publication/advisory "
                   "evidence, or replace the blocked dependency, then resume shipping.")
    LEGACY_EVIDENCE = ("PR #88: review blocked because conductor dependency-vetting gate evidence "
                       "was missing or disputed. Check gate evidence for this head, then resume shipping.")

    def test_migration_recovers_both_legacy_shapes_despite_old_marker_and_is_idempotent(self):
        self.led.set_kv("waits-migrated:x", "1")
        self._park_legacy(5, self.LEGACY_GATE)
        self._park_legacy(6, self.LEGACY_EVIDENCE)
        self.led.set_state("x", 6, "parked", self.LEGACY_EVIDENCE)
        self.led.upsert_item("x", 6, pr=88)
        self.ship()
        for n, kind in ((5, "gate"), (6, "evidence")):
            self.assertEqual(self.item(n)["state"], "waiting")
            self.assertEqual(self.wait_record(n)["wake"]["kind"], kind)
        self.assertIn("pnpm-lock.yaml", self.wait_record(5)["reason"])
        self.assertEqual(self.led.q1("SELECT COUNT(*) c FROM events WHERE kind='wait' AND number=5")["c"], 1)
        self.ship()
        self.assertEqual(self.led.q1("SELECT COUNT(*) c FROM events WHERE kind='wait' AND number=5")["c"], 1)

    def test_migration_leaves_manual_unrelated_closed_active_and_human_alone(self):
        self._park_legacy(5, "parked by owner: waiting for a vendor")
        self._park_legacy(6, "PR #88 failed for some other reason")
        self._park_legacy(7, self.LEGACY_GATE, pr=89)    # reason names a different PR
        self._park_legacy(8, self.LEGACY_GATE)           # human lease
        self.led.claim("x", 8, "human", "session", 30)
        self._park_legacy(9, self.LEGACY_GATE)           # active run
        self.led.create_run(project="x", number=9, role="fix", platform="p", status="running",
                            epoch=1)
        self.ship()
        for n in (5, 6, 7, 8, 9):
            self.assertEqual(self.item(n)["state"], "parked", n)
        self._park_legacy(10, self.LEGACY_GATE)
        self.led.set_kv("waits-vetting-migrated:v1:x", "")
        self.gh.view_state = "CLOSED"
        self.ship()
        self.assertEqual(self.item(10)["state"], "parked")

    def test_migration_retries_after_pr_lookup_failure(self):
        self._park_legacy(5, self.LEGACY_GATE)
        self.gh.fail_view = {88}
        self.ship()
        self.assertEqual(self.item()["state"], "parked")
        self.assertFalse(self.led.get_kv("waits-vetting-migrated:v1:x"))
        self.gh.fail_view = set()
        self.ship()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertTrue(self.led.get_kv("waits-vetting-migrated:v1:x"))

    def test_review_with_code_defects_still_launches_fix(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        finding_text = (
            "lacks required evidence from the conductor's dependency-vetting gate | "
            "app.py: [blocking/bug] crash on null pointer"
        )
        self.led.set_kv(
            "review:x#5",
            json.dumps({"sha": self.gh.head_sha, "pr": 88, "verdict": "fail", "findings": finding_text}),
        )
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "start", return_value=True) as mock_start:
            ship._review_triggered_fix(self.ctx, "x", self.item(), 88, self.gh.pr_view(88), finding_text)
            mock_start.assert_called_once()
        self.assertNotEqual(self.item()["state"], "parked")

    def test_gradle_bump_vetting_review_pass_no_fix_loop(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        before = {"gradle.lockfile": "com.google.android.gms:play-services-cast-framework:22.3.1=runtimeClasspath\n"}
        after = {"gradle.lockfile": "com.google.android.gms:play-services-cast-framework:23.0.0=runtimeClasspath\n"}
        dep = ship.dependency_vetting.Dependency(
            ecosystem="gradle",
            name="play-services-cast-framework",
            declaration="cast = 23.0.0",
            version="23.0.0",
        )
        finding = ship.dependency_vetting.Finding(
            dependency=dep,
            first_published="2026-10-15T00:00:00+00:00",
            publisher="Google LLC",
            source="https://maven.google.com",
            advisories=(),
            blocked=False,
            recent=False,
        )
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "dependency_files", return_value=(before, after)), \
                mock.patch.object(ship.dependency_vetting, "vet", return_value=((finding,), None)), \
                mock.patch.object(ship, "_start_review_run") as mock_start:
            ship._review_gate(self.ctx, "x", self.item(), 88, self.gh.pr_view(88))
        mock_start.assert_called_once()

        # Review finishes with pass
        self.led.create_run(id=10, project="x", number=5, role="review", platform="claude",
                            epoch=1, status="ended", outcome="REVIEW-PASS")
        self.led.set_kv("review:x#5", json.dumps({
            "sha": self.gh.head_sha, "pr": 88, "verdict": "pass", "run_id": 10, "classified": []
        }))
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "dependency_files", return_value=(before, after)), \
                mock.patch.object(ship.dependency_vetting, "vet", return_value=((finding,), None)), \
                mock.patch.object(ship, "_merge_queued") as mock_merge, \
                mock.patch.object(ship, "_review_triggered_fix") as mock_fix:
            ship._review_gate(self.ctx, "x", self.item(), 88, self.gh.pr_view(88))
        mock_merge.assert_called_once()
        mock_fix.assert_not_called()

    def test_review_missing_gate_evidence_in_classified_suppresses_fix(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        classified = [
            {
                "severity": "blocking",
                "category": "acceptance-criteria",
                "scenario": "lacks required evidence from the conductor's dependency-vetting gate",
                "consequence": "unvetted dependency",
                "location": "build.gradle:12",
            },
            {
                "severity": "nonblocking",
                "category": "style",
                "scenario": "variable naming",
                "consequence": "cosmetic",
                "location": "app.py:1",
            },
        ]
        self.led.set_kv(
            "review:x#5",
            json.dumps({"sha": self.gh.head_sha, "pr": 88, "verdict": "fail", "classified": classified}),
        )
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "start") as mock_start:
            ship._review_triggered_fix(self.ctx, "x", self.item(), 88, self.gh.pr_view(88), "")
            mock_start.assert_not_called()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertIn("missing or disputed", self.last_event())
        self.assertIsNone(self.led.lease("x", 5))

    # ---------- a finished PR that is only behind its base (mahler#2437) ----------

    def behind(self, *results):
        """The PR lacks current base until each update in `results` is pushed.
        An update result is a (sha, unchanged) pair, None for a proven conflict,
        or an exception."""
        results = list(results)

        def update(path, branch, base, head, authorize, *, before_push):
            self.assertEqual((path, branch, base, head),
                             (self.tmp, "mahler/5-x", "main", self.gh.head_sha))
            self.assertTrue(authorize())
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            if result:
                before_push(*result)
                self.gh.head_sha = result[0]
            return result
        self.enterContext(mock.patch.object(self.gh, "base_in_head", return_value=False))
        return self.enterContext(mock.patch.object(
            self.gh, "update_reviewed_branch", create=True, side_effect=update))

    def assert_kept_on_its_pr(self, attempts=0):
        self.assertEqual((self.item()["state"], self.item()["pr"], self.item()["attempts"]),
                         ("verifying", 88, attempts))
        self.assertEqual(self.gh.merged, [])
        self.assertFalse(self.led.get_kv("reviewed-pr:x#5"))
        self.assertFalse(self.led.get_kv("review:x#5"))
        self.assertFalse(self.led.get_kv("replaced-prs:x#5"))

    def test_small_pr_behind_base_is_updated_then_merged_without_review(self):
        self.led.upsert_item("x", 5, pr=88, attempts=2, labels=json.dumps(["size:s"]))
        update = self.behind(("updated", False))
        with mock.patch("mahler.ship.start") as start:
            self.ship()
            self.assert_kept_on_its_pr(attempts=2)
            self.assertEqual(json.loads(self.led.get_kv("ci:x#5:88"))["sha"], "updated")
            self.gh.rollup = [{"state": "PENDING"}]
            self.ship()
            self.assert_kept_on_its_pr(attempts=2)
            self.gh.rollup = [{"state": "SUCCESS"}]
            with mock.patch.object(self.gh, "base_in_head", return_value=True):
                self.ship()
        update.assert_called_once()
        start.assert_not_called()
        self.assertEqual((self.gh.merged, self.item()["state"]), ([88], "shipped"))

    def test_hand_shipped_pr_behind_base_is_updated_without_a_review_pass(self):
        # Handed over by a person: no run built it and no size label is set.
        self.led.upsert_item("x", 5, pr=88)
        self.assertIsNone(self.led.last_run("x", 5))
        self.behind(("updated", True))
        self.ship()
        self.assert_kept_on_its_pr()

    def test_no_checks_still_requires_freshness(self):
        self.gh.rollup = []
        self.led.upsert_item("x", 5, pr=88)
        self.behind(("updated", True))
        self.ship()
        self.assert_kept_on_its_pr()

    def test_moving_base_updates_once_per_green_head_and_never_rebuilds(self):
        self.led.upsert_item("x", 5, pr=88)
        update = self.behind(("second", True), ("third", True))
        self.ship()
        for _ in range(5):                    # main keeps moving while CI runs
            self.gh.rollup = [{"state": "PENDING"}]
            self.ship()
        self.assertEqual(update.call_count, 1)
        self.gh.rollup = [{"state": "SUCCESS"}]
        self.ship()                           # green, but behind again
        self.assertEqual(update.call_count, 2)
        self.assert_kept_on_its_pr()

    def test_failed_update_waits_on_the_same_pr(self):
        self.led.upsert_item("x", 5, pr=88)
        self.behind(gh_module.GHError("push refused"))
        self.ship()
        self.assert_kept_on_its_pr()
        self.assertEqual(self.gh.head_sha, "abc123")

    def test_repeatedly_failing_update_ends_in_a_wait_not_a_rebuild(self):
        self.led.upsert_item("x", 5, pr=88)
        self.behind(gh_module.GHError("push refused"), gh_module.GHError("push refused"))
        self.ship()
        minutes = self.ctx.policy("x")["verify_timeout_minutes"] + 1
        self.led.clock = lambda: NOW + timedelta(minutes=minutes)
        self.ship()
        self.assertEqual((self.item()["state"], self.item()["pr"], self.item()["attempts"]),
                         ("waiting", 88, 0))
        self.assertIn("PR update failed", self.wait_record()["reason"])

    def test_conflict_found_while_updating_takes_the_rebuild_path(self):
        self.led.upsert_item("x", 5, pr=88, attempts=2)
        self.behind(None)
        self.ship()
        self.assertEqual(self.gh.merged, [])
        self.assertEqual((self.item()["state"], self.item()["pr"], self.item()["attempts"]),
                         ("ready", None, 2))
        self.assertEqual(self.item()["branch"], "mahler/5-wired-the-exporter")
        self.assertIsNone(self.led.lease("x", 5))
        self.assertIn("conflicts with main", self.last_event())

    def test_conflict_after_the_head_moved_does_not_rebuild(self):
        self.led.upsert_item("x", 5, pr=88)

        def moved(*args, **kwargs):
            self.gh.head_sha = "someone-elses-push"
            return None
        with mock.patch.object(self.gh, "base_in_head", return_value=False), \
                mock.patch.object(self.gh, "update_reviewed_branch", create=True,
                                  side_effect=moved):
            self.ship()
        self.assert_kept_on_its_pr()

    def test_conflicting_unreviewed_pr_still_rebuilds_without_an_update(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:s"]))
        self.gh.mergeable = "CONFLICTING"
        update = self.behind()
        self.ship()
        update.assert_not_called()
        self.assertEqual((self.item()["state"], self.item()["pr"]), ("ready", None))

    def assert_updated_head_waits_for_its_checks(self):
        """The head was just updated from one that had checks, and GitHub lists
        none for it yet: no merge, no review, one update, until CI reports."""
        self.gh.rollup = []                   # registered nothing yet
        with mock.patch.object(self.gh, "base_in_head", return_value=True), \
                mock.patch("mahler.ship.start") as start:
            for _ in range(3):
                self.ship()
                self.assertEqual((self.gh.merged, self.item()["state"], self.item()["pr"]),
                                 ([], "verifying", 88))
            start.assert_not_called()
            self.gh.rollup = [{"state": "SUCCESS"}]
            self.ship()
        self.assertEqual((self.gh.merged, self.item()["state"]), ([88], "shipped"))

    def test_updated_pr_without_registered_checks_does_not_merge(self):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:s"]))
        update = self.behind(("updated", True))
        self.ship()
        self.assert_updated_head_waits_for_its_checks()
        update.assert_called_once()

    def test_updated_reviewed_pr_without_registered_checks_does_not_merge(self):
        self.reviewed_pr()
        update = self.behind(("updated", True))
        self.ship()
        self.assert_updated_head_waits_for_its_checks()
        update.assert_called_once()

    def test_update_whose_push_answer_was_lost_still_waits_for_checks(self):
        self.led.upsert_item("x", 5, pr=88)

        def lost(*args, before_push):
            before_push("updated", True)
            self.gh.head_sha = "updated"
            raise gh_module.GHError("response lost")
        with mock.patch.object(self.gh, "base_in_head", return_value=False), \
                mock.patch.object(self.gh, "update_reviewed_branch", create=True,
                                  side_effect=lost):
            self.ship()
        self.assert_updated_head_waits_for_its_checks()

    def test_missing_updated_head_ci_reaches_backstop_without_required_checks(self):
        self.led.upsert_item("x", 5, pr=88)
        self.behind(("updated", True))
        self.ship()
        self.gh.rollup = []
        now = [NOW]
        self.led.now = lambda: now[0]

        def recover(*args, before_push, **kwargs):
            before_push("recovery", True)
            self.gh.head_sha = "recovery"
            return "recovery"

        with mock.patch.object(self.gh, "base_in_head", return_value=True), \
                mock.patch.object(ship, "_push_empty_commit_for_rerun", side_effect=recover) as push:
            self.ship()
            now[0] += timedelta(minutes=11)
            self.ship()
            now[0] += timedelta(minutes=11)
            self.ship()
            self.assertEqual(self.item()["state"], "waiting")
            self.assertEqual(self.wait_record()["cause"], "ci_missing")
            with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                    mock.patch.object(self.ctx, "ping") as ping:
                for _ in range(13):
                    now[0] += timedelta(hours=6)
                    waits.recheck(self.ctx, "x")
                    ship._ship_project(self.ctx, "x")
                self.assertEqual(ping.call_count, 1)
            self.assertEqual(push.call_count, 1)
        self.assertEqual((self.item()["state"], self.gh.merged), ("needs_you", []))

    def test_recovery_head_with_no_checks_cannot_merge(self):
        self.led.upsert_item("x", 5, pr=88)
        self.behind(("updated", True))
        self.ship()
        self.gh.rollup = []
        now = [NOW]
        self.led.now = lambda: now[0]

        def recover(*args, before_push, **kwargs):
            before_push("recovery", True)
            self.gh.head_sha = "recovery"
            return "recovery"

        with mock.patch.object(self.gh, "base_in_head", return_value=True), \
                mock.patch.object(ship, "_push_empty_commit_for_rerun", side_effect=recover) as push:
            self.ship()
            now[0] += timedelta(minutes=11)
            self.ship()
            self.ship()
            push.assert_called_once()
            self.assertEqual(self.gh.merged, [])
            self.assertEqual(self.gh.head_sha, "recovery")
            self.gh.rollup = [{"state": "SUCCESS"}]
            self.ship()
        self.assertEqual(self.gh.merged, [88])

    def test_behind_recovery_head_with_no_checks_cannot_merge(self):
        self.led.upsert_item("x", 5, pr=88)
        update = self.behind(("updated", True), ("recovery", True))
        self.ship()
        self.gh.rollup = []
        self.gh.merge_state = "BEHIND"
        now = [NOW]
        self.led.now = lambda: now[0]
        self.ship()
        now[0] += timedelta(minutes=11)
        self.ship()
        self.ship()
        self.assertEqual(update.call_count, 2)
        self.assertEqual((self.gh.head_sha, self.gh.merged), ("recovery", []))
        self.gh.rollup = [{"state": "SUCCESS"}]
        with mock.patch.object(self.gh, "base_in_head", return_value=True):
            self.ship()
        self.assertEqual(self.gh.merged, [88])

    def test_failed_recovery_push_keeps_original_head_requiring_checks(self):
        self.led.upsert_item("x", 5, pr=88)
        self.behind(("updated", True))
        self.ship()
        self.gh.rollup = []
        now = [NOW]
        self.led.now = lambda: now[0]

        def failed(*args, before_push, **kwargs):
            before_push("not-pushed", True)
            raise gh_module.GHError("push failed")

        with mock.patch.object(self.gh, "base_in_head", return_value=True), \
                mock.patch.object(ship, "_push_empty_commit_for_rerun", side_effect=failed) as push:
            self.ship()
            now[0] += timedelta(minutes=11)
            self.ship()
            with mock.patch.object(self.ctx, "gh", return_value=self.gh):
                now[0] += timedelta(hours=1)
                waits.recheck(self.ctx, "x")
            self.ship()
            push.assert_called_once()
        self.assertEqual((self.gh.head_sha, self.gh.merged, self.item()["state"]),
                         ("updated", [], "waiting"))

    def test_foreign_head_without_checks_followed_by_update_still_requires_ci(self):
        self.led.upsert_item("x", 5, pr=88)
        update = self.behind(("head-b", True), ("head-d", True))
        self.ship()
        self.gh.head_sha = "foreign-c"
        self.gh.rollup = []
        self.ship()
        self.assertEqual(self.gh.head_sha, "head-d")
        self.assert_updated_head_waits_for_its_checks()
        self.assertEqual(update.call_count, 2)

    def test_checks_that_never_appear_end_in_waiting_and_stay_required(self):
        self.led.upsert_item("x", 5, pr=88)
        update = self.behind(("updated", True))
        self.ship()
        self.gh.rollup = []
        with mock.patch.object(self.gh, "base_in_head", return_value=True), \
                mock.patch.object(ship, "_push_empty_commit_for_rerun",
                                  side_effect=gh_module.GHError("push failed")):
            self.ship()
            self.led.clock = lambda: NOW + timedelta(minutes=11)
            self.ship()
            self.assertEqual((self.item()["state"], self.item()["pr"], self.item()["attempts"]),
                             ("waiting", 88, 0))
            self.assertEqual(self.wait_record()["cause"], "ci_missing")
            self.assertIn("CI never started", self.wait_record()["reason"])
            # The retry preserves both the wait and its CI requirement.
            expire_waits(self.led)
            with mock.patch.object(self.ctx, "gh", return_value=self.gh):
                waits.recheck(self.ctx, "x")
            self.assertEqual(self.item()["state"], "waiting")
            self.ship()
        self.assertEqual((self.gh.merged, self.item()["state"]), ([], "waiting"))
        update.assert_called_once()

    def test_repo_without_ci_still_merges_after_an_update(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = []
        self.behind(("updated", True))
        self.ship()
        with mock.patch.object(self.gh, "base_in_head", return_value=True):
            self.ship()
        self.assertEqual((self.gh.merged, self.item()["state"]), ([88], "shipped"))

    def rebuilt_through_a_new_pr(self, **states):
        """PR 88 was replaced by a rebuild; the item now ships as PR 90."""
        self.led.upsert_item("x", 5, pr=88)
        self.gh.mergeable = "CONFLICTING"
        self.ship()
        self.assertEqual(json.loads(self.led.get_kv("replaced-prs:x#5")), {"prs": [88]})
        self.gh.mergeable = "MERGEABLE"
        self.led.set_state("x", 5, "verifying", "rebuilt")
        self.led.upsert_item("x", 5, pr=90)
        view = self.gh.pr_view
        old_state = states.get("old", "OPEN")
        self.enterContext(mock.patch.object(
            self.gh, "pr_view", side_effect=lambda n: dict(
                view(n), **({"state": old_state} if n == 88 else {}))))
        return self.enterContext(mock.patch.object(self.gh, "pr_close"))

    def test_replaced_pr_is_closed_only_once_the_new_one_merged(self):
        close = self.rebuilt_through_a_new_pr()
        self.gh.rollup = [{"state": "PENDING"}]
        self.ship()
        close.assert_not_called()
        self.gh.rollup = [{"state": "SUCCESS"}]
        self.ship()
        self.assertEqual((self.gh.merged, self.item()["state"]), ([90], "shipped"))
        close.assert_called_once_with(88, "Superseded by #90, which shipped x#5.")
        self.assertFalse(self.led.get_kv("replaced-prs:x#5"))

    def test_replaced_pr_already_closed_is_left_alone(self):
        close = self.rebuilt_through_a_new_pr(old="CLOSED")
        self.ship()
        self.assertEqual(self.item()["state"], "shipped")
        close.assert_not_called()

    def test_replaced_pr_another_item_now_ships_is_left_open(self):
        close = self.rebuilt_through_a_new_pr()
        self.led.upsert_item("x", 6, pr=88, state="needs_you", title="other")
        self.ship()
        self.assertEqual(self.item()["state"], "shipped")
        close.assert_not_called()

    def assert_shipped_despite_cleanup_error(self, error):
        self.rebuilt_through_a_new_pr().side_effect = error
        self.ship()
        self.assertEqual(self.item()["state"], "shipped")
        self.assertIsNone(self.led.lease("x", 5))
        self.assertEqual(json.loads(self.led.get_kv("replaced-prs:x#5")),
                         {"prs": [88], "shipped": 90})

    def test_github_error_closing_a_replaced_pr_never_fails_the_shipment(self):
        self.assert_shipped_despite_cleanup_error(gh_module.GHError("github down"))

    def test_unexpected_error_closing_a_replaced_pr_never_fails_the_shipment(self):
        self.assert_shipped_despite_cleanup_error(RuntimeError("unexpected"))

    def test_failed_close_of_a_replaced_pr_is_retried_by_the_orphan_scan(self):
        close = self.rebuilt_through_a_new_pr()
        close.side_effect = gh_module.GHError("github down")
        self.ship()
        self.assertEqual(self.item()["state"], "shipped")
        close.reset_mock(side_effect=True)
        self.ship()                           # the 15-minute scan is not due
        close.assert_not_called()
        self.led.clock = lambda: NOW + timedelta(minutes=16)
        self.ship()
        close.assert_called_once_with(88, "Superseded by #90, which shipped x#5.")
        self.assertFalse(self.led.get_kv("replaced-prs:x#5"))
        self.led.clock = lambda: NOW + timedelta(minutes=32)
        self.ship()
        close.assert_called_once()

    def test_legacy_replaced_close_record_is_retried_for_shipped_item(self):
        close = self.rebuilt_through_a_new_pr()
        close.side_effect = gh_module.GHError("github down")
        self.ship()
        self.led.set_kv("replaced-prs:x#5", json.dumps({"prs": [88]}))
        close.reset_mock(side_effect=True)
        self.led.clock = lambda: NOW + timedelta(minutes=16)
        self.ship()
        close.assert_called_once_with(88, "Superseded by #90, which shipped x#5.")
        self.assertFalse(self.led.get_kv("replaced-prs:x#5"))

    def assert_replaced_close_retried_after_state_change(self, state):
        close = self.rebuilt_through_a_new_pr()
        close.side_effect = gh_module.GHError("github down")
        self.ship()
        self.led.upsert_item("x", 5, state=state)
        close.reset_mock(side_effect=True)
        self.led.clock = lambda: NOW + timedelta(minutes=16)
        self.ship()
        close.assert_called_once_with(88, "Superseded by #90, which shipped x#5.")
        self.assertFalse(self.led.get_kv("replaced-prs:x#5"))

    def test_failed_replaced_close_retried_after_done(self):
        self.assert_replaced_close_retried_after_state_change("done")

    def test_failed_replaced_close_retried_after_parent(self):
        self.assert_replaced_close_retried_after_state_change("parent")

    def test_replaced_pr_readopted_by_same_item_is_not_closed(self):
        close = self.rebuilt_through_a_new_pr()
        close.side_effect = gh_module.GHError("github down")
        self.ship()
        self.led.set_state("x", 5, "verifying", "reopened")
        self.led.upsert_item("x", 5, pr=88)
        close.reset_mock(side_effect=True)
        self.gh.rollup = [{"state": "PENDING"}]
        self.led.clock = lambda: NOW + timedelta(minutes=16)
        self.ship()
        close.assert_not_called()
        self.assertFalse(self.led.get_kv("replaced-prs:x#5"))

    def test_orphan_scan_leaves_a_replaced_pr_open_while_its_item_is_unshipped(self):
        close = self.rebuilt_through_a_new_pr()
        self.gh.rollup = [{"state": "PENDING"}]
        self.led.clock = lambda: NOW + timedelta(minutes=16)
        self.ship()
        close.assert_not_called()
        self.assertEqual(json.loads(self.led.get_kv("replaced-prs:x#5")), {"prs": [88]})

    def test_rebuild_that_ships_the_same_pr_closes_nothing(self):
        self.led.upsert_item("x", 5, pr=88)
        self.led.set_kv("replaced-prs:x#5", json.dumps({"prs": [88]}))
        with mock.patch.object(self.gh, "pr_close") as close:
            self.ship()
        self.assertEqual(self.item()["state"], "shipped")
        close.assert_not_called()

    def test_changed_pr_observation_never_merges(self):
        self.led.upsert_item("x", 5, pr=88)
        view = self.gh.pr_view(88)
        for change in ({"headRefOid": "replacement"}, {"baseRefName": "release"},
                       {"headRefOid": None}, {"baseRefName": None},
                       {"statusCheckRollup": [{"state": "PENDING"}]},
                       {"statusCheckRollup": [{"state": "FAILURE"}]},
                       {"statusCheckRollup": [{"status": "COMPLETED", "conclusion": "FAILURE"}]},
                       {"mergeable": "UNKNOWN"}):
            with self.subTest(change=change), mock.patch.object(
                    self.gh, "pr_view", side_effect=[view, dict(view, **change)]), \
                    mock.patch.object(self.gh, "base_in_head") as guard:
                self.ship()
                guard.assert_not_called()
                self.assertEqual(self.gh.merged, [])
        self.gh.head_sha = "replacement"
        self.gh.rollup = [{"state": "PENDING"}]
        self.ship()
        self.assertEqual(self.gh.merged, [])
        self.gh.rollup = [{"state": "SUCCESS"}]
        self.ship()
        self.assertEqual(self.item()["state"], "shipped")

    def test_non_main_target_is_used(self):
        self.led.upsert_item("x", 5, pr=88)
        view = dict(self.gh.pr_view(88), baseRefName="release/v2")
        self.gh.queue = True
        with mock.patch.object(self.gh, "pr_view", return_value=view), \
                mock.patch.object(self.gh, "base_in_head", return_value=True) as guard:
            self.ship()
        guard.assert_called_once_with(self.tmp, "release/v2", self.gh.head_sha)
        self.assertEqual(self.gh.merged, [88])

    def test_unknown_freshness_retries_then_times_out_without_attempts(self):
        self.led.upsert_item("x", 5, pr=88)
        with mock.patch.object(self.gh, "base_in_head", side_effect=gh_module.GHError("fetch failed")):
            self.ship()
            self.assertEqual(self.item()["state"], "verifying")
            self.led.now = lambda: NOW + timedelta(minutes=90)
            self.ship()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.item()["attempts"], 0)
        self.assertEqual(self.gh.merged, [])
        self.assertIsNone(self.led.lease("x", 5))
        self.assertIn("fetch failed", self.last_event())

    def test_lookup_failure_has_separate_verification_deadline(self):
        self.led.upsert_item("x", 5, pr=88)
        with mock.patch.object(self.gh, "base_in_head", return_value=None):
            self.ship()
        self.led.now = lambda: NOW + timedelta(minutes=90)
        self.gh.fail_view = {88}
        self.ship()
        self.assertEqual(self.item()["state"], "verifying")
        self.led.now = lambda: NOW + timedelta(minutes=180)
        self.ship()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.gh.merged, [])

    def test_ci_pending_timeout_reports_launch_failure_not_transient_error(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{"state": "PENDING"}]
        self.ship()
        for minute in (10, 40):
            self.led.now = lambda m=minute: NOW + timedelta(minutes=m)
            self.led.create_run(project="x", number=5, role="fix", platform="claude",
                                epoch=1, status="ended", ended_at=iso(self.led.now()),
                                outcome="launch failed: branch held at /interactive/worktree")
        self.led.now = lambda: NOW + timedelta(minutes=90)
        with mock.patch.object(self.gh, "pr_view", side_effect=gh_module.GHError("TLS timeout")):
            self.ship()
            self.assertEqual(self.item()["state"], "verifying")
            self.led.now = lambda: NOW + timedelta(minutes=180)
            self.ship()
        self.assertEqual(self.item()["state"], "waiting")
        self.assertIn("branch held at /interactive/worktree", self.wait_record()["reason"])
        self.assertNotIn("TLS", self.wait_record()["reason"])

    def test_successful_lookup_clears_lookup_failure_timer(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{"state": "PENDING"}]
        self.gh.fail_view = {88}
        self.ship()
        self.assertIsNotNone(self.led.get_kv("pr-lookup:x#5:88"))
        self.gh.fail_view = set()
        self.ship()
        self.assertIsNone(self.led.get_kv("pr-lookup:x#5:88"))

    def test_missing_metadata_on_first_observation_waits(self):
        self.led.upsert_item("x", 5, pr=88)
        for key in ("headRefOid", "baseRefName"):
            view = self.gh.pr_view(88)
            view.pop(key)
            with self.subTest(key=key), mock.patch.object(self.gh, "pr_view", return_value=view), \
                    mock.patch.object(self.gh, "base_in_head") as guard:
                self.ship()
                guard.assert_not_called()
                self.assertEqual(self.item()["state"], "verifying")
                self.assertEqual(self.gh.merged, [])

    def test_unknown_ancestry_and_api_failure_wait(self):
        self.led.upsert_item("x", 5, pr=88)
        with mock.patch.object(self.gh, "base_in_head", return_value=None):
            self.ship()
        view = self.gh.pr_view(88)
        with mock.patch.object(self.gh, "pr_view", side_effect=[view, gh_module.GHError("API down")]):
            self.ship()
        self.assertEqual(self.gh.merged, [])
        self.assertEqual(self.item()["state"], "verifying")
        self.assertEqual(self.item()["attempts"], 0)

    def test_preemption_during_fetch_blocks_merge_and_rebuild(self):
        self.led.upsert_item("x", 5, pr=88)
        def preempt(*args):
            self.led.claim("x", 5, "interactive:mike", "interactive", 30)
            return False
        with mock.patch.object(self.gh, "base_in_head", side_effect=preempt):
            self.ship()
        self.assertEqual(self.gh.merged, [])
        self.assertEqual((self.item()["state"], self.item()["pr"]), ("working", 88))

    def test_preemption_during_failed_fetch_keeps_human_ownership(self):
        self.led.upsert_item("x", 5, pr=88)
        # Start the verification deadline, then fail after it expires.
        with mock.patch.object(self.gh, "base_in_head", return_value=None):
            self.ship()
        self.led.now = lambda: NOW + timedelta(minutes=90)

        def preempt(*args):
            self.led.claim("x", 5, "interactive:mike", "interactive", 30)
            raise gh_module.GHError("fetch failed")

        with mock.patch.object(self.gh, "base_in_head", side_effect=preempt):
            self.ship()
        self.assertEqual(self.gh.merged, [])
        self.assertEqual((self.item()["state"], self.item()["pr"]), ("working", 88))
        self.assertEqual(self.led.lease("x", 5)["holder"], "interactive:mike")

    def test_incomplete_check_does_not_authorize_merge(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{"status": "COMPLETED", "conclusion": None}]
        with mock.patch.object(self.gh, "base_in_head") as guard:
            self.ship()
        guard.assert_not_called()
        self.assertEqual(self.gh.merged, [])
        self.assertEqual(self.item()["state"], "verifying")

    def test_queued_request_does_not_recheck_freshness(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.queue = True
        self.ship()
        with mock.patch.object(self.gh, "base_in_head", return_value=False) as guard:
            self.ship()
        guard.assert_not_called()
        self.assertEqual(self.item()["state"], "verifying")
        self.assertEqual(self.gh.merged, [88])

    # ---------- a merge queue (mahler#211) ----------

    def test_merge_queue_waits_then_ships_once_it_lands(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.queue = True
        ping = self.ship()
        self.assertEqual(self.gh.merged, [88])            # merge requested once
        self.assertEqual(self.item()["state"], "verifying")
        self.assertEqual(self.led.lease("x", 5)["holder"], "conductor")
        ping.assert_not_called()
        self.gh.view_state = "MERGED"                      # the queue landed it
        ping = self.ship()
        self.assertEqual(self.gh.merged, [88])              # not requested again
        self.assertEqual(self.item()["state"], "shipped")
        self.assertIsNone(self.led.lease("x", 5))
        ping.assert_called_once()
        self.assertEqual(ping.call_args[0][0], "Shipped — x #5")

    def test_merge_queue_does_not_re_request_every_tick(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.queue = True
        self.ship()
        self.ship()
        self.ship()
        self.assertEqual(self.gh.merged, [88])

    def test_merge_queue_new_head_gets_a_fresh_request_and_timeout(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.queue = True
        self.ship()
        self.led.now = lambda: NOW + timedelta(minutes=90)
        self.gh.head_sha = "new-head"
        ping = self.ship()
        self.assertEqual(self.gh.merged, [88, 88])
        self.assertEqual(self.item()["state"], "verifying")
        ping.assert_not_called()
        self.ship()
        self.assertEqual(self.gh.merged, [88, 88])

    def test_merge_queue_confirmation_failure_does_not_repeat_request(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.queue = True
        view = self.gh.pr_view(88)
        with mock.patch.object(self.gh, "pr_view", side_effect=[
                view, view, gh_module.GHError("github down")]):
            ping = self.ship()
        self.assertEqual(self.item()["state"], "verifying")
        self.assertEqual(self.gh.comments, [])
        ping.assert_not_called()
        self.ship()
        self.assertEqual(self.gh.merged, [88])
        self.gh.view_state = "MERGED"
        self.ship()
        self.assertEqual(self.item()["state"], "shipped")

    def test_merge_queue_stuck_times_out_to_waiting(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.queue = True
        self.ship()                              # requests the merge, stamps "since"
        later = lambda: NOW + timedelta(minutes=90)
        self.led.now = later
        try:
            ping = self.ship()
        finally:
            self.led.now = lambda: NOW
        ping.assert_not_called()
        self.assertEqual(self.gh.comments, [])
        self.assertEqual(self.item()["state"], "waiting")
        self.assertEqual(self.wait_record()["cause"], "merge_queue")
        self.assertIsNone(self.led.lease("x", 5))
        self.assertIn("90 min", self.last_event())
        self.assertIn("90 min", self.wait_record()["reason"])
        self.assertIsNone(self.item()["question"])

    def test_pr_merged_outside_mahler_is_shipped(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.view_state = "MERGED"
        ping = self.ship()
        self.assertEqual(self.gh.merged, [])
        self.assertEqual(self.item()["state"], "shipped")
        self.assertIn("**Shipped**", self.gh.comments[-1])
        self.assertIsNotNone(self.led.uat("x", 5))
        self.assertEqual(self.led.unreleased_items("x")[0]["pr"], 88)
        self.assertEqual(ping.call_args.args[0], "Shipped — x #5")

    # ---------- the lease fence (D6) ----------

    def test_lease_lost_never_merges(self):
        """A session took the item: Mahler steps aside, PR stays open."""
        self.led.upsert_item("x", 5, pr=88)
        self.led.claim("x", 5, "interactive:mike", "interactive", 30)
        ping = self.ship()
        self.assertEqual(self.gh.merged, [])
        item = self.item()
        self.assertEqual((item["state"], item["pr"]), ("working", 88))
        ping.assert_called_once()

    def test_lease_lost_before_the_pr_is_also_a_handoff(self):
        self.led.claim("x", 5, "interactive:mike", "interactive", 30)
        ping = self.ship()
        self.assertEqual((self.gh.pushed, self.gh.created), ([], []))
        self.assertEqual(self.item()["state"], "working")
        ping.assert_called_once()

    # ---------- exception safety ----------

    def test_one_failing_item_does_not_break_the_pass(self):
        self.led.upsert_item("x", 5, pr=88)
        self.led.upsert_item("x", 6, state="verifying", title="Other thing",
                             branch="mahler/6-other-thing", summary="other",
                             pr=89, sorted_at=iso(NOW))
        self.gh.fail_view = {88}
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"):
            ship.ship(self.ctx, [{"name": "x"}])
        self.assertEqual(self.item()["state"], "verifying")     # 5: retried next tick
        self.assertEqual(self.item(6)["state"], "shipped")         # 6: still shipped
        self.assertIn("PR lookup failed", " ".join(self.ctx.lines))

    # ---------- open PRs no item tracks (mahler#407) ----------

    def _open(self, n, hours_old, branch="review-gate", draft=False):
        return {"number": n, "title": f"PR {n}", "headRefName": branch,
                "createdAt": iso(NOW - timedelta(hours=hours_old)), "isDraft": draft}

    def unowned_pings(self, ping):
        return [c for c in ping.call_args_list if c[0][0].startswith("PR nobody is shipping")]

    def test_labelled_pr_adopts_existing_issue_and_retries_label_removal(self):
        self.led.upsert_item("x", 5, state="failed", attempts=4, setup_fails=2,
                             esc_tier=2, esc_fails=1)
        self.led.claim("x", 5, "interactive:chat", "interactive", 30)
        self.gh.prs = [dict(self._open(88, 0), labels=[{"name": "mahler:ship"}],
                            body="Fixes #5", url="https://github.com/x/y/pull/88")]
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "remove_label", create=True,
                                  side_effect=[gh_module.GHError("down"), None]) as remove:
            ship._unowned_prs(self.ctx, "x")
            item = self.item()
            self.assertEqual((item["state"], item["pr"], item["branch"], item["title"],
                              item["summary"]), ("verifying", 88, "review-gate",
                                                 "Wired the exporter", "wired the exporter"))
            self.assertEqual([item[k] for k in ("attempts", "setup_fails", "esc_tier", "esc_fails")],
                             [0, 0, 0, 0])
            self.assertIsNone(self.led.lease("x", 5))
            self.led.set_kv("unowned-scan:x", None)
            ship._unowned_prs(self.ctx, "x")
            self.assertEqual(remove.call_count, 2)
            self.assertEqual(len(self.led.q("SELECT * FROM events WHERE kind='attempt_cycle'")), 1)

    def test_labelled_pr_creates_one_scoped_tracking_issue_after_uncertain_create(self):
        self.cfg["projects"]["x"].update(scope="label", scope_label="scope:x")
        self.gh.prs = [dict(self._open(88, 0), labels=["mahler:ship"],
                            body="Related to #5", url="https://github.com/x/y/pull/88")]
        stored = {}
        def find(marker):
            return stored.get(marker)
        def create(title, body, labels):
            self.assertIn("https://github.com/x/y/pull/88", body)
            self.assertEqual(labels, ["type:chore", "size:m", "p2", "scope:x"])
            marker = next(line for line in body.splitlines() if line.startswith("<!-- mahler:"))
            stored[marker] = "https://github.com/x/y/issues/42"
            raise gh_module.GHError("response lost")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "issue_by_marker", create=True, side_effect=find), \
                mock.patch.object(self.gh, "create_issue", create=True, side_effect=create) as created, \
                mock.patch.object(self.gh, "pr_edit_body", create=True) as edit, \
                mock.patch.object(self.gh, "remove_label", create=True) as remove:
            ship._unowned_prs(self.ctx, "x")
            self.assertIsNone(self.item(42))
            remove.assert_not_called()
            self.led.set_kv("unowned-scan:x", None)
            ship._unowned_prs(self.ctx, "x")
            self.led.set_kv("unowned-scan:x", None)
            ship._unowned_prs(self.ctx, "x")
            self.assertEqual(created.call_count, 1)
            self.assertEqual((self.item(42)["state"], self.item(42)["pr"]), ("verifying", 88))
            edit.assert_called_once_with(88, "Fixes #42\n\nRelated to #5")

    def test_labelled_pr_failures_are_isolated_and_ineligible_prs_ignored(self):
        self.gh.prs = [dict(self._open(88, 0), labels=["mahler:ship"], body="Fixes #5"),
                       dict(self._open(89, 0), labels=["mahler:ship"], body="Fixes #6"),
                       dict(self._open(90, 0, draft=True), labels=["mahler:ship"], body="Fixes #7"),
                       dict(self._open(91, 0, branch="renovate/a"), labels=["mahler:ship"],
                            body="Fixes #8")]
        self.led.claim("x", 5, "run:other", "run", 30)
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "remove_label", create=True) as remove:
            ship._unowned_prs(self.ctx, "x")
        self.assertIsNone(self.item()["pr"])
        self.assertEqual((self.item(6)["state"], self.item(6)["pr"]), ("verifying", 89))
        self.assertIsNone(self.item(7))
        self.assertIsNone(self.item(8))
        remove.assert_called_once_with(89, "mahler:ship")

    def test_ship_label_is_installed_but_not_a_state_label(self):
        self.assertIn("mahler:ship", gh_module.LABEL_COLORS)
        self.assertNotIn("mahler:ship", gh_module.LABEL_STATES)
        client = gh_module.GH("x/y")
        with mock.patch.object(client, "_gh") as call:
            client.ensure_labels()
            self.assertTrue(any("mahler:ship" in c.args for c in call.call_args_list))
            call.reset_mock()
            client.set_state_label(5, "verifying", ["mahler:ship", "mahler:working"])
            self.assertNotIn("mahler:ship", call.call_args.args)

    def test_only_actual_fixes_references_select_an_issue(self):
        body = ("Related to #1\n<!-- Fixes #2 -->\n> Fixes #3\n"
                "```\nFixes #4\n```\n`Fixes #5`\n    Fixes #6\n")
        self.assertIsNone(ship._fixes_issue(body))
        self.assertEqual(ship._fixes_issue(body + "fixes #7\n"), 7)

    def test_uncertain_issue_create_invalidates_github_marker_cache(self):
        client = gh_module.GH("x/y")
        marker = "<!-- mahler:ship-pr:88 -->"
        issue = {"body": marker, "html_url": "https://github.com/x/y/issues/42",
                 "author_association": "OWNER"}
        with mock.patch.object(client, "_gh", side_effect=[
                '{"items":[]}', '[]', gh_module.GHError("response lost"),
                '{"items":[]}', json.dumps([issue])]):
            self.assertIsNone(client.issue_by_marker(marker))
            with self.assertRaises(gh_module.GHError):
                client.create_issue("track", marker)
            self.assertEqual(client.issue_by_marker(marker), issue["html_url"])

    def test_labelled_pr_rolls_back_handoff_before_label_removal(self):
        self.gh.prs = [dict(self._open(88, 0), labels=["mahler:ship"], body="Fixes #5")]
        original_event = self.led.event
        adopted_events = []
        def event(kind, *args, **kwargs):
            if kind == "ship_label_adopted":
                adopted_events.append((args, kwargs))
                raise RuntimeError("ledger failure")
            return original_event(kind, *args, **kwargs)
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "remove_label", create=True) as remove, \
                mock.patch.object(self.led, "event", side_effect=event):
            ship._unowned_prs(self.ctx, "x")
        self.assertEqual(len(adopted_events), 1)
        self.assertEqual(adopted_events[0][0][:2], ("x", 5))
        remove.assert_not_called()
        self.assertIsNone(self.item()["pr"])
        self.assertEqual(self.item()["state"], "verifying")
        self.assertIsNone(self.led.get_kv("ship-label-adopted:x#88"))

    def test_labelled_pr_removes_label_after_adoption_event_and_key(self):
        self.gh.prs = [dict(self._open(88, 0), labels=["mahler:ship"], body="Fixes #5")]
        adopted_key = "ship-label-adopted:x#88"
        observations = []
        original_event = self.led.event

        def event(kind, *args, **kwargs):
            if kind == "ship_label_adopted":
                observations.append(("event", self.led.get_kv(adopted_key),
                                     self.item()["pr"]))
            return original_event(kind, *args, **kwargs)

        def remove_label(number, label):
            observations.append(("remove", self.led.get_kv(adopted_key),
                                 self.item()["pr"], number, label))

        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "remove_label", create=True,
                                  side_effect=remove_label) as remove, \
                mock.patch.object(self.led, "event", side_effect=event):
            ship._unowned_prs(self.ctx, "x")

        remove.assert_called_once_with(88, "mahler:ship")
        self.assertEqual(self.led.get_kv(adopted_key), "5")
        self.assertEqual([observation[0] for observation in observations],
                         ["event", "remove"])
        self.assertEqual(observations[0][1], "5")
        self.assertEqual(observations[1][1:], ("5", 88, 88, "mahler:ship"))

    def test_labelled_pr_body_edit_failure_retries_without_recreating_issue(self):
        self.gh.prs = [dict(self._open(88, 0), labels=["mahler:ship"], body="",
                            url="https://github.com/x/y/pull/88")]
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.gh, "issue_by_marker", create=True, return_value=None), \
                mock.patch.object(self.gh, "create_issue", create=True,
                                  return_value="https://github.com/x/y/issues/42") as create, \
                mock.patch.object(self.gh, "pr_edit_body", create=True,
                                  side_effect=[gh_module.GHError("down"), None]), \
                mock.patch.object(self.gh, "remove_label", create=True) as remove:
            ship._unowned_prs(self.ctx, "x")
            self.assertIsNone(self.item(42))
            remove.assert_not_called()
            self.led.set_kv("unowned-scan:x", None)
            ship._unowned_prs(self.ctx, "x")
            self.assertEqual(create.call_count, 1)
            self.assertEqual(self.item(42)["pr"], 88)
            remove.assert_called_once_with(88, "mahler:ship")

    def test_labelled_adoption_failure_does_not_stop_another_project(self):
        self.cfg["projects"]["y"] = {"path": self.tmp, "repo": "y/z"}
        other = FakeGH()
        self.gh.prs = [dict(self._open(88, 0), labels=["mahler:ship"], body="")]
        other.prs = [dict(self._open(89, 0), labels=["mahler:ship"], body="Fixes #6")]
        with mock.patch.object(self.ctx, "gh", side_effect=lambda p: self.gh if p == "x" else other), \
                mock.patch.object(self.gh, "issue_by_marker", create=True,
                                  side_effect=gh_module.GHError("down")), \
                mock.patch.object(other, "remove_label", create=True), \
                mock.patch.object(ship, "_prepare_ship_project"), \
                mock.patch.object(ship, "_ship_item"), \
                mock.patch.object(ship, "_dependency_prs"), \
                mock.patch.object(ship, "_close_superseded_bot_prs"):
            ship.ship(self.ctx, [{"name": "x"}, {"name": "y"}])
        self.assertEqual(self.led.item("y", 6)["pr"], 89)
        self.assertIn("adopting labelled PR #88 failed", " ".join(self.ctx.lines))

    def test_old_untracked_pr_pings_once(self):
        self.led.upsert_item("x", 5, state="done", pr=88)
        self.gh.prs = [self._open(88, 5), self._open(395, 3)]
        ping = self.ship()
        pings = self.unowned_pings(ping)
        self.assertEqual(len(pings), 2)
        self.assertIn("PR #88", pings[0][0][0])
        self.assertIn("PR #395", pings[1][0][0])
        self.assertIn("mahler ship x#<issue> --pr 395", pings[1][0][1])
        self.led.set_kv("unowned-scan:x", iso(NOW - timedelta(hours=1)))  # scan again
        self.assertEqual(self.unowned_pings(self.ship()), [])            # ...no repeat

    def test_done_orphan_pings_then_closes_once(self):
        for state in ("done", "shipped"):
            with self.subTest(state=state):
                self.led.upsert_item("x", 5, state=state, pr=88)
                self.gh.prs = [dict(self._open(88, 5), mergeable="CONFLICTING")]
                for key in ("unowned:x#88", "unowned-closed:x#88"):
                    self.led.set_kv(key, None)
                before = len(self.led.q("SELECT * FROM events WHERE kind='unowned_pr_closed'"))
                with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                        mock.patch.object(self.ctx, "ping") as ping, \
                        mock.patch.object(self.gh, "pr_close") as close:
                    for scan in range(4):
                        self.led.set_kv("unowned-scan:x", None)
                        ship._unowned_prs(self.ctx, "x")
                        self.assertEqual(ping.call_count, 1)
                        self.assertEqual(close.call_count, int(scan > 0))
                    self.assertEqual(close.call_args.args[0], 88)
                    self.assertIn("x#5", close.call_args.args[1])
                    self.assertIn(state, close.call_args.args[1])
                self.assertTrue(self.led.get_kv("unowned-closed:x#88"))
                events = self.led.q("SELECT * FROM events WHERE kind='unowned_pr_closed'")
                self.assertEqual(len(events), before + 1)

    def test_readopted_rebuild_pr_of_done_item_is_pinged_then_closed(self):
        self.led.upsert_item("x", 5, state="done", pr=88)
        self.led.set_kv("unowned-rebuild:x#88", iso(NOW))
        self.gh.prs = [dict(self._open(88, 5), mergeable="CONFLICTING")]
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping") as ping, \
                mock.patch.object(self.gh, "pr_close") as close:
            for _ in range(3):
                self.led.set_kv("unowned-scan:x", None)
                ship._unowned_prs(self.ctx, "x")
        self.assertEqual(ping.call_count, 1)
        self.assertEqual(close.call_count, 1)

    def test_pinged_orphans_excluded_from_closing(self):
        cases = ("young", "draft", "bot", "rebuild", "untracked", "live", "dry_run")
        for case in cases:
            with self.subTest(case=case):
                self.ctx.dry_run = case == "dry_run"
                self.led.upsert_item("x", 5, state="done", pr=None if case in ("untracked", "rebuild") else 88)
                self.led.upsert_item("x", 6, state="ready", pr=88 if case == "live" else None)
                self.led.set_kv("unowned-scan:x", None)
                self.led.set_kv("unowned:x#88", iso(NOW))
                self.led.set_kv("unowned-rebuild:x#88", iso(NOW) if case == "rebuild" else None)
                self.gh.prs = [self._open(88, 1 if case == "young" else 5,
                                        draft=case == "draft",
                                        branch="dependabot/pip/x" if case == "bot" else "feature")]
                with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                        mock.patch.object(self.ctx, "ping") as ping, \
                        mock.patch.object(self.gh, "pr_close") as close:
                    ship._unowned_prs(self.ctx, "x")
                close.assert_not_called()
                ping.assert_not_called()
                self.assertIsNone(self.led.get_kv("unowned-closed:x#88"))

    def test_only_live_items_own_prs_including_shared_references(self):
        states = ("done", "shipped", "inbox", "ready", "working", "verifying",
                  "needs_you", "waiting", "parked", "failed", "parent")
        for state in states:
            with self.subTest(state=state):
                self.led.upsert_item("x", 5, state=state, pr=88)
                self.led.upsert_item("x", 6, state="done", pr=88)
                self.led.set_kv("unowned-scan:x", "")
                self.led.set_kv("unowned:x#88", "")
                self.gh.prs = [self._open(88, 5)]
                with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                        mock.patch.object(self.ctx, "ping") as ping:
                    ship._unowned_prs(self.ctx, "x")
                self.assertEqual(len(self.unowned_pings(ping)), int(state in ("done", "shipped")))
                self.assertEqual(bool(self.led.get_kv("unowned:x#88")), state in ("done", "shipped"))

    def test_young_draft_and_bot_prs_are_left_alone(self):
        self.gh.prs = [self._open(1, 1), self._open(2, 5, draft=True),
                       self._open(3, 5, branch="dependabot/pip/x")]
        self.assertEqual(self.unowned_pings(self.ship()), [])

    def test_unowned_dry_run_does_not_scan_or_record(self):
        self.ctx.dry_run = True
        self.led.upsert_item("x", 5, state="done", pr=88)
        with mock.patch.object(self.ctx, "gh") as gh, mock.patch.object(self.ctx, "ping") as ping:
            ship._unowned_prs(self.ctx, "x")
        gh.assert_not_called()
        ping.assert_not_called()
        self.assertIsNone(self.led.get_kv("unowned-scan:x"))
        self.assertIsNone(self.led.get_kv("unowned:x#88"))
        self.assertEqual(self.led.q("SELECT * FROM events WHERE kind='unowned_pr'"), [])

    def test_scan_is_throttled(self):
        self.gh.prs = [self._open(395, 3)]
        self.led.set_kv("unowned-scan:x", iso(NOW - timedelta(minutes=5)))
        self.assertEqual(self.unowned_pings(self.ship()), [])

    def test_unowned_check_failure_does_not_break_the_ship_pass(self):
        self.led.upsert_item("x", 5, pr=88)
        with mock.patch.object(self.gh, "open_prs", side_effect=gh_module.GHError("down")):
            self.ship()
        self.assertEqual(self.item()["state"], "shipped")
        self.assertIn("unowned-PR check failed", " ".join(self.ctx.lines))


class TestReviewConvergence(unittest.TestCase):
    setUp = ShipTests.setUp
    item = ShipTests.item
    ship = ShipTests.ship

    def rounds(self, findings):
        self.led.upsert_item("x", 5, state="verifying", pr=88, attempts=0,
                             labels='["size:m"]')
        history = [{"sha": f"head-{i}", "findings": finding,
                    "at": iso(NOW), "run_id": i}
                   for i, finding in enumerate(findings, 1)]
        self.gh.head_sha = history[-1]["sha"]
        self.led.set_kv("reviewfindings:x#5", json.dumps(history))
        self.led.set_kv("review:x#5", json.dumps({
            "sha": self.gh.head_sha, "verdict": "fail", "findings": findings[-1], "pr": 88}))
        return history

    def test_two_divergent_transitions_keep_blockers_in_bounded_fix_flow(self):
        findings = ["auth.py: null check", "db.py: query", "api.py: unsafe input"]
        self.rounds(findings)
        with mock.patch.object(ship, "start", return_value=True) as start:
            self.ship()
        self.assertEqual(start.call_args.args[3], "fix")
        self.assertEqual(self.item()["state"], "verifying")
        self.assertIsNotNone(self.led.get_kv("reviewdrift:x#5:88"))
        self.assertFalse(self.gh.merged)

    def test_one_divergence_then_overlap_or_repeat_starts_a_fix(self):
        sequences = [
            ["a.py: bug", "b.py: bug"],
            ["a.py: bug", "b.py: bug", "b.py: remaining bug"],
            ["a.py: bug"] * 5,
            ["a.py: bug | b.py: bug", "c.py: bug", "b.py: recurring bug"],
            ["a.py: bug", "unknown location", "c.py: bug"],
            ["a.py: bug", "b.py: bug", "b.py: bug", "c.py: bug"],
        ]
        for findings in sequences:
            with self.subTest(findings=findings):
                self.rounds(findings)
                with mock.patch.object(ship, "start", return_value=True) as start:
                    self.ship()
                self.assertEqual(self.item()["state"], "verifying")
                self.assertEqual(start.call_args.args[3], "fix")

    def test_repeated_extensionless_location_starts_a_fix(self):
        self.rounds([
            f"Dockerfile: missing runtime dependency | {name}.py: bug"
            for name in ("a", "b", "c")
        ])
        with mock.patch.object(ship, "start", return_value=True) as start:
            self.ship()
        self.assertEqual(self.item()["state"], "verifying")
        start.assert_called_once()
        self.assertEqual(start.call_args.args[3], "fix")

    def test_repeated_dotfile_location_starts_a_fix(self):
        self.assertEqual(
            ship._finding_files(".gitignore: blocker | config/.env.local: leak"),
            {".gitignore", "config/.env.local"})
        self.rounds([
            f".gitignore: same blocker | {name}.py: bug"
            for name in ("a", "b", "c")
        ])
        with mock.patch.object(ship, "start", return_value=True) as start:
            self.ship()
        self.assertEqual(self.item()["state"], "verifying")
        start.assert_called_once()
        self.assertEqual(start.call_args.args[3], "fix")

    def test_extensionless_locations_preserve_paths_and_ignore_prose(self):
        self.assertEqual(ship._finding_files(
            "Dockerfile: missing dependency | - `build/Makefile`:10 broken target"
            " | * deploy/Makefile:20 missing target using os.path"
            " | explanation mentions another/Dockerfile"),
            {"Dockerfile", "build/Makefile", "deploy/Makefile"})

    def test_full_paths_and_compound_filenames_remain_distinct(self):
        findings = ["src/auth/index.test.js:10 null check",
                    "src/db/index.test.ts:20 query",
                    "src/api/index.test.tsx:30 unsafe input"]
        self.assertEqual(ship._finding_files(" | ".join(findings)), {
            "src/auth/index.test.js", "src/db/index.test.ts", "src/api/index.test.tsx"})
        self.rounds(findings)
        with mock.patch.object(ship, "start") as start:
            self.ship()
        self.assertEqual(start.call_args.args[3], "fix")
        self.assertIsNotNone(self.led.get_kv("reviewdrift:x#5:88"))

    def test_shared_dotted_expression_does_not_mask_divergent_locations(self):
        findings = ["auth.py:10 missing validation before json.loads",
                    "db.py:20 transaction leaks when json.loads raises",
                    "api.py:30 unbounded input passed to json.loads"]
        self.assertEqual(ship._finding_files(" | ".join(findings)),
                         {"auth.py", "db.py", "api.py"})
        self.rounds(findings)
        with mock.patch.object(ship, "start") as start:
            self.ship()
        self.assertEqual(start.call_args.args[3], "fix")
        self.assertIsNotNone(self.led.get_kv("reviewdrift:x#5:88"))

    def test_retry_does_not_reescalate_the_same_history(self):
        history = self.rounds(["a.py: bug", "b.py: bug", "c.py: bug"])
        with mock.patch.object(ship, "start", return_value=False):
            self.ship()
        self.led.upsert_item("x", 5, state="verifying")
        with mock.patch.object(ship, "start", return_value=True) as start:
            self.ship()
        start.assert_called_once()
        self.assertEqual(json.loads(self.led.get_kv("reviewfindings:x#5")), history)

    def test_pass_breaks_streak_and_failed_finalization_is_idempotent(self):
        from types import SimpleNamespace

        history = self.rounds(["a.py: bug", "b.py: bug"])
        self.led.set_kv("review:x#5", json.dumps({"sha": "head-3", "verdict": "pending"}))
        ending = SimpleNamespace(
            led=self.led, project="x", number=5, item=self.item(),
            run={"id": 20, "platform": "agy-gemini"}, rest="c.py: bug",
            ctx=self.ctx, set_state=mock.Mock())
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            finalize._review_failed(ending)
            finalize._review_failed(ending)
            recorded = json.loads(self.led.get_kv("reviewfindings:x#5"))
            self.assertEqual(recorded, history + [{
                "sha": "head-3", "findings": ending.rest,
                "at": iso(NOW), "run_id": 20, "platform": "agy-gemini", "pr": 88}])
            finalize._review_passed(ending)
        self.assertEqual(self.led.get_kv("reviewconvergence:x#5"), "3")


class TestRepeatReviewFinding(unittest.TestCase):
    setUp = ShipTests.setUp
    item = ShipTests.item
    ship = ShipTests.ship
    patch_review_start = ShipTests.patch_review_start

    FINDING = "mahler/ghapp.py:52 sends the literal ****** instead of the JWT"

    def failed_rounds(self, findings, reviewers=("copilot", "copilot")):
        self.led.upsert_item("x", 5, state="verifying", pr=88, attempts=0,
                             labels='["size:m"]')
        build = self.led.create_run(project="x", number=5, role="build",
                                    platform="agy-claude", epoch=1, status="running")
        self.led.update_run(build, status="ended")
        history = [{"sha": f"head-{i}", "findings": f, "at": iso(NOW), "run_id": i,
                    "platform": r}
                   for i, (f, r) in enumerate(zip(findings, reviewers), 1)]
        self.gh.head_sha = history[-1]["sha"]
        self.led.set_kv("reviewfindings:x#5", json.dumps(history))
        self.led.set_kv("review:x#5", json.dumps({
            "sha": self.gh.head_sha, "verdict": "fail", "findings": findings[-1], "pr": 88}))

    def test_repeat_on_unchanged_line_asks_another_platform_without_a_fix(self):
        self.failed_rounds([self.FINDING, self.FINDING],
                           reviewers=("copilot", "agy-gemini"))
        calls = []
        self.patch_review_start(calls)
        ping = self.ship()
        self.assertEqual(calls, [])
        ping.assert_not_called()
        self.assertEqual(self.item()["attempts"], 0)
        self.assertEqual(self.item()["esc_fails"], 0)
        self.assertIsNone(self.led.get_kv("review:x#5"))
        self.ship()
        self.assertEqual([c[0] for c in calls], ["review"])
        self.assertNotIn(calls[0][1], ("agy-gemini", "agy-claude"))

    def test_alternate_reviewer_confirming_the_finding_starts_the_fix(self):
        self.failed_rounds([self.FINDING, self.FINDING])
        self.patch_review_start([])
        self.ship()
        history = json.loads(self.led.get_kv("reviewfindings:x#5"))
        history.append({"sha": self.gh.head_sha, "findings": self.FINDING, "at": iso(NOW),
                        "run_id": 3, "platform": "agy-gemini"})
        self.led.set_kv("reviewfindings:x#5", json.dumps(history))
        self.led.set_kv("review:x#5", json.dumps({
            "sha": self.gh.head_sha, "verdict": "fail", "findings": self.FINDING, "pr": 88}))
        for run in self.led.active_runs():
            self.led.update_run(run["id"], status="ended")
        self.led.release("x", 5)
        calls = []
        self.patch_review_start(calls)
        ping = self.ship()
        self.assertEqual([c[0] for c in calls], ["fix"])
        ping.assert_called_once()

    def test_changed_source_line_or_new_finding_follows_the_fix_flow(self):
        cases = {
            "changed line": ([self.FINDING, self.FINDING],
                             {("head-1", "mahler/ghapp.py", 52): "a", ("head-2", "mahler/ghapp.py", 52): "b"}),
            "unreadable line": ([self.FINDING, self.FINDING], {}),
            "new file:line": ([self.FINDING, "mahler/ghapp.py:90 other bug"], None),
            "no location": ([self.FINDING, "something is wrong"], None),
            "extra finding": ([self.FINDING, f"{self.FINDING} | mahler/x.py:3 more"], None),
        }
        for name, (findings, sources) in cases.items():
            with self.subTest(name):
                self.gh.sources = sources
                self.failed_rounds(findings)
                calls = []
                self.patch_review_start(calls)
                self.ship()
                self.assertEqual([c[0] for c in calls], ["fix"])
                for run in self.led.active_runs():
                    self.led.update_run(run["id"], status="ended")
                self.led.release("x", 5)
                self.led.set_kv("reviewfix:x#5:88:" + self.gh.head_sha, None)
                self.led.set_kv("reviewdup:x#5", None)
                mock.patch.stopall()
                self.setUp()


def _completion_gate_test(ecosystem, scenario):
    """Generate isolated unittest cases: each gets ShipTests.setUp/cleanup."""
    def test(self):
        from tests.test_dependency_vetting import completion_fixture, NOW as CHECK_TIME
        files, opener = completion_fixture(ecosystem, scenario)
        before = {}
        if scenario == "unchanged":
            before = dict(files)
            files = {path: content + "\n" for path, content in files.items()}
        if scenario in ("boundary", "inside_boundary"):
            date = ("2026-10-06T12:00:00Z" if scenario == "boundary"
                    else "2026-10-06T12:00:01Z")
            files, opener = completion_fixture(ecosystem, date=date)
        self.led.upsert_item("x", 5, pr=88)
        real_vet = ship.dependency_vetting.vet
        with mock.patch.object(self.gh, "dependency_files", return_value=(before, files)), \
                mock.patch.object(ship.dependency_vetting, "urlopen", side_effect=opener) as http, \
                mock.patch.object(ship.dependency_vetting, "datetime", wraps=datetime) as clock, \
                mock.patch.object(ship.dependency_vetting, "vet", wraps=real_vet) as vet, \
                mock.patch.object(ship, "_vet_pr_dependencies", wraps=ship._vet_pr_dependencies) as gate, \
                mock.patch.object(self.ctx, "say") as say:
            clock.now.return_value = CHECK_TIME
            self.ship()
        gate.assert_called_once()
        allowed = scenario in ("clean", "unchanged", "boundary")
        self.assertEqual(self.gh.merged, [88] if allowed else [])
        messages = "\n".join(str(call.args[0]) for call in say.call_args_list)
        if scenario in ("identity", "version", "unchanged"):
            http.assert_not_called()
        else:
            vet.assert_called_once_with(before, files)
            self.assertTrue(http.called)
        if scenario == "unchanged":
            vet.assert_not_called()
        elif scenario in ("recent", "inside_boundary"):
            self.assertIn("less than 14 days", messages)
        elif scenario in ("high", "critical"):
            self.assertIn(f"OSV-completion ({scenario})", messages)
        elif scenario in ("registry", "osv"):
            self.assertIn("fixture lookup unavailable", messages)
        elif scenario in ("identity", "version", "nonexistent"):
            self.assertIn("dependency vetting failed; merge held", messages)
        if scenario == "osv" or allowed and scenario != "unchanged":
            self.assertIn("https://api.osv.dev/v1/query",
                          [call.args[0].full_url for call in http.call_args_list])
    return test


# Named methods make each ecosystem/scenario independently reproducible and ensure
# no ledger, merge list, gate cache, or mock state carries over between scenarios.
for _ecosystem in ("npm", "pypi", "swift", "gradle"):
    for _scenario in ("nonexistent", "recent", "high", "critical", "identity", "version",
                      "registry", "osv", "clean", "unchanged", "boundary", "inside_boundary"):
        setattr(ShipTests, f"test_completion_gate_{_ecosystem}_{_scenario}",
                _completion_gate_test(_ecosystem, _scenario))


class HelpersTests(unittest.TestCase):
    def test_pr_body_round_trip(self):
        body = gh_module.pr_body(5, "wired the exporter", "- the new ping arrives")
        self.assertTrue(body.startswith("<!-- mahler:agent -->"))
        self.assertIn("Fixes #5", body)
        self.assertEqual(gh_module.pr_summary_of(body), "wired the exporter")
        self.assertEqual(gh_module.needs_human_of(body), "- the new ping arrives")

    def test_needs_human_of_issue_body(self):
        self.assertEqual(gh_module.needs_human_of(ISSUE_BODY),
                         "- the new ping arrives\n- nothing else")
        self.assertEqual(gh_module.needs_human_of("no section here"), "")
        self.assertEqual(gh_module.needs_human_of(""), "")
        
        # Placeholders should be stripped
        for p in ("Nothing", "Nothing.", "- Nothing", "* Nothing.", "Nothing to check",
                  "- none", "N/a", "Nothing known yet — if X, list it here"):
            self.assertEqual(gh_module.needs_human_of(f"## Needs a human to check\n{p}"), "")
            
        # Real checklist items are preserved
        self.assertEqual(gh_module.needs_human_of("## Needs a human to check\n- Confirm login"),
                         "- Confirm login")
        self.assertEqual(gh_module.needs_human_of("## Needs a human to check\n- Nothing\n- Also check login"),
                         "- Nothing\n- Also check login")

    def test_completed_check_uses_its_conclusion(self):
        self.assertEqual(gh_module.checks_state(
            [{"status": "COMPLETED", "conclusion": "FAILURE"}]), "red")
        self.assertEqual(gh_module.checks_state(
            [{"status": "COMPLETED", "conclusion": "SUCCESS"}]), "green")

    def test_checks_state(self):
        self.assertEqual(gh_module.checks_state(None), "none")
        self.assertEqual(gh_module.checks_state([]), "none")
        self.assertEqual(gh_module.checks_state([{"state": "SUCCESS"}]), "green")
        self.assertEqual(gh_module.checks_state(
            [{"state": "SUCCESS"}, {"state": "PENDING"}]), "pending")
        self.assertEqual(gh_module.checks_state(
            [{"state": "NEUTRAL"}, {"state": "FAILURE"}]), "red")

    def test_checks_state_with_required_checks(self):
        # 1. checks_state with required=["checks"] returns "green" when checks=SUCCESS and Vercel=FAILURE
        rollup = [
            {"name": "checks", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "Vercel", "status": "COMPLETED", "conclusion": "FAILURE"},
        ]
        self.assertEqual(gh_module.checks_state(rollup, required=["checks"]), "green")

        # 2. checks_state with required=["checks"] returns "red" when checks=FAILURE
        rollup_fail = [
            {"name": "checks", "status": "COMPLETED", "conclusion": "FAILURE"},
            {"name": "Vercel", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ]
        self.assertEqual(gh_module.checks_state(rollup_fail, required=["checks"]), "red")

        # 3. checks_state with required=None returns "red" when any check in rollup fails
        self.assertEqual(gh_module.checks_state(rollup, required=None), "red")

        # 4. checks_state with required=["checks"] returns "pending" when checks is pending or missing
        self.assertEqual(gh_module.checks_state([], required=["checks"]), "pending")
        self.assertEqual(gh_module.checks_state([{"name": "checks", "status": "IN_PROGRESS"}], required=["checks"]), "pending")

        # 5. non_required_failures helper identifies failing non-required checks
        self.assertEqual(gh_module.non_required_failures(rollup, required=["checks"]), ["Vercel"])

        # 6. StatusContext entries (fields context/state, no name/conclusion)
        rollup_status_context = [
            {"name": "checks", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"context": "Vercel", "state": "FAILURE"},
        ]
        self.assertEqual(gh_module.checks_state(rollup_status_context, required=["checks"]), "green")
        self.assertEqual(gh_module.non_required_failures(rollup_status_context, required=["checks"]), ["Vercel"])

        # StatusContext as required check
        rollup_sc_req = [
            {"context": "continuous-integration/travis-ci", "state": "SUCCESS"},
            {"name": "optional-bot", "status": "COMPLETED", "conclusion": "FAILURE"},
        ]
        self.assertEqual(gh_module.checks_state(rollup_sc_req, required=["continuous-integration/travis-ci"]), "green")
        self.assertEqual(gh_module.non_required_failures(rollup_sc_req, required=["continuous-integration/travis-ci"]), ["optional-bot"])



class MigrationTests(unittest.TestCase):
    def test_a_db_from_before_the_columns_gets_them(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "mahler.db")
            con = sqlite3.connect(path)
            con.execute(
                "CREATE TABLE items (project TEXT NOT NULL, number INTEGER NOT NULL,"
                " title TEXT, state TEXT NOT NULL DEFAULT 'inbox',"
                " labels TEXT NOT NULL DEFAULT '[]', priority INTEGER NOT NULL DEFAULT 2,"
                " depends TEXT NOT NULL DEFAULT '[]', pin TEXT, branch TEXT,"
                " attempts INTEGER NOT NULL DEFAULT 0, epoch INTEGER NOT NULL DEFAULT 0,"
                " created_at TEXT, sorted_at TEXT, state_changed_at TEXT,"
                " last_comment_at TEXT, mirror TEXT, PRIMARY KEY (project, number))")
            con.commit()
            con.close()
            led = Ledger(path)
            self.assertIsNone(led.item("x", 5))
            led.upsert_item("x", 5, pr=7, summary="s")
            self.assertEqual(led.item("x", 5)["pr"], 7)


class FreshnessAdapterTests(unittest.TestCase):
    def test_dependency_file_snapshots_only_include_changed_dependency_files(self):
        with tempfile.TemporaryDirectory() as d:
            repo, origin = os.path.join(d, "repo"), os.path.join(d, "origin.git")
            subprocess.run(["git", "init", "-b", "main", repo], check=True,
                           capture_output=True)
            subprocess.run(["git", "init", "--bare", origin], check=True,
                           capture_output=True)

            def git(*args):
                return subprocess.run(["git", "-C", repo, *args], check=True,
                                      capture_output=True, text=True).stdout.strip()

            git("remote", "add", "origin", origin)
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.com")

            def commit(message):
                git("add", "-A")
                git("commit", "-m", message)
                return git("rev-parse", "HEAD")

            with open(os.path.join(repo, "README.md"), "w") as file:
                file.write("base\n")
            commit("base")
            git("push", "origin", "HEAD:main")
            with open(os.path.join(repo, "package.json"), "w") as file:
                file.write('{"dependencies":{"safe-package":"^1.2.0"}}\n')
            with open(os.path.join(repo, "package-lock.json"), "w") as file:
                file.write('{"packages":{"node_modules/safe-package":{"version":"1.2.3"}}}\n')
            head = commit("add npm dependency")
            git("push", "origin", "HEAD:topic")
            gh = gh_module.GH("test/repo")
            self.assertTrue(gh.base_in_head(repo, "main", head))
            before, after = gh.dependency_files(repo, "main", head)
            self.assertEqual(before, {})
            self.assertEqual(set(after), {"package.json", "package-lock.json"})
            git("push", "origin", "HEAD:main")

            with open(os.path.join(repo, "README.md"), "a") as file:
                file.write("unchanged dependencies\n")
            source_only_head = commit("change documentation")
            git("push", "origin", "HEAD:topic")
            self.assertTrue(gh.base_in_head(repo, "main", source_only_head))
            self.assertEqual(gh.dependency_files(repo, "main", source_only_head), ({}, {}))

    def test_dependency_files_hashes_binary_wrapper_jar(self):
        import hashlib
        with tempfile.TemporaryDirectory() as d:
            repo, origin = os.path.join(d, "repo"), os.path.join(d, "origin.git")
            subprocess.run(["git", "init", "-b", "main", repo], check=True, capture_output=True)
            subprocess.run(["git", "init", "--bare", origin], check=True, capture_output=True)

            def git(*args):
                return subprocess.run(["git", "-C", repo, *args], check=True,
                                      capture_output=True, text=True).stdout.strip()

            git("remote", "add", "origin", origin)
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.com")
            with open(os.path.join(repo, "README.md"), "w") as file:
                file.write("base\n")
            git("add", "-A")
            git("commit", "-m", "base")
            git("push", "origin", "HEAD:main")
            jar = bytes(range(256)) + b"\xff\xfe"
            os.makedirs(os.path.join(repo, "gradle", "wrapper"))
            with open(os.path.join(repo, "gradle", "wrapper", "gradle-wrapper.jar"), "wb") as file:
                file.write(jar)
            git("add", "-A")
            git("commit", "-m", "wrapper")
            head = git("rev-parse", "HEAD")
            git("push", "origin", "HEAD:topic")
            before, after = gh_module.GH("test/repo").dependency_files(repo, "main", head)
            self.assertEqual(before, {})
            self.assertEqual(after, {"gradle/wrapper/gradle-wrapper.jar":
                                     "sha256:" + hashlib.sha256(jar).hexdigest()})

    def test_dependency_files_fetches_remote_only_head_and_stale_target(self):
        with tempfile.TemporaryDirectory() as d:
            origin, seed, consumer = (os.path.join(d, n) for n in ("o.git", "seed", "c"))

            def git(repo, *args):
                return subprocess.run(["git", "-C", repo, *args], check=True,
                                      capture_output=True, text=True).stdout.strip()

            subprocess.run(["git", "init", "--bare", "-b", "main", origin],
                           check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "main", seed], check=True,
                           capture_output=True)
            git(seed, "config", "user.name", "T")
            git(seed, "config", "user.email", "t@example.com")
            git(seed, "remote", "add", "origin", origin)

            def commit(name, text, msg):
                with open(os.path.join(seed, name), "w") as f:
                    f.write(text)
                git(seed, "add", "-A")
                git(seed, "commit", "-m", msg)
                return git(seed, "rev-parse", "HEAD")

            commit("README.md", "x\n", "base")
            git(seed, "push", "origin", "main")
            subprocess.run(["git", "clone", origin, consumer], check=True,
                           capture_output=True)
            consumer_head = git(consumer, "rev-parse", "HEAD")
            commit("package.json", '{"dependencies":{"a":"1"}}\n', "target moves")
            git(seed, "push", "origin", "main")
            git(seed, "checkout", "-b", "topic")
            head = commit("package.json", '{"dependencies":{"a":"2"}}\n', "pr")
            git(seed, "push", "origin", "topic")
            gh = gh_module.GH("test/repo")
            with self.assertRaises(subprocess.CalledProcessError):
                git(consumer, "rev-parse", "--verify", f"{head}^{{commit}}")
            before, after = gh.dependency_files(consumer, "main", head)
            self.assertIn('"a":"1"', before["package.json"])
            self.assertIn('"a":"2"', after["package.json"])
            self.assertEqual(git(consumer, "rev-parse", "HEAD"), consumer_head)
            for bad in ("zz", "0" * 40):
                with self.assertRaises(gh_module.GHError):
                    gh.dependency_files(consumer, "main", bad)
            git(consumer, "remote", "set-url", "origin", os.path.join(d, "missing.git"))
            with self.assertRaises(gh_module.GHError):
                gh.dependency_files(consumer, "main", head)

    def test_real_origin_drift_and_replacement_head(self):
        with tempfile.TemporaryDirectory() as d:
            repo, origin = os.path.join(d, "repo"), os.path.join(d, "origin.git")
            def git(*args):
                return subprocess.run(["git", "-C", repo, *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            subprocess.run(["git", "init", "-b", "release", repo], check=True,
                           capture_output=True)
            subprocess.run(["git", "init", "--bare", origin], check=True, capture_output=True)
            git("remote", "add", "origin", origin)
            def commit(message):
                git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "--allow-empty", "-m", message)
                return git("rev-parse", "HEAD")
            base = commit("base")
            git("push", "origin", "HEAD:release")
            head = commit("PR work")
            git("push", "origin", "HEAD:topic")
            gh = gh_module.GH("test/repo")
            self.assertTrue(gh.base_in_head(repo, "release", head))
            # Advance origin independently, leaving the checked PR head untouched.
            tree = git("rev-parse", f"{base}^{{tree}}")
            moved = git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                        "commit-tree", tree, "-p", base, "-m", "independent base change")
            git("push", "origin", f"{moved}:release")
            self.assertFalse(gh.base_in_head(repo, "release", head))
            self.assertEqual(git("rev-parse", "HEAD"), head)
            with self.assertRaises(gh_module.GHError):
                gh.base_in_head(repo, "missing", head)
            git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                "merge", "--no-edit", moved)
            replacement = git("rev-parse", "HEAD")
            git("push", "origin", "HEAD:topic")
            self.assertTrue(gh.base_in_head(repo, "release", replacement))

    def test_merge_pins_checked_sha_and_keeps_account(self):
        env = {"GH_CONFIG_DIR": "/test/account"}
        with mock.patch.object(gh_module, "_gh") as call:
            gh_module.GH("x/y", env=env).pr_merge(88, "a" * 40)
        call.assert_called_once_with("pr", "merge", "88", "-R", "x/y", "--squash",
                                     "--delete-branch", "--match-head-commit", "a" * 40,
                                     env=env)

    def test_fetch_order_and_git_account_are_preserved(self):
        env = {"GH_CONFIG_DIR": "/test/account"}
        head, base = "a" * 40, "b" * 40
        with mock.patch.object(gh_module, "_git", side_effect=[
                "", "", "", base, "false"]) as git, mock.patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 0, "", "")) as ancestry:
            self.assertTrue(gh_module.GH("x/y", env=env).base_in_head(
                "/test/checkout", "release/v2", head))
        self.assertEqual(git.call_args_list, [
            mock.call("/test/checkout", "check-ref-format", "refs/heads/release/v2", env=env),
            mock.call("/test/checkout", "fetch", "--quiet", "--no-tags", "origin", head, env=env),
            mock.call("/test/checkout", "fetch", "--quiet", "--no-tags", "origin",
                      "+refs/heads/release/v2:refs/remotes/origin/release/v2", env=env),
            mock.call("/test/checkout", "rev-parse", "--verify",
                      "refs/remotes/origin/release/v2^{commit}", env=env),
            mock.call("/test/checkout", "rev-parse", "--is-shallow-repository", env=env),
        ])
        ancestry.assert_called_once_with(
            ["git", "-C", "/test/checkout", "merge-base", "--is-ancestor", base, head],
            capture_output=True, text=True, timeout=90, env=env)

    def test_shallow_history_is_unknown(self):
        gh = gh_module.GH("x/y")
        with mock.patch.object(gh, "_git", side_effect=["", "", "", "b" * 40, "true"]), \
                self.assertRaisesRegex(gh_module.GHError, "complete checkout"):
            gh.base_in_head("unused", "main", "a" * 40)

    def test_ancestry_timeout_is_unknown(self):
        gh = gh_module.GH("x/y")
        with mock.patch.object(gh, "_git", side_effect=["", "", "", "b" * 40, "false"]), \
                mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 90)), \
                self.assertRaisesRegex(gh_module.GHError, "ancestry check failed"):
            gh.base_in_head("unused", "main", "a" * 40)

    def test_missing_metadata_and_indeterminate_git_fail_closed(self):
        gh = gh_module.GH("x/y")
        for base, head in ((None, "a" * 40), ("main", None), ("main", "--option")):
            with self.subTest(base=base, head=head), self.assertRaises(gh_module.GHError):
                gh.base_in_head("unused", base, head)
        with mock.patch.object(gh, "_git", side_effect=["", "", "", "b" * 40, "false"]), \
                mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 128, "", "missing object")), self.assertRaises(gh_module.GHError):
            gh.base_in_head("unused", "main", "a" * 40)


class PushBranchTests(unittest.TestCase):
    def test_pushes_once_and_is_idempotent(self):
        def git(*a, cwd=None):
            return subprocess.run(["git", *a], cwd=cwd, check=True,
                                  capture_output=True, text=True)
        with tempfile.TemporaryDirectory() as d:
            origin = os.path.join(d, "origin.git")
            repo = os.path.join(d, "repo")
            git("init", "--bare", "-b", "main", origin)
            git("init", "-b", "main", repo)
            git("remote", "add", "origin", origin, cwd=repo)
            cfg = ["-c", "user.email=t@t", "-c", "user.name=t"]
            git(*cfg, "commit", "--allow-empty", "-m", "base", cwd=repo)
            git(*cfg, "commit", "--allow-empty", "-m", "the work", cwd=repo)
            git("push", "--quiet", origin, "HEAD:refs/heads/mahler/snapshot/5-run7",
                cwd=repo)
            gh = gh_module.GH("x/y")
            sha = gh.push_branch(repo, "mahler/5-thing", "mahler/snapshot/5-run7")
            out = git("ls-remote", origin, "refs/heads/mahler/5-thing")
            self.assertTrue(out.stdout.startswith(sha))
            self.assertEqual(gh.push_branch(repo, "mahler/5-thing",
                                            "mahler/snapshot/5-run7"), sha)


if __name__ == "__main__":
    unittest.main()


class TestClassifiedReview(unittest.TestCase):
    setUp = ShipTests.setUp
    item = ShipTests.item

    def finding(self, severity="follow-up", **fields):
        return dict(severity=severity, category="behavior", location="app.py:12",
                    scenario="Retry after an interrupted request", consequence="Request is lost", **fields)

    def ending(self, findings, verdict="pass", rid=10):
        self.led.upsert_item("x", 5, pr=88, labels=json.dumps(["size:m"]))
        self.led.set_kv("review:x#5", json.dumps({"sha": "abc123", "run_id": rid, "pr": 88}))
        return SimpleNamespace(led=self.led, ctx=self.ctx, project="x", number=5,
            item=self.item(), run={"id": rid, "platform": "agy-gemini"},
            rest=json.dumps({"findings": findings}), outcome="completed", set_state=mock.Mock())

    def finish(self, ending, verdict="pass"):
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            getattr(finalize, "_review_passed" if verdict == "pass" else "_review_failed")(ending)

    def gate(self):
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "_merge_queued") as merge, \
                mock.patch.object(ship, "_review_triggered_fix") as fix, \
                mock.patch.object(ship, "_start_review_run") as start:
            ship._review_gate(self.ctx, "x", self.item(), 88, self.gh.pr_view(88))
        return merge, fix, start

    def test_fail_verdict_with_extra_top_level_key_is_not_inconclusive(self):
        ending = self.ending([self.finding("blocking")])
        ending.rest = json.dumps({"findings": [self.finding("blocking")],
                                  "verification": "ran the tests"})
        with mock.patch.object(finalize, "_review_inconclusive") as inconclusive:
            self.finish(ending, "fail")
        inconclusive.assert_not_called()
        ending.set_state.assert_called()
        self.assertEqual(ending.set_state.call_args.args[0], "verifying")
        self.assertTrue(json.loads(self.led.get_kv("reviewfindings:x#5")))

    def test_followups_merge_without_fix_and_retries_preserve_links(self):
        ending = self.ending([self.finding()])
        self.finish(ending)
        self.finish(ending)
        self.gh.issue_by_marker = mock.Mock(return_value=None)
        self.gh.create_issue = mock.Mock(return_value="https://github.com/x/y/issues/99")
        self.cfg["projects"]["x"].update(scope="label", scope_label="managed")
        merge, fix, _ = self.gate()
        merge.assert_called_once()
        fix.assert_not_called()
        args = self.gh.create_issue.call_args.args
        self.assertIn("managed", args[2])
        self.assertIn("mahler:inbox", args[2])
        self.assertIn("https://github.com/x/y/issues/5", args[1])
        self.assertIn("https://github.com/x/y/pull/88", args[1])
        self.assertNotIn("Part of", args[1])
        self.assertNotIn("Depends on", args[1])
        self.finish(ending)
        self.gate()
        self.gh.create_issue.assert_called_once()
        self.assertTrue(any("issues/99" in c for c in self.gh.comments))

    def test_mixed_only_hands_blockers_to_fix_and_retains_followups(self):
        blocker = self.finding("blocking")
        follow = {**self.finding(), "location": "extra.py:20"}
        self.finish(self.ending([blocker, follow]), "fail")
        merge, fix, _ = self.gate()
        merge.assert_not_called()
        self.assertIn("app.py:12", fix.call_args.args[-1])
        self.assertNotIn("extra.py", fix.call_args.args[-1])
        self.finish(self.ending([], rid=11))
        records = json.loads(self.led.get_kv("reviewresults:x#5"))
        self.assertEqual(len(records["10"]["findings"]), 2)
        self.assertEqual(records["10"]["sha"], "abc123")
        self.gh.issue_by_marker = mock.Mock(return_value="https://github.com/x/y/issues/99")
        self.gh.create_issue = mock.Mock()
        self.gate()[0].assert_called_once()
        self.gh.create_issue.assert_not_called()

    def test_malformed_inconsistent_and_missing_citations_never_approve(self):
        for text in ('{"findings":', '{"findings":{}}', '{"findings":[{}]}', '',
                     json.dumps({"findings": [self.finding("blocking")]})):
            with self.subTest(text=text):
                ending = self.ending([])
                ending.rest = text
                self.finish(ending)
                self.assertIsNone(self.led.get_kv("review:x#5"))
        from mahler import review
        f = {**self.finding("blocking"), "category": "spec"}
        body = "## Done when\n- [ ] Retries preserve requests\n## Context\nOther text"
        for citation in (None, "", "Other text", "Retries preserve requests"):
            f["done_when"] = citation
            with self.assertRaises(ValueError):
                review.parse("fail", json.dumps({"findings": [f]}), body)
        f["done_when"] = "- [ ] Retries preserve requests"
        self.assertEqual(review.parse("fail", json.dumps({"findings": [f]}), body), [f])
        with self.assertRaises(ValueError):
            review.parse("fail", '{"findings":[]}', body)

    def test_failure_retry_and_remote_recovery_after_lost_local_write(self):
        self.finish(self.ending([self.finding()]))
        self.gh.issue_by_marker = mock.Mock(side_effect=gh_module.GHError("offline"))
        self.gh.create_issue = mock.Mock(return_value="https://github.com/x/y/issues/99")
        merge, fix, _ = self.gate()
        merge.assert_not_called()
        fix.assert_not_called()
        self.gh.issue_by_marker.side_effect = None
        self.gh.issue_by_marker.return_value = None
        before = self.led.get_kv("reviewresults:x#5")
        original = self.led.set_kv
        def lose_write(key, value):
            if key == "reviewresults:x#5":
                raise RuntimeError("process died")
            original(key, value)
        with mock.patch.object(self.led, "set_kv", side_effect=lose_write):
            with self.assertRaises(RuntimeError):
                self.gate()
        self.assertEqual(self.led.get_kv("reviewresults:x#5"), before)
        self.ctx = scheduler.Ctx(self.cfg, self.led)  # restart, only ledger survives
        self.gh.issue_by_marker.return_value = "https://github.com/x/y/issues/99"
        self.gate()[0].assert_called_once()
        self.gh.create_issue.assert_called_once()

    def test_stale_head_and_dry_run_never_file(self):
        self.finish(self.ending([self.finding()]))
        self.gh.create_issue = mock.Mock()
        self.gh.issue_by_marker = mock.Mock()
        self.gh.head_sha = "new-head"
        merge, fix, start = self.gate()
        merge.assert_not_called()
        start.assert_called_once()
        self.gh.head_sha = "abc123"
        self.ctx.dry_run = True
        self.gate()[0].assert_not_called()
        self.gh.issue_by_marker.assert_not_called()
        self.gh.create_issue.assert_not_called()

    def test_old_finalization_does_not_replace_new_run(self):
        ending = self.ending([])
        newer = json.dumps({"sha": "new-head", "run_id": 11, "verdict": "pending"})
        self.led.set_kv("review:x#5", newer)
        self.finish(ending)
        self.assertEqual(self.led.get_kv("review:x#5"), newer)

    def test_create_failure_stays_pending_and_retries_without_fix(self):
        self.finish(self.ending([self.finding()]))
        self.gh.issue_by_marker = mock.Mock(return_value=None)
        self.gh.create_issue = mock.Mock(side_effect=gh_module.GHError("unavailable"))
        merge, fix, _ = self.gate()
        merge.assert_not_called()
        fix.assert_not_called()
        self.assertEqual(json.loads(self.led.get_kv("review:x#5"))["verdict"], "pass")
        self.gh.create_issue.side_effect = None
        self.gh.create_issue.return_value = "https://github.com/x/y/issues/99"
        self.gate()[0].assert_called_once()
        self.assertEqual(self.gh.issue_by_marker.call_count, 2)


class TestGreenReviewRounds(unittest.TestCase):
    setUp = ShipTests.setUp
    item = ShipTests.item
    finding = TestClassifiedReview.finding
    ending = TestClassifiedReview.ending
    finish = TestClassifiedReview.finish
    gate = TestClassifiedReview.gate

    def rounds(self):
        from mahler import review
        return review.window(self.led, "x", 5, self.item()["pr"])

    def complete_head(self, sha, findings, rid, pr=88):
        if not self.led.run(rid):
            self.led.create_run(id=rid, project="x", number=5, role="review",
                                platform="agy-gemini", epoch=1, status="ended",
                                outcome="REVIEW-FAIL" if any(f["severity"] == "blocking"
                                                           for f in findings) else "REVIEW-PASS")
        ending = self.ending(findings, rid=rid)
        if pr != 88:
            self.led.upsert_item("x", 5, pr=pr)
            ending.item = self.item()
        info = json.loads(self.led.get_kv("review:x#5"))
        info.update(sha=sha, pr=self.item()["pr"])
        self.led.set_kv("review:x#5", json.dumps(info))
        self.gh.head_sha = sha
        self.finish(ending, "fail" if any(f["severity"] == "blocking" for f in findings) else "pass")
        return ending

    def convergence_case(self, threshold=2, line=12):
        self.cfg["projects"]["x"]["review_green_rounds"] = threshold
        criterion = "- [ ] Unrelated human questions remain parked"
        self.gh.issue_body = mock.Mock(return_value="## Done when\n" + criterion)
        first = {**self.finding("blocking"), "category": "spec", "done_when": criterion}
        for number in range(1, threshold):
            self.complete_head(f"head-{number}", [first], number)
            self.gate()[1].assert_called_once()
        current = {**first, "location": f"app.py:{line}", "scenario": "A new timing edge case",
                   "convergence": {
                       "relation": "new-edge-case", "prior_sha": "head-1",
                       "prior_scenario": first["scenario"],
                       "fixed": {"location": "app.py:12", "evidence": "Original retry now preserves the question"},
                       "acceptance_tests": [{"test": "tests/test_app.py::test_parked", "result": "pass",
                                             "evidence": "Ran on current head: original retry remains parked"}],
                       "outside_tests": "Concurrent timing scenario outside the stated retry case"}}
        self.gh.issue_by_marker = mock.Mock(return_value=None)
        self.gh.create_issue = mock.Mock(return_value="https://github.com/x/y/issues/99")
        return current

    def test_same_file_incoming_blocker_converges(self):
        for threshold, line in ((2, 12), (2, 192), (3, 12), (3, 192)):
            with self.subTest(threshold=threshold, line=line):
                self.led.set_kv("reviewrounds:x#5:88", None)
                self.led.set_kv("reviewresults:x#5", None)
                finding = self.convergence_case(threshold, line)
                self.complete_head(f"head-{threshold}", [finding], threshold)
                with mock.patch.object(ship, "_maybe_start_design") as design:
                    merge, fix, start = self.gate()
                merge.assert_called_once()
                fix.assert_not_called()
                start.assert_not_called()
                design.assert_not_called()
                self.gh.create_issue.assert_called_once()
                self.assertTrue(any("Conductor convergence" in c for c in self.gh.comments))
                records = json.loads(self.led.get_kv("reviewresults:x#5"))
                row = records[str(threshold)]["findings"][0]
                self.assertEqual(row["severity"], "blocking")
                self.assertEqual(row["effective_severity"], "follow-up")
                self.assertTrue(row["linked"])
                self.ctx = scheduler.Ctx(self.cfg, self.led)
                self.gate()[0].assert_called_once()
                self.gh.create_issue.assert_called_once()
                self.assertEqual(len(self.rounds()), threshold)

    def test_same_file_protected_controls_and_mixed_review(self):
        import copy
        current = self.convergence_case()
        for control in ("unresolved", "regression", "acceptance-failure", "security",
                        "data-loss", "behavior", "different-criterion", "missing-evidence",
                        "failed-test", "unknown-head", "different-file", "same-scenario", "mixed"):
            with self.subTest(control=control):
                f = copy.deepcopy(current)
                if control in {"unresolved", "regression", "acceptance-failure"}:
                    f["convergence"].update(relation=control, defect={
                        "location": "app.py:12", "test": "tests/test_app.py::test_parked",
                        "evidence": "First-fix test now fails: question disappears"})
                elif control in {"security", "data-loss", "behavior"}:
                    f["category"] = control
                elif control == "different-criterion":
                    f["done_when"] = "- [ ] Other criterion"
                    self.gh.issue_body.return_value += "\n" + f["done_when"]
                elif control == "missing-evidence":
                    del f["convergence"]
                elif control == "failed-test":
                    f["convergence"]["acceptance_tests"][0]["result"] = "fail"
                elif control == "unknown-head":
                    f["convergence"]["prior_sha"] = "unreviewed"
                elif control == "different-file":
                    f["location"] = "other.py:12"
                elif control == "same-scenario":
                    f["scenario"] = f["convergence"]["prior_scenario"]
                findings = [f]
                if control == "mixed":
                    findings.append({**self.finding("blocking"), "category": "security"})
                self.complete_head("head-2", findings, 100 + len(self.rounds()[0]["reviews"]))
                # Isolate archived run identity between control fixtures.
                self.led.set_kv("reviewresults:x#5", None)
                info = json.loads(self.led.get_kv("review:x#5"))
                from mahler import review
                ending = SimpleNamespace(project="x", number=5, led=self.led,
                    run={"id": info["run_id"]}, item=self.item(), rest=json.dumps(findings))
                review.remember(ending, info, findings)
                merge, fix, _ = self.gate()
                merge.assert_not_called()
                fix.assert_called_once()
                if control == "mixed":
                    self.assertNotIn("new timing edge case", fix.call_args.args[-1])
                self.gh.create_issue.assert_not_called()

    def test_demoted_followup_failures_retry_durably(self):
        f = self.convergence_case()
        self.complete_head("head-2", [f], 2)
        self.gh.create_issue.side_effect = gh_module.GHError("offline")
        self.gate()[0].assert_not_called()
        self.gh.create_issue.side_effect = None
        with mock.patch.object(self.gh, "comment", side_effect=gh_module.GHError("offline")):
            self.gate()[0].assert_not_called()
        self.assertEqual(self.gh.create_issue.call_count, 2)
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        args = SimpleNamespace(item=("x", 5), pr=88, branch=None, holder="test", summary=None)
        with mock.patch.object(cli, "project_client", return_value=self.gh):
            self.assertEqual(cli.cmd_ship(args, self.cfg, self.led), 0)
        self.gate()[2].assert_called_once()  # Explicit re-ship requires fresh evidence.
        self.complete_head("head-2", [], 3)
        self.gate()[0].assert_called_once()
        self.gate()[0].assert_called_once()
        self.assertEqual(self.gh.create_issue.call_count, 2)
        self.assertEqual(len(self.rounds()), 2)

    def test_demoted_path_requires_current_green_head_and_threshold(self):
        f = self.convergence_case()
        self.complete_head("head-2", [f], 2)
        for state in ("FAILURE", "PENDING"):
            self.gh.rollup = [{"state": state}]
            self.gate()[0].assert_not_called()
        self.gh.rollup = [{"state": "SUCCESS"}]
        self.gh.head_sha = "stale"
        self.gate()[0].assert_not_called()
        self.gh.head_sha = "head-2"
        self.cfg["projects"]["x"]["review_green_rounds"] = 3
        self.gate()[1].assert_called_once()
        self.gh.create_issue.assert_not_called()
        # A different PR cannot borrow the old criterion evidence.
        self.led.upsert_item("x", 5, pr=89)
        info = json.loads(self.led.get_kv("review:x#5"))
        info["pr"] = 89
        self.led.set_kv("review:x#5", json.dumps(info))
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "_review_triggered_fix") as fix, \
                mock.patch.object(ship, "_merge_queued") as merge:
            ship._review_gate(self.ctx, "x", self.item(), 89, self.gh.pr_view(89))
        fix.assert_called_once()
        merge.assert_not_called()

    def test_inclusive_threshold_and_different_file_followups_merge(self):
        from mahler import review
        for threshold in (2, 3):
            self.cfg["projects"]["x"]["review_green_rounds"] = threshold
            self.led.set_kv("reviewrounds:x#5:88", None)
            self.led.set_kv("reviewresults:x#5", None)
            self.gh.issue_by_marker = mock.Mock(return_value=None)
            self.gh.create_issue = mock.Mock(return_value="https://github.com/x/y/issues/99")
            for number in range(1, threshold + 2):
                with self.subTest(threshold=threshold, number=number):
                    sha = f"head-{number}"
                    self.led.upsert_item("x", 5, pr=88)
                    context = review.start_context(self.ctx, "x", self.item(), 88, sha)
                    self.assertIn(f"Green review round: {number};", context)
                    self.assertEqual("Convergence threshold reached" in context, number >= threshold)
                    finding = {**self.finding(), "location": f"file{number}.py:10"}
                    self.complete_head(sha, [finding], threshold * 10 + number)
                    merge, fix, _ = self.gate()
                    merge.assert_called_once()
                    fix.assert_not_called()
                    self.assertEqual(len(self.rounds()), number)
            self.assertIsNotNone(self.led.get_kv("reviewdrift:x#5:88"))
            self.assertEqual(self.gh.create_issue.call_count, threshold + 1)
            self.assertTrue(any("Classified as nonblocking" in c for c in self.gh.comments))

    def test_new_and_unresolved_blockers_remain_blocking_after_threshold(self):
        for i, category in enumerate(("security", "security", "data-loss", "behavior"), 1):
            f = {**self.finding("blocking"), "category": category}
            if i == 4:
                f.update(location="different.py:20", scenario="A normal save loses the update")
            self.complete_head(f"head-{i}", [f], i)
            merge, fix, _ = self.gate()
            merge.assert_not_called()
            fix.assert_called_once()
            self.assertEqual(len(self.rounds()), i)
        # Same file/line does not establish the same classified defect.
        from mahler import review
        a = self.finding("blocking")
        self.assertTrue(review.same_findings([a], [a]))
        self.assertFalse(review.same_findings([a], [{**a, "scenario": "New evidence"}]))

    def test_rounds_survive_restart_retries_and_manual_reship(self):
        ending = self.complete_head("abc123", [], 10)
        self.gate()
        self.finish(ending)
        self.gate()
        self.complete_head("abc123", [], 11)  # alternate reviewer, same head
        self.gate()
        self.assertEqual(len(self.rounds()), 1)
        self.assertEqual(len(self.rounds()[0]["reviews"]), 2)
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        args = SimpleNamespace(item=("x", 5), pr=88, branch=None, holder="test", summary=None)
        with mock.patch.object(cli, "project_client", return_value=self.gh):
            self.assertEqual(cli.cmd_ship(args, self.cfg, self.led), 0)
        self.gate()
        self.assertEqual(len(self.rounds()), 1)
        self.complete_head("second-head", [], 12)
        self.gate()
        self.assertEqual(len(self.rounds()), 2)
        # Same SHA on a different PR cannot reuse the old verdict or round window.
        self.led.upsert_item("x", 5, pr=89)
        with mock.patch.object(ship, "_start_review_run") as start, \
                mock.patch.object(self.ctx, "gh", return_value=self.gh):
            ship._review_gate(self.ctx, "x", self.item(), 89, self.gh.pr_view(89))
        start.assert_called_once()
        self.assertEqual(self.rounds(), [])
        from mahler import review
        self.assertIn("Green review round: 1;",
                      review.start_context(self.ctx, "x", self.item(), 89, "second-head"))
        self.led.create_run(id=13, project="x", number=5, role="review",
                            platform="agy-gemini", epoch=1, status="ended", outcome="REVIEW-PASS")
        self.led.set_kv("review:x#5", json.dumps({
            "sha": "second-head", "pr": 89, "verdict": "pass", "run_id": 13,
            "classified": []}))
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "_merge_queued") as merge:
            ship._review_gate(self.ctx, "x", self.item(), 89, self.gh.pr_view(89))
        merge.assert_called_once()
        self.assertEqual(len(self.rounds()), 1)
        self.assertEqual(len(review.window(self.led, "x", 5, 88)), 2)

    def test_red_pending_stale_and_missing_verdicts_never_count(self):
        self.complete_head("abc123", [], 10)
        for rollup in ([{"state": "FAILURE"}], [{"state": "PENDING"}]):
            self.gh.rollup = rollup
            merge, fix, start = self.gate()
            merge.assert_not_called()
            fix.assert_not_called()
            start.assert_not_called()
            self.assertEqual(self.rounds(), [])
        self.gh.rollup = [{"state": "SUCCESS"}]
        self.gh.head_sha = "new-head"
        self.gate()[2].assert_called_once()
        self.assertEqual(self.rounds(), [])
        self.gh.head_sha = "abc123"
        for info in ({}, {"sha": "abc123", "verdict": "pending"}):
            self.led.set_kv("review:x#5", json.dumps(info))
            self.gate()[2].assert_called_once()
            self.assertEqual(self.rounds(), [])

    def test_review_start_receives_prior_classified_evidence(self):
        f = self.finding("blocking")
        self.complete_head("old-head", [f], 10)
        self.gate()
        self.gh.head_sha = "new-head"
        self.led.set_kv("review:x#5", None)
        with mock.patch.object(ship, "start", return_value=True) as start:
            ship._start_review_run(self.ctx, "x", self.item(), 88, self.gh.pr_view(88), "new-head")
        context = start.call_args.kwargs["context"]
        self.assertIn("Green review round: 2; review_green_rounds: 2", context)
        self.assertIn(f["scenario"], context)
        self.assertIn("Do not revive fixed findings without new evidence", context)

    def test_same_location_new_classified_evidence_is_not_repeat(self):
        previous = self.finding("blocking")
        current = {**previous, "scenario": "A newly demonstrated failure on the same line"}
        for i, f in enumerate((previous, current), 1):
            self.complete_head(f"head-{i}", [f], i)
            self.gate()
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            self.assertIsNone(ship._repeat_finding(self.ctx, "x", 5, self.gh.pr_view(88)))
        current["scenario"] = previous["scenario"]
        history = json.loads(self.led.get_kv("reviewfindings:x#5"))
        history[-1]["classified"] = [current]
        self.led.set_kv("reviewfindings:x#5", json.dumps(history))
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            self.assertIsNotNone(ship._repeat_finding(self.ctx, "x", 5, self.gh.pr_view(88)))

    def test_before_threshold_blocker_starts_fix_without_design(self):
        self.cfg["projects"]["x"]["review_green_rounds"] = 3
        finding = {**self.finding("blocking"), "location": "a.py:10"}
        self.complete_head("head-1", [finding], 1)
        merge, fix, _ = self.gate()
        merge.assert_not_called()
        fix.assert_called_once()
        self.assertIsNone(self.led.get_kv("design:x#5:88:head-1"))

    def test_design_starts_only_at_threshold_after_drift_is_established(self):
        self.cfg["projects"]["x"]["review_green_rounds"] = 4
        later = NOW + timedelta(hours=2)
        self.led.record_usage("claude-opus", "5h", 10, later)
        self.led.record_usage("claude-opus", "weekly", 10, later)
        self.led.claim("x", 5, CONDUCTOR, "auto", 30, capacity=False)

        for number in range(1, 4):
            finding = {**self.finding("blocking"),
                       "location": f"file-{number}.py:{number * 10}"}
            self.complete_head(f"head-{number}", [finding], number)
            merge, fix, _ = self.gate()
            merge.assert_not_called()
            fix.assert_called_once()
            self.assertIsNone(self.led.get_kv(f"design:x#5:88:head-{number}"))

        self.assertIsNotNone(self.led.get_kv("reviewdrift:x#5:88"))
        finding = {**self.finding("blocking"), "location": "file-4.py:40"}
        self.complete_head("head-4", [finding], 4)
        with mock.patch.object(ship, "start", return_value=True) as start_mock:
            merge, fix, _ = self.gate()
            merge.assert_not_called()
            fix.assert_not_called()
            design_calls = [call for call in start_mock.call_args_list
                            if len(call.args) > 3 and call.args[3] == "design"]
            self.assertEqual(len(design_calls), 1)
            self.assertFalse(any(call.args[3] == "fix"
                                 for call in start_mock.call_args_list
                                 if len(call.args) > 3))

    def test_threshold_with_disjoint_location_drift_starts_one_design_run_and_no_simultaneous_fix(self):
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        later = NOW + timedelta(hours=2)
        self.led.record_usage("claude-opus", "5h", 10, later)
        self.led.record_usage("claude-opus", "weekly", 10, later)
        self.led.claim("x", 5, CONDUCTOR, "auto", 30, capacity=False)
        self.complete_head("head-1", [{**self.finding("blocking"), "location": "a.py:10"}], 1)
        self.gate()
        self.complete_head("head-2", [{**self.finding("blocking"), "location": "b.py:20"}], 2)
        self.gate()
        self.complete_head("head-3", [{**self.finding("blocking"), "location": "c.py:30"}], 3)
        with mock.patch.object(ship, "start", return_value=True) as start_mock:
            merge, fix, _ = self.gate()
            merge.assert_not_called()
            fix.assert_not_called()
            start_mock.assert_called_once()
            self.assertEqual(start_mock.call_args.args[3], "design")
            self.assertEqual(start_mock.call_args.kwargs["handoff_from"][0], CONDUCTOR)

    def test_same_file_new_blockers_reproducing_1137_sequence_starts_design_instead_of_failing(self):
        # Reproduce mahler#1137 sequence: 3 green rounds with fresh blockers in the same file
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        later = NOW + timedelta(hours=2)
        self.led.record_usage("claude-opus", "5h", 10, later)
        self.led.record_usage("claude-opus", "weekly", 10, later)
        self.led.claim("x", 5, CONDUCTOR, "auto", 30, capacity=False)

        # Round 1: build (attempts=0), review fails with blocker in mahler/dependency_vetting.py
        f1 = {**self.finding("blocking"), "category": "behavior",
              "location": "mahler/dependency_vetting.py:100", "scenario": "First edge case"}
        self.complete_head("head-1", [f1], 1)
        _, fix1, _ = self.gate()
        fix1.assert_called_once()
        self.led.upsert_item("x", 5, attempts=1)

        # Round 2: fix 1 pushed head-2 (attempts=1), review fails with new blocker in same file
        f2 = {**self.finding("blocking"), "category": "security",
              "location": "mahler/dependency_vetting.py:250", "scenario": "Second edge case"}
        self.complete_head("head-2", [f2], 2)
        _, fix2, _ = self.gate()
        fix2.assert_called_once()
        self.led.upsert_item("x", 5, attempts=2)

        # Round 3: fix 2 pushed head-3 (attempts=2), review fails with third blocker in same file
        f3 = {**self.finding("blocking"), "category": "behavior",
              "location": "mahler/dependency_vetting.py:512", "scenario": "Third edge case"}
        self.complete_head("head-3", [f3], 3)
        self.assertIsNone(self.led.get_kv("reviewdrift:x#5:88"))  # same file, no drift

        # On round 3, attempts + 1 reaches max_attempts (3). Without design, it would fail.
        # With #1179, it starts one design run instead of failing with review_rejected.
        from mahler import failures
        with mock.patch.object(ship, "start", return_value=True) as start_mock, \
                mock.patch.object(failures, "report") as report_mock:
            merge, fix3, _ = self.gate()
            merge.assert_not_called()
            fix3.assert_not_called()
            report_mock.assert_not_called()
            self.assertNotEqual(self.item()["state"], "failed")
            start_mock.assert_called_once()
            self.assertEqual(start_mock.call_args.args[3], "design")
            self.assertEqual(start_mock.call_args.kwargs["handoff_from"][0], CONDUCTOR)

    def test_failed_design_start_retries_without_fix_or_competing_review(self):
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        later = NOW + timedelta(hours=2)
        self.led.record_usage("claude-opus", "5h", 10, later)
        self.led.record_usage("claude-opus", "weekly", 10, later)
        self.led.claim("x", 5, CONDUCTOR, "auto", 30, capacity=False)
        self.complete_head("head-1", [{**self.finding("blocking"), "location": "a.py:10"}], 1)
        self.gate()
        self.complete_head("head-2", [{**self.finding("blocking"), "location": "b.py:20"}], 2)
        self.gate()
        self.complete_head("head-3", [{**self.finding("blocking"), "location": "c.py:30"}], 3)
        with mock.patch.object(ship, "start", return_value=False) as start_mock:
            merge, fix, start_review = self.gate()
            merge.assert_not_called()
            fix.assert_not_called()
            start_review.assert_not_called()
            start_mock.assert_called_once()
            self.assertEqual(start_mock.call_args.args[3], "design")
        # Failed attempt is not recorded as completed, leaving it retryable
        self.assertIsNone(self.led.get_kv("design:x#5:88:head-3"))
        # Subsequent gate pass retries and succeeds when start returns True
        with mock.patch.object(ship, "start", return_value=True) as retry_mock:
            merge, fix, start_review = self.gate()
            merge.assert_not_called()
            fix.assert_not_called()
            start_review.assert_not_called()
            retry_mock.assert_called_once()
            self.assertEqual(retry_mock.call_args.args[3], "design")

    def test_design_capacity_wait_does_not_start_fix_run(self):
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        self.complete_head("head-1", [{**self.finding("blocking"), "location": "a.py:10"}], 1)
        self.gate()
        self.complete_head("head-2", [{**self.finding("blocking"), "location": "b.py:20"}], 2)
        self.gate()
        self.complete_head("head-3", [{**self.finding("blocking"), "location": "c.py:30"}], 3)
        self.gate()
        self.assertIsNotNone(self.led.get_kv("reviewdrift:x#5:88"))
        with mock.patch.object(router, "capacity_recovery", return_value=(["busy"], None, None)):
            merge, fix, _ = self.gate()
            merge.assert_not_called()
            fix.assert_not_called()
            wait = json.loads(self.led.get_kv("design-wait:x#5") or "{}")
            self.assertEqual(wait.get("state"), "capacity_wait")

    def test_one_design_only_across_ticks_and_restarts(self):
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        self.complete_head("head-1", [{**self.finding("blocking"), "location": "a.py:10"}], 1)
        self.gate()
        self.complete_head("head-2", [{**self.finding("blocking"), "location": "b.py:20"}], 2)
        self.gate()
        self.complete_head("head-3", [{**self.finding("blocking"), "location": "c.py:30"}], 3)
        # Active design run: waits across ticks without starting fix or another design
        self.led.create_run(project="x", number=5, role="design", platform="agy-gemini", status="running", epoch=1)
        with mock.patch.object(ship, "start") as start_mock:
            merge, fix, _ = self.gate()
            merge.assert_not_called()
            fix.assert_not_called()
            start_mock.assert_not_called()
        # Completed design run: duplicate ticks/restarts do not start a second design run
        self.led.q("DELETE FROM runs WHERE project='x' AND number=5 AND role='design'")
        self.led.set_kv("design:x#5:88:head-3", json.dumps({"disposition": "fix", "consumed": True}))
        with mock.patch.object(ship, "start") as start_mock:
            self.gate()
            self.assertFalse(any(c.args[3] == "design" for c in start_mock.call_args_list if len(c.args) > 3))

    def test_planned_fix_consumption_starts_one_fix_and_subsequent_head_reviewed(self):
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        plan = {
            "summary": "Fix all bugs",
            "files": ["a.py", "b.py"],
            "steps": ["step 1", "step 2"],
            "tests": "pytest"
        }
        self.complete_head("head-3", [{**self.finding("blocking"), "location": "c.py:30"}], 3)
        self.led.set_kv("design:x#5:88:head-3", json.dumps({
            "head": "head-3", "disposition": "fix", "plan": plan, "consumed": False
        }))
        with mock.patch.object(ship, "start", return_value=True) as start_mock:
            with mock.patch.object(self.ctx, "gh", return_value=self.gh):
                ship._review_gate(self.ctx, "x", self.item(), 88, self.gh.pr_view(88))
            start_mock.assert_called_once()
            self.assertEqual(start_mock.call_args.args[3], "fix")
            context = start_mock.call_args.kwargs["context"]
            self.assertIn("Fix all bugs", context)
            self.assertIn("step 1", context)
            self.assertIn("pytest", context)
        self.assertEqual(self.led.get_kv("design-consumed:x#5:88:head-3"), "1")
        record = json.loads(self.led.get_kv("design:x#5:88:head-3"))
        self.assertTrue(record.get("consumed"))
        # Subsequent new head triggers fresh independent review
        self.gh.head_sha = "head-4"
        self.led.set_kv("review:x#5", None)
        with mock.patch.object(ship, "_start_review_run") as start_review:
            with mock.patch.object(self.ctx, "gh", return_value=self.gh):
                ship._review_gate(self.ctx, "x", self.item(), 88, self.gh.pr_view(88))
            start_review.assert_called_once()

    def test_planned_fix_consumption_runs_at_max_attempts_without_failing(self):
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        plan = {
            "summary": "Fix all bugs",
            "files": ["a.py", "b.py"],
            "steps": ["step 1", "step 2"],
            "tests": "pytest"
        }
        self.led.upsert_item("x", 5, attempts=2)
        self.complete_head("head-3", [{**self.finding("blocking"), "location": "c.py:30"}], 3)
        self.led.set_kv("design:x#5:88:head-3", json.dumps({
            "head": "head-3", "disposition": "fix", "plan": plan, "consumed": False
        }))
        with mock.patch.object(ship, "start", return_value=True) as start_mock:
            with mock.patch.object(self.ctx, "gh", return_value=self.gh):
                ship._review_gate(self.ctx, "x", self.item(), 88, self.gh.pr_view(88))
            start_mock.assert_called_once()
            self.assertEqual(start_mock.call_args.args[3], "fix")
            context = start_mock.call_args.kwargs["context"]
            self.assertIn("Fix all bugs", context)
        self.assertNotEqual(self.item()["state"], "failed")
        self.assertEqual(self.led.get_kv("design-consumed:x#5:88:head-3"), "1")

    def test_design_result_followups_files_deduped_issues_and_merges(self):
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        findings = [{
            "severity": "follow-up", "category": "behavior",
            "location": "a.py:10", "scenario": "edge case", "consequence": "minor glitch"
        }]
        self.complete_head("head-3", [{**self.finding("blocking"), "location": "c.py:30"}], 3)
        self.led.set_kv("design:x#5:88:head-3", json.dumps({
            "head": "head-3", "run_id": 42, "disposition": "followups",
            "justification": "Minor edge case acceptable for v1",
            "findings": findings
        }))
        self.gh.issue_by_marker = mock.Mock(return_value=None)
        self.gh.create_issue = mock.Mock(return_value="https://github.com/x/y/issues/101")
        merge, fix, _ = self.gate()
        merge.assert_called_once()
        fix.assert_not_called()
        self.gh.create_issue.assert_called_once()
        self.assertTrue(any("issues/101" in c for c in self.gh.comments))
        self.assertTrue(any("Minor edge case acceptable for v1" in c for c in self.gh.comments))

    def test_design_result_followups_refuses_protected_blocker(self):
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        for keyword in ("security", "Done-when", "data loss"):
            with self.subTest(keyword=keyword):
                findings = [{
                    "severity": "follow-up", "category": keyword,
                    "location": "a.py:10", "scenario": f"Explicit {keyword} blocker", "consequence": "critical"
                }]
                self.complete_head("head-3", [{**self.finding("blocking"), "location": "c.py:30"}], 3)
                self.led.set_kv("design:x#5:88:head-3", json.dumps({
                    "head": "head-3", "run_id": 42, "disposition": "followups",
                    "justification": f"Acceptable despite {keyword}",
                    "findings": findings
                }))
                merge, fix, _ = self.gate()
                merge.assert_not_called()
                fix.assert_called_once()
        with self.subTest(case="unsatisfied-done-when-field"):
            findings = [{
                "severity": "follow-up", "category": "spec", "done_when": "- [ ] Must verify credentials",
                "location": "a.py:10", "scenario": "Credentials not verified", "consequence": "acceptance criteria unsatisfied"
            }]
            self.complete_head("head-3", [{**self.finding("blocking"), "location": "c.py:30"}], 3)
            self.led.set_kv("design:x#5:88:head-3", json.dumps({
                "head": "head-3", "run_id": 42, "disposition": "followups",
                "justification": "Acceptable follow-up",
                "findings": findings
            }))
            merge, fix, _ = self.gate()
            merge.assert_not_called()
            fix.assert_called_once()

    def test_design_result_followups_refuses_blocking_classified_blocker(self):
        for category in ("security", "data-loss"):
            for severity in ("blocking", "follow-up"):
                with self.subTest(category=category, severity=severity):
                    self.led.set_kv("reviewresults:x#5", None)
                    sha = f"head-{category}-{severity}"
                    findings = [{
                        "severity": severity, "category": category,
                        "location": "a.py:10", "scenario": "Retry after interruption",
                        "consequence": "Stored information is exposed or lost",
                    }]
                    # Keep the review failing for the nonblocking control, too.
                    findings.append(self.finding("blocking"))
                    self.complete_head(sha, findings, 3)
                    info = json.loads(self.led.get_kv("review:x#5"))
                    self.assertEqual(info["classified"], findings)
                    self.assertEqual(info["verdict"], "fail")
                    # Isolate the classified guard from the redundant prose guard.
                    info["findings"] = "Review requires a fix."
                    self.led.set_kv("review:x#5", json.dumps(info))
                    self.led.set_kv(f"design:x#5:88:{sha}", json.dumps({
                        "head": sha, "run_id": 42, "disposition": "followups",
                        "justification": "Minor edge case acceptable for v1",
                        "findings": [self.finding("follow-up")],
                    }))
                    self.gh.issue_by_marker = mock.Mock(return_value=None)
                    self.gh.create_issue = mock.Mock(return_value="https://github.com/x/y/issues/101")
                    merge, fix, _ = self.gate()
                    if severity == "blocking":
                        merge.assert_not_called()
                        fix.assert_called_once()
                    else:
                        merge.assert_called_once()
                        fix.assert_not_called()

    def test_design_result_followups_accepts_incidental_prose_mentions(self):
        # Ship layer only: this writes the design KV directly. finalize._design_payload
        # rejects such wording before a record is ever persisted.
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        for idx, keyword in enumerate(("security", "Done-when", "data loss"), 1):
            with self.subTest(keyword=keyword):
                self.led.set_kv("reviewresults:x#5", None)
                sha = f"head-incidental-{idx}"
                findings = [{
                    "severity": "follow-up", "category": "behavior",
                    "location": "a.py:10",
                    "scenario": f"Found nonblocking behavior issue mentioning {keyword} incidentally",
                    "consequence": f"Incidental mention of {keyword} in consequence"
                }]
                self.complete_head(sha, [{
                    **self.finding("blocking"),
                    "location": "c.py:30",
                    "scenario": f"Review prose incidentally mentioning {keyword}",
                }], idx)
                self.led.set_kv(f"design:x#5:88:{sha}", json.dumps({
                    "head": sha, "run_id": 40 + idx, "disposition": "followups",
                    "justification": f"Acceptable justification mentioning {keyword} incidentally",
                    "findings": findings
                }))
                self.gh.issue_by_marker = mock.Mock(return_value=None)
                self.gh.create_issue = mock.Mock(return_value=f"https://github.com/x/y/issues/10{idx}")
                merge, fix, _ = self.gate()
                merge.assert_called_once()
                fix.assert_not_called()
                self.gh.create_issue.assert_called_once()
                self.assertTrue(any(f"issues/10{idx}" in c for c in self.gh.comments))

    def legacy_prose_case(self, prose, sha):
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        self.led.set_kv("reviewresults:x#5", None)
        findings = [{
            "severity": "follow-up", "category": "behavior",
            "location": "a.py:10", "scenario": "Minor", "consequence": "None"
        }]
        self.complete_head(sha, [{**self.finding("blocking"), "location": "c.py:30"}], 3)
        info = json.loads(self.led.get_kv("review:x#5"))
        info["findings"] = prose
        info["classified"] = []
        self.led.set_kv("review:x#5", json.dumps(info))
        self.led.set_kv(f"design:x#5:88:{sha}", json.dumps({
            "head": sha, "run_id": 99, "disposition": "followups",
            "justification": "Acceptable",
            "findings": findings
        }))
        self.gh.issue_by_marker = mock.Mock(return_value=None)
        self.gh.create_issue = mock.Mock(return_value="https://github.com/x/y/issues/200")
        return self.gate()

    def test_design_result_followups_refuses_legacy_protected_prose(self):
        for prose in ("[blocking/security] Something bad",
                      "[blocking/data-loss] Rows vanish",
                      "[blocking/credentials] Key in log",
                      "[blocking/secret] Key in log",
                      "[blocking/spec](Done when: must verify)",
                      "[blocking/behavior] ok | [blocking/security] bad"):
            with self.subTest(prose=prose):
                merge, fix, _ = self.legacy_prose_case(prose, "head-legacy-marker")
                merge.assert_not_called()
                fix.assert_called_once()

    def test_design_result_followups_merges_legacy_nonprotected_prose(self):
        merge, fix, _ = self.legacy_prose_case(
            "[blocking/behavior] Minor edge case | [follow-up/security] note", "head-legacy-ok")
        merge.assert_called_once()
        fix.assert_not_called()

    def test_design_followups_refuses_credential_finding(self):
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        for label, category, classified in (
                ("structured", "credential", None),
                ("structured-secret", "secret", None),
                ("reviewer-security", "behavior", "security")):
            with self.subTest(case=label):
                self.led.set_kv("reviewresults:x#5", None)
                sha = f"head-cred-{label}"
                design_findings = [{**self.finding("follow-up"), "category": category}]
                review_findings = [{**self.finding("blocking"), "location": "c.py:30"}]
                if classified:
                    review_findings = [{**review_findings[0], "category": classified}]
                self.complete_head(sha, review_findings, 3)
                info = json.loads(self.led.get_kv("review:x#5"))
                info["findings"] = "Review requires a fix."
                self.led.set_kv("review:x#5", json.dumps(info))
                self.led.set_kv(f"design:x#5:88:{sha}", json.dumps({
                    "head": sha, "run_id": 42, "disposition": "followups",
                    "justification": "Acceptable", "findings": design_findings}))
                merge, fix, _ = self.gate()
                merge.assert_not_called()
                fix.assert_called_once()

    def test_is_protected_blocker_covers_credentials(self):
        for value in ("credential", "credentials", "secret", "Credentials"):
            self.assertTrue(ship._is_protected_blocker({"category": value}))
            self.assertTrue(ship._is_protected_blocker({"severity": value}))
        self.assertFalse(ship._is_protected_blocker({"category": "behavior"}))

    def design_window(self, pr=88, prefix="head"):
        """Three drifting blocking heads on `pr`, ready for a design pass."""
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        later = iso(NOW + timedelta(hours=2))
        for name in ("claude-opus", "claude-sonnet"):
            self.led.record_usage(name, "5h", 10, later)
            self.led.record_usage(name, "weekly", 10, later)
        for number, name in enumerate("abc", 1):
            self.complete_head(f"{prefix}-{number}",
                               [{**self.finding("blocking"), "location": f"{name}.py:{number}0"}],
                               number + (10 if pr != 88 else 0), pr=pr)
            result = self.gate_pr(pr)
        self.assertIsNotNone(self.led.get_kv(f"reviewdrift:x#5:{pr}"))
        return result

    def gate_pr(self, pr=88):
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "_merge_queued") as merge, \
                mock.patch.object(ship, "_review_triggered_fix") as fix, \
                mock.patch.object(ship, "_start_review_run") as review_start, \
                mock.patch.object(ship, "start", return_value=True) as start:
            ship._review_gate(self.ctx, "x", self.item(), pr, self.gh.pr_view(pr))
        starts = [c for c in start.call_args_list if len(c.args) > 3 and c.args[3] == "design"]
        return merge, fix, review_start, starts

    def reopen_ledger(self, name):
        path = os.path.join(self.tmp, name)
        connection = sqlite3.connect(path)
        try:
            self.led.con.backup(connection)
        finally:
            connection.close()
        self.led = Ledger(path, clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)

    def test_design_records_survive_persisted_ledger_reopen(self):
        self.assertEqual(len(self.design_window()[3]), 1)  # control: design would start
        run = self.led.create_run(project="x", number=5, role="design", platform="agy-gemini",
                                  status="running", epoch=1)
        self.reopen_ledger("design-active.db")
        self.assertEqual(self.gate_pr()[3], [])
        self.led.update_run(run, status="ended", outcome="DESIGNED")
        self.led.set_kv("design:x#5:88:head-3", json.dumps({"disposition": "fix", "consumed": True}))
        self.reopen_ledger("design-consumed.db")
        self.assertIsNotNone(self.led.get_kv("reviewdrift:x#5:88"))
        self.assertEqual(self.gate_pr()[3], [])
        self.assertTrue(json.loads(self.led.get_kv("design:x#5:88:head-3"))["consumed"])

    def test_new_pr_after_design_starts_fresh_design_window(self):
        self.design_window()
        record = json.dumps({"head": "head-3", "disposition": "fix", "consumed": False,
                             "plan": {"summary": "s", "files": ["a"], "steps": ["b"], "tests": "t"}})
        self.led.set_kv("design:x#5:88:head-3", record)
        self.led.upsert_item("x", 5, pr=89)
        self.assertEqual(self.gate_pr(89)[3], [])
        self.assertEqual(self.led.get_kv("design:x#5:88:head-3"), record)
        self.assertIsNone(self.led.get_kv("design-consumed:x#5:88:head-3"))
        self.assertIsNone(self.led.get_kv("reviewdrift:x#5:89"))
        self.assertIsNone(self.led.get_kv("design:x#5:89:head-3"))
        self.assertEqual(len(self.design_window(89, prefix="pr89")[3]), 1)
        self.assertEqual(self.led.get_kv("design:x#5:88:head-3"), record)

    def test_design_dedup_is_scoped_to_reviewed_head(self):
        self.led.create_run(project="x", number=5, role="design", platform="agy-gemini",
                            status="ended", outcome="DESIGNED", epoch=1,
                            base_ref="head-1", ended_at=iso(NOW))

        # A completed design on an earlier head must not suppress the current head.
        self.assertEqual(len(self.design_window()[3]), 1)

        # The same completed design head remains deduplicated.
        self.led.q("DELETE FROM runs WHERE project='x' AND number=5 AND role='design'")
        self.led.create_run(project="x", number=5, role="design", platform="agy-gemini",
                            status="ended", outcome="DESIGNED", epoch=1,
                            base_ref="head-3", ended_at=iso(NOW))
        self.assertEqual(len(self.gate_pr()[3]), 0)

    def test_manual_reship_does_not_restart_consumed_design(self):
        self.assertEqual(len(self.design_window()[3]), 1)  # control: design would start
        self.led.set_kv("design:x#5:88:head-3", json.dumps({"disposition": "fix", "consumed": True}))
        args = SimpleNamespace(item=("x", 5), pr=88, branch=None, holder="test", summary=None)
        with mock.patch.object(cli, "project_client", return_value=self.gh):
            self.assertEqual(cli.cmd_ship(args, self.cfg, self.led), 0)
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.assertEqual(self.gate_pr()[3], [])
        self.assertEqual(self.gate_pr()[3], [])
        self.assertTrue(json.loads(self.led.get_kv("design:x#5:88:head-3"))["consumed"])

    def followups_record(self, sha="head-3"):
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        self.complete_head(sha, [{**self.finding("blocking"), "location": "c.py:30"}], 3)
        self.led.set_kv(f"design:x#5:88:{sha}", json.dumps({
            "head": sha, "run_id": 42, "disposition": "followups",
            "justification": "Minor edge case acceptable for v1",
            "findings": [self.finding("follow-up")]}))

    def test_design_followups_intake_failure_blocks_merge_and_retries(self):
        self.followups_record()
        self.gh.issue_by_marker = mock.Mock(return_value=None)
        self.gh.create_issue = mock.Mock(side_effect=gh_module.GHError("offline"))
        merge, fix, _ = self.gate()
        merge.assert_not_called()
        fix.assert_not_called()
        self.gh.create_issue.side_effect = None
        self.gh.create_issue.return_value = "https://github.com/x/y/issues/101"
        merge, fix, _ = self.gate()
        merge.assert_called_once()
        fix.assert_not_called()
        self.assertEqual(self.gh.create_issue.call_count, 2)

    def test_owner_approved_followups_behind_base_need_a_review_of_the_new_head(self):
        """A failed review the owner let through reaches the merge step without
        a pass. Updating its branch must not carry that approval to the new head."""
        self.complete_head("head-1", [self.finding("blocking")], 1)
        self.led.set_kv("owner-followups:x#5", "88")
        self.gh.issue_by_marker = mock.Mock(return_value=None)
        self.gh.create_issue = mock.Mock(return_value="https://github.com/x/y/issues/101")

        def update(path, branch, base, head, authorize, *, before_push):
            self.assertTrue(authorize())
            before_push("updated", True)
            self.gh.head_sha = "updated"
            return "updated", True
        with mock.patch.object(self.gh, "base_in_head", return_value=False), \
                mock.patch.object(self.gh, "update_reviewed_branch", create=True,
                                  side_effect=update) as updated, \
                mock.patch.object(ship, "_review_triggered_fix") as fix, \
                mock.patch.object(ship, "_start_review_run") as review:
            ShipTests.ship(self)
            updated.assert_called_once()
            review.assert_not_called()
            self.assertEqual((self.item()["state"], self.item()["pr"]), ("verifying", 88))
            self.assertFalse(self.led.get_kv("reviewed-pr:x#5"))
            with mock.patch.object(self.gh, "base_in_head", return_value=True):
                ShipTests.ship(self)
        review.assert_called_once()
        self.assertEqual(review.call_args.args[-1], "updated")
        fix.assert_not_called()
        self.assertEqual(self.gh.merged, [])

    def test_design_followups_merge_runs_real_merge_guards(self):
        self.followups_record()
        self.gh.issue_by_marker = mock.Mock(return_value=None)
        self.gh.create_issue = mock.Mock(return_value="https://github.com/x/y/issues/101")
        self.gh.head_sha = "head-3"

        def real_gate(view_head=None):
            view = self.gh.pr_view(88)
            if view_head:
                view["headRefOid"] = view_head
            with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                    mock.patch.object(ship, "_review_triggered_fix") as fix, \
                    mock.patch.object(ship, "_start_review_run"), \
                    mock.patch.object(ship, "_update_reviewed_pr", return_value=True), \
                    mock.patch.object(ship, "_ship_lease", return_value=True), \
                    mock.patch.object(ship, "_ci_pending") as pending, \
                    mock.patch.object(ship, "_rebuild_on_base"):
                ship._review_gate(self.ctx, "x", self.item(), 88, view)
            return fix, pending

        with mock.patch.object(self.gh, "base_in_head", return_value=False):
            fix, _ = real_gate()
        self.assertEqual(self.gh.merged, [])
        fix.assert_not_called()
        fix, pending = real_gate(view_head="stale-head")
        self.assertEqual(self.gh.merged, [])
        fix.assert_not_called()
        real_gate()
        self.assertEqual(self.gh.merged, [88])

    def test_overlapping_findings_reset_drift_and_missing_locations_inconclusive(self):
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        self.complete_head("head-1", [{**self.finding("blocking"), "location": "a.py:10"}], 1)
        self.gate()
        self.complete_head("head-2", [{**self.finding("blocking"), "location": "b.py:20"}], 2)
        self.gate()
        self.complete_head("head-3", [{**self.finding("blocking"), "location": "c.py:30"}], 3)
        self.gate()
        self.assertIsNotNone(self.led.get_kv("reviewdrift:x#5:88"))
        # Overlapping finding resets drift
        self.complete_head("head-4", [{**self.finding("blocking"), "location": "b.py:20"}], 4)
        merge, fix, _ = self.gate()
        self.assertIsNone(self.led.get_kv("reviewdrift:x#5:88"))
        fix.assert_called_once()
        # Location-less finding is inconclusive
        self.complete_head("head-5", [{**self.finding("blocking"), "location": "unknown"}], 5)
        merge, fix, _ = self.gate()
        self.assertIsNone(self.led.get_kv("reviewdrift:x#5:88"))
        fix.assert_called_once()

    def test_new_pr_starts_fresh_convergence_window(self):
        self.complete_head("head-1", [{**self.finding("blocking"), "location": "a.py:10"}], 1)
        self.complete_head("head-2", [{**self.finding("blocking"), "location": "b.py:20"}], 2)
        self.complete_head("head-3", [{**self.finding("blocking"), "location": "c.py:30"}], 3)
        self.gate()
        self.assertIsNotNone(self.led.get_kv("reviewdrift:x#5:88"))
        # Switch to PR 89
        self.led.upsert_item("x", 5, pr=89)
        self.assertIsNone(self.led.get_kv("reviewdrift:x#5:89"))
        self.assertIsNone(self.led.get_kv("design:x#5:89:head-3"))
        from mahler import review
        self.assertEqual(review.window(self.led, "x", 5, 89), [])

    def test_stale_head_does_not_start_design(self):
        self.cfg["projects"]["x"]["review_green_rounds"] = 2
        self.complete_head("head-1", [{**self.finding("blocking"), "location": "a.py:10"}], 1)
        self.gate()
        self.complete_head("head-2", [{**self.finding("blocking"), "location": "b.py:20"}], 2)
        self.gate()
        self.complete_head("head-3", [{**self.finding("blocking"), "location": "c.py:30"}], 3)
        self.gate()
        # Now PR head moves to new-head while review was on head-3
        self.gh.head_sha = "new-head"
        merge, fix, start = self.gate()
        merge.assert_not_called()
        fix.assert_not_called()
        start.assert_called_once()


class ShipCapacityTests(unittest.TestCase):
    """Fix and review waits in the shipping pass feed the capacity history (mahler#734)."""

    def setUp(self):
        ShipTests.setUp(self)

    item = ShipTests.item
    ship = ShipTests.ship

    def rows(self):
        self.ctx.capacity.flush()
        return {(r["role"]): dict(r) for r in self.led.capacity_intervals()}

    def test_ci_fix_wait_is_recorded_each_tick_as_one_interval(self):
        self.led.upsert_item("x", 5, pr=88, labels='["size:l"]')
        self.gh.rollup = [{"state": "FAILURE"}]
        now = [NOW]
        self.led.now = lambda: now[0]
        with mock.patch.object(platforms, "available", return_value=False):
            self.ship()
            self.ctx.capacity.flush()
            for _ in range(3):
                now[0] += timedelta(seconds=60)
                self.ship()
                self.ctx.capacity.flush()
        (row,) = [dict(r) for r in self.led.capacity_intervals()]
        self.assertEqual((row["role"], row["required_tier"]), ("fix", 0))
        self.assertEqual((row["size"], row["effective_size"]), ("l", "m"))
        self.assertEqual(json.loads(row["blockers"]), ["shipping_wait"])
        self.assertEqual(row["last_seen"], iso(NOW + timedelta(seconds=180)))
        self.assertEqual(json.loads(row["platforms"])["agy-claude"]["reasons"], ["unavailable"])

    def test_review_triggered_fix_wait_is_recorded(self):
        self.led.upsert_item("x", 5, pr=88, labels='["size:l"]')
        self.led.set_kv("review:x#5", json.dumps({"sha": "abc123", "verdict": "fail", "pr": 88}))
        with mock.patch("mahler.router.pick_for_project", return_value=(None, ["x: soft"])):
            self.ship()
        row = self.rows()["fix"]
        self.assertEqual((row["size"], row["effective_size"]), ("l", "m"))
        self.assertEqual(json.loads(row["blockers"]), ["shipping_wait"])

    def test_review_wait_is_recorded_and_retry_delay_stays_observable(self):
        self.cfg["routing"]["review"] = ["agy-claude"]
        self.led.upsert_item("x", 5, pr=88, labels='["size:m"]')
        self.led.record_usage("agy-claude", "hold", 100, iso(NOW + timedelta(hours=30)))
        with mock.patch("mahler.router.pick_for_project") as pick:
            self.ship()
            pick.assert_not_called()              # observation never forces a retry
        row = self.rows()["review"]
        self.assertEqual(json.loads(row["platforms"])["agy-claude"]["reasons"], ["hold"])

    def test_launch_after_a_wait_closes_the_interval(self):
        self.led.upsert_item("x", 5, pr=88, labels='["size:m"]')
        self.gh.rollup = [{"state": "FAILURE"}]
        with mock.patch.object(platforms, "available", return_value=False):
            self.ship()
        self.ctx.capacity.flush()
        self.ctx.capacity.launched("x", 5, "fix", 41, "agy-claude")
        self.ctx.capacity.flush()
        (row,) = [dict(r) for r in self.led.capacity_intervals()]
        self.assertEqual((row["open"], row["launch_run_id"]), (0, 41))

    def test_ci_fix_wait_when_global_slots_full_preserves_escalated_metadata_through_launch(self):
        self.cfg["concurrency"]["total"] = 1
        self.led.create_run(project="y", number=99, role="build", platform="claude", epoch=1)
        self.led.upsert_item("x", 5, pr=88, labels='["size:s"]', esc_tier=2)
        self.gh.rollup = [{"state": "FAILURE"}]
        self.ship()
        row = self.rows()["fix"]
        self.assertEqual((row["size"], row["effective_size"], row["required_tier"]),
                         ("s", "m", 2))
        self.assertEqual(json.loads(row["blockers"]), ["shipping_wait"])

        self.ctx.capacity.launched("x", 5, "fix", 55, "claude")
        self.ctx.capacity.flush()
        row = self.rows()["fix"]
        self.assertEqual((row["open"], row["end_reason"], row["launch_run_id"]),
                         (0, "launched", 55))
        self.assertEqual((row["size"], row["effective_size"], row["required_tier"]),
                         ("s", "m", 2))

    def test_review_triggered_fix_wait_when_global_slots_full_preserves_escalated_metadata(self):
        self.cfg["concurrency"]["total"] = 1
        self.led.create_run(project="y", number=99, role="build", platform="claude", epoch=1)
        self.led.upsert_item("x", 5, pr=88, labels='["size:s"]', esc_tier=2)
        self.led.set_kv("reviewed-pr:x#5", "88")
        self.led.set_kv("review:x#5", json.dumps({"sha": "abc123", "verdict": "fail", "pr": 88}))
        self.ship()
        row = self.rows()["fix"]
        self.assertEqual((row["size"], row["effective_size"], row["required_tier"]),
                         ("s", "m", 2))
        self.assertEqual(json.loads(row["blockers"]), ["shipping_wait"])

        self.ctx.capacity.launched("x", 5, "fix", 56, "claude")
        self.ctx.capacity.flush()
        row = self.rows()["fix"]
        self.assertEqual((row["open"], row["end_reason"], row["launch_run_id"]),
                         (0, "launched", 56))
        self.assertEqual((row["size"], row["effective_size"], row["required_tier"]),
                         ("s", "m", 2))

    def test_history_write_failure_does_not_stop_shipping(self):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [{"state": "SUCCESS"}]
        with mock.patch.object(Ledger, "capacity_record", side_effect=OSError("disk")), \
             mock.patch.object(ship, "_observe_wait", side_effect=RuntimeError("diag")):
            self.ship()
            self.ctx.capacity.flush()
        self.assertTrue(any("capacity history" in l for l in self.ctx.lines))

    def test_diagnosis_failure_does_not_change_the_wait(self):
        self.led.upsert_item("x", 5, pr=88, labels='["size:m"]')
        self.gh.rollup = [{"state": "FAILURE"}]
        with mock.patch.object(platforms, "available", return_value=False), \
             mock.patch.object(ship.router, "diagnose", side_effect=RuntimeError("boom")):
            self.ship()
        self.assertEqual(self.item()["state"], "verifying")
        self.assertTrue(self.led.get_kv("reviewfix-status:x#5"))
        self.assertTrue(any("capacity diagnosis failed" in l for l in self.ctx.lines))

    def test_dry_run_records_nothing(self):
        self.led.upsert_item("x", 5, pr=88, labels='["size:m"]')
        self.gh.rollup = [{"state": "FAILURE"}]
        self.ctx.dry_run = True
        with mock.patch.object(platforms, "available", return_value=False):
            self.ship()
        self.assertEqual(self.rows(), {})


class TrailingPassTests(unittest.TestCase):
    """The per-project passes after shipping, through the real `ship()` (mahler#2587)."""

    PASSES = (("_dependency_prs", "dependency-PR pass"),
              ("_close_superseded_bot_prs", "superseded bot-PR closure"),
              ("_unowned_prs", "unowned-PR check"))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(mock.patch.object(config, "RUNS_DIR", tmp.name))
        self.enterContext(mock.patch.object(platforms, "available", return_value=True))
        self.cfg = copy.deepcopy(config.DEFAULTS)
        for name in ("x", "y"):
            self.cfg["projects"][name] = {"path": tmp.name, "repo": f"o/{name}"}
        self.now = NOW
        self.led = Ledger(":memory:", clock=lambda: self.now)
        self.addCleanup(self.led.close)
        for name in ("agy-claude", "agy-gemini", "claude"):
            self.led.record_usage(name, "5h", 10, iso(NOW + timedelta(hours=2)))
            self.led.record_usage(name, "weekly", 10, iso(NOW + timedelta(hours=2)))
        self.ghs = {"x": FakeGH(), "y": FakeGH()}
        self.projects = [{"name": "x"}, {"name": "y"}]

    def add_bot_pr(self, project, n=10):
        gh = self.ghs[project]
        view = dict(number=n, title="Update package",
                    body="Bumps [package](https://example.com/package) from 1.2.3 to 1.2.4.",
                    url=f"https://github.com/o/{project}/pull/{n}",
                    author={"login": "dependabot[bot]"}, isCrossRepository=False,
                    isDraft=False, state="OPEN", headRefName="dependabot/npm/package",
                    headRefOid="b" * 40, baseRefName="main", mergeable="MERGEABLE",
                    mergeStateStatus="CLEAN", statusCheckRollup=[{"state": "SUCCESS"}],
                    files=[{"path": "package-lock.json"}], createdAt=iso(NOW))
        gh.prs = [view]
        gh.dependency_pr_view = lambda number: dict(view)
        ordinary_merge = gh.pr_merge

        def merge(number, head):
            if number != n:
                return ordinary_merge(number, head)
            gh.merged.append(number)
            view.update(state="MERGED", mergedAt=iso(self.now))
        gh.pr_merge = merge

    def tick(self, projects=None, dry_run=False):
        ctx = scheduler.Ctx(self.cfg, self.led, dry_run=dry_run)
        with mock.patch.object(ctx, "gh", side_effect=self.ghs.__getitem__), \
                mock.patch.object(ctx, "ping"):
            ship.ship(ctx, projects or self.projects)
        return ctx

    def failures(self, project=None, name=None):
        found = [(r["project"], json.loads(r["detail"])) for r in self.led.q(
            "SELECT * FROM events WHERE kind='pass_failed' ORDER BY id")]
        return [d for p, d in found
                if project in (None, p) and name in (None, d["pass"])]

    def test_fresh_context_with_nothing_verifying_processes_a_bot_pr(self):
        self.add_bot_pr("y")
        ctx = self.tick()
        self.assertEqual(self.ghs["y"].merged, [10])
        self.assertNotIn("pass failed", " ".join(ctx.lines))

    def test_ordinary_merge_gates_only_its_own_projects_adoption(self):
        self.led.upsert_item("x", 5, state="verifying", title="Wired the exporter",
                             branch="mahler/5-wired-the-exporter",
                             summary="wired the exporter", sorted_at=iso(NOW), pr=88)
        self.add_bot_pr("x")
        self.add_bot_pr("y")
        ctx = self.tick()
        self.assertEqual(self.led.item("x", 5)["state"], "shipped")
        self.assertEqual(self.ghs["x"].merged, [88])
        self.assertEqual(self.ghs["y"].merged, [10])
        self.assertNotIn("pass failed", " ".join(ctx.lines))

    def test_dependency_merge_does_not_gate_the_next_project(self):
        self.add_bot_pr("x")
        self.add_bot_pr("y")
        self.tick()
        self.assertEqual(self.ghs["x"].merged, [10])
        self.assertEqual(self.ghs["y"].merged, [10])

    def test_repeating_failure_is_reported_with_a_cooldown_and_reset(self):
        for function, name in self.PASSES:
            with self.subTest(name):
                self.led.con.execute("DELETE FROM events")
                self.led.con.execute("DELETE FROM kv WHERE key LIKE 'pass-streak:%'")
                self.now = NOW
                with mock.patch.object(ship, function, side_effect=RuntimeError("boom")):
                    for _ in range(2):
                        self.tick([{"name": "x"}])
                    self.assertEqual(self.failures(), [])
                    ctx = self.tick([{"name": "x"}])
                    self.assertIn(f"x: {name} failed", " ".join(ctx.lines))
                    self.assertEqual(self.failures("x"),
                                     [{"pass": name, "streak": 3, "error": "boom"}])
                    self.now += timedelta(hours=6, seconds=-1)
                    self.tick([{"name": "x"}])
                    self.assertEqual(len(self.failures()), 1)
                    self.now += timedelta(seconds=1)
                    self.tick([{"name": "x"}])
                    self.assertEqual([d["streak"] for d in self.failures()], [3, 5])
                with mock.patch.object(ship, function, return_value=None):
                    self.tick([{"name": "x"}])
                with mock.patch.object(ship, function, side_effect=RuntimeError("again")):
                    for _ in range(2):
                        self.tick([{"name": "x"}])
                    self.assertEqual(len(self.failures()), 2)
                    self.tick([{"name": "x"}])
                    self.assertEqual(self.failures()[-1]["streak"], 3)

    def test_streaks_are_counted_per_project_and_pass(self):
        def fail_x(ctx, project):
            if project == "x":
                raise RuntimeError("boom")
        with mock.patch.object(ship, "_dependency_prs", side_effect=fail_x), \
                mock.patch.object(ship, "_close_superseded_bot_prs", side_effect=fail_x):
            for _ in range(3):
                self.tick()
        self.assertEqual(sorted(d["pass"] for d in self.failures("x")),
                         ["dependency-PR pass", "superseded bot-PR closure"])
        self.assertEqual(self.failures("y"), [])

    def test_throttled_ticks_do_not_hide_a_failing_unowned_scan(self):
        self.cfg["projects"]["x"]["dependency_prs"] = False
        with mock.patch.object(self.ghs["x"], "open_prs",
                               side_effect=gh_module.GHError("down")) as scan:
            for minutes in (0, 5, 15, 20, 29):
                self.now = NOW + timedelta(minutes=minutes)
                self.tick([{"name": "x"}])
            self.assertEqual(scan.call_count, 2)
            self.assertEqual(self.failures(), [])
            self.now = NOW + timedelta(minutes=30)
            self.tick([{"name": "x"}])
        self.assertEqual(self.failures(),
                         [{"pass": "unowned-PR check", "streak": 3, "error": "down"}])

    def test_skips_and_backoff_neither_count_nor_reset(self):
        for function, name in self.PASSES:
            with self.subTest(name):
                key = f"pass-streak:x:{name}"
                with mock.patch.object(ship, function, side_effect=RuntimeError("boom")):
                    for _ in range(2):
                        self.tick([{"name": "x"}])
                before = self.led.get_kv(key)
                self.assertIsNotNone(before)
                with mock.patch.object(ship, function, side_effect=gh_module.GHRateLimit()):
                    ctx = self.tick([{"name": "x"}])
                self.assertIn("GitHub API backoff", " ".join(ctx.lines))
                with mock.patch.object(ship, function, side_effect=RuntimeError("dry")):
                    self.tick([{"name": "x"}], dry_run=True)
                self.assertEqual(self.led.get_kv(key), before)
                # The real pass reports its own skips: dry run, disabled, throttled.
                self.cfg["projects"]["x"]["dependency_prs"] = False
                self.led.set_kv("unowned-scan:x", iso(self.now))
                if function != "_close_superseded_bot_prs":
                    self.tick([{"name": "x"}])
                    self.assertEqual(self.led.get_kv(key), before)
                ctx = scheduler.Ctx(self.cfg, self.led, dry_run=True)
                self.assertIs(getattr(ship, function)(ctx, "x"), False)
        self.assertEqual(self.failures(), [])

    def test_dependency_metadata_rate_limits_preserve_failure_streak(self):
        self.add_bot_pr("x")
        key = "pass-streak:x:dependency-PR pass"
        gh = self.ghs["x"]
        for operation in ("dependency_pr_view", "required_status_checks"):
            with self.subTest(operation=operation):
                self.led.set_kv(key, None)
                with mock.patch.object(gh, "open_prs", side_effect=gh_module.GHError("down")):
                    self.tick([{"name": "x"}])
                    self.tick([{"name": "x"}])
                before = self.led.get_kv(key)
                self.assertEqual(json.loads(before)["streak"], 2)
                with mock.patch.object(gh, operation, side_effect=gh_module.GHRateLimit(),
                                       create=True):
                    self.tick([{"name": "x"}])
                self.assertEqual(self.led.get_kv(key), before)
                with mock.patch.object(gh, "open_prs", side_effect=gh_module.GHError("down")):
                    self.tick([{"name": "x"}])
                self.assertEqual(self.failures("x", "dependency-PR pass")[-1]["streak"], 3)

    def test_dependency_reconciliation_rate_limit_preserves_failure_streak(self):
        self.add_bot_pr("x")
        key = "pass-streak:x:dependency-PR pass"
        self.led.set_kv(key, json.dumps({"streak": 2, "reported": None}))
        self.led.set_kv("dependency-rebase:x:10:sha", json.dumps({
            "pr": 10, "sha": "sha", "requested_at": iso(NOW)}))
        with mock.patch.object(self.ghs["x"], "dependency_pr_view",
                               side_effect=gh_module.GHRateLimit()):
            self.tick([{"name": "x"}])
        self.assertEqual(json.loads(self.led.get_kv(key))["streak"], 2)

    def test_superseded_closure_rate_limit_preserves_failure_streak(self):
        key = "pass-streak:x:superseded bot-PR closure"
        self.led.set_kv(key, json.dumps({"streak": 2, "reported": None}))
        self.led.set_kv("dependency-issue:x:10", "https://github.com/o/x/issues/20")
        self.led.upsert_item("x", 20, state="shipped", pr=88)
        with mock.patch.object(self.ghs["x"], "pr_merge_info",
                               side_effect=gh_module.GHRateLimit(), create=True):
            self.tick([{"name": "x"}])
        self.assertEqual(json.loads(self.led.get_kv(key))["streak"], 2)

    def test_unowned_adoption_rate_limit_preserves_failure_streak(self):
        key = "pass-streak:x:unowned-PR check"
        self.cfg["projects"]["x"]["dependency_prs"] = False
        self.led.set_kv(key, json.dumps({"streak": 2, "reported": None}))
        self.ghs["x"].prs = [{"number": 10, "headRefName": "feature",
                              "labels": [{"name": "mahler:ship"}]}]
        with mock.patch.object(ship, "_adopt_labelled_pr", side_effect=gh_module.GHRateLimit()):
            self.tick([{"name": "x"}])
        self.assertEqual(json.loads(self.led.get_kv(key))["streak"], 2)

    def test_dry_run_writes_no_bookkeeping(self):
        with mock.patch.object(ship, "_dependency_prs", side_effect=RuntimeError("boom")):
            for _ in range(4):
                self.tick(dry_run=True)
        self.assertEqual(self.led.q("SELECT * FROM kv WHERE key LIKE 'pass-streak:%'"), [])
        self.assertEqual(self.failures(), [])

    def test_bookkeeping_failure_does_not_stop_other_passes_or_projects(self):
        real = self.led.get_kv

        def get_kv(key, default=None):
            if key.startswith("pass-streak:"):
                raise sqlite3.OperationalError("locked")
            return real(key, default)
        self.add_bot_pr("y")
        with mock.patch.object(self.led, "get_kv", side_effect=get_kv), \
                mock.patch.object(ship, "_close_superseded_bot_prs") as superseded, \
                mock.patch.object(ship, "_unowned_prs") as unowned:
            ctx = self.tick()
        self.assertEqual(superseded.call_count, 2)
        self.assertEqual(unowned.call_count, 2)
        self.assertEqual(self.ghs["y"].merged, [10])
        self.assertIn("failure tracking failed", " ".join(ctx.lines))


class SupersededBotPRTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(':memory:', clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg['projects']['x'] = {'path': '/tmp', 'repo': 'x/y'}
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh = mock.Mock()
        self.gh.pr_merge_info.return_value = {'state': 'MERGED', 'mergedAt': '2026-01-01T00:00:00Z'}
        self.gh.dependency_pr_view.return_value = {'state': 'OPEN'}
        patcher = mock.patch.object(self.ctx, 'gh', return_value=self.gh)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.led.set_kv('dependency-issue:x:10', 'https://github.com/x/y/issues/20')

    def run_pass(self):
        ship._close_superseded_bot_prs(self.ctx, 'x')

    def test_no_close_before_shipped(self):
        self.led.upsert_item('x', 20, pr=30, state='verifying')
        self.run_pass()
        self.gh.pr_close.assert_not_called()

    def test_no_close_without_merge_evidence(self):
        self.led.upsert_item('x', 20, pr=30, state='shipped')
        self.gh.pr_merge_info.return_value = {'state': 'CLOSED', 'mergedAt': None}
        self.run_pass()
        self.gh.pr_close.assert_not_called()
        self.assertIsNone(self.led.get_kv('dependency-closed:x:10'))

    def test_untracked_bot_pr_is_not_closed(self):
        self.led.upsert_item('x', 21, pr=31, state='shipped')
        self.run_pass()
        self.gh.pr_close.assert_not_called()

    def test_closes_once_with_link_and_is_idempotent(self):
        self.led.upsert_item('x', 20, pr=30, state='shipped')
        self.run_pass()
        self.run_pass()
        self.gh.pr_close.assert_called_once()
        args = self.gh.pr_close.call_args.args
        self.assertEqual(args[0], 10)
        self.assertIn('#30', args[1])

    def test_already_closed_bot_pr_is_only_recorded(self):
        self.led.upsert_item('x', 20, pr=30, state='shipped')
        self.gh.dependency_pr_view.return_value = {'state': 'CLOSED'}
        self.run_pass()
        self.gh.pr_close.assert_not_called()
        self.assertTrue(self.led.get_kv('dependency-closed:x:10'))

    def test_failure_retries_next_pass(self):
        self.led.upsert_item('x', 20, pr=30, state='shipped')
        self.gh.pr_close.side_effect = [gh_module.GHError('boom'), None]
        self.run_pass()
        self.assertIsNone(self.led.get_kv('dependency-closed:x:10'))
        self.run_pass()
        self.assertEqual(self.gh.pr_close.call_count, 2)
        self.assertTrue(self.led.get_kv('dependency-closed:x:10'))


class DependencyPRTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = NOW
        self.led = Ledger(self.tmp.name + '/ledger.db', clock=lambda: self.now)
        self.addCleanup(lambda: self.led.close())
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg['projects']['x'] = {'path': self.tmp.name, 'repo': 'x/y'}
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.ctx.merge_requested = False
        self.gh = mock.Mock()
        self.views = {}
        self.gh.open_prs.side_effect = lambda: list(self.views.values())
        self.gh.dependency_pr_view.side_effect = lambda n: copy.deepcopy(self.views[n])
        self.gh.required_status_checks.return_value = set()
        self.gh.base_in_head.return_value = True
        self.gh.pr_merge.side_effect = self.merge
        self.gh.issue_by_marker.return_value = None
        self.gh.create_issue.return_value = 'https://github.com/x/y/issues/123'
        patcher = mock.patch.object(self.ctx, 'gh', return_value=self.gh)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.add(10)

    def add(self, n, before='1.2.3', after='1.2.4', bot='dependabot'):
        body = f'Bumps [package](https://example.com/package) from {before} to {after}.'
        if bot == 'renovate':
            kind = 'major' if before[0] != after[0] else 'minor' if before[2] != after[2] else 'patch'
            body = ('| Package | Type | Update | Change |\n|---|---|---|---|\n'
                    f'| package | dependencies | {kind} | `{before}` → `{after}` |\n')
        self.views[n] = dict(number=n, title='Update package', body=body,
            url=f'https://github.com/x/y/pull/{n}', author={'login': bot + '[bot]'},
            isCrossRepository=False, isDraft=False, state='OPEN', headRefName=bot + '/package',
            headRefOid=str(n).zfill(40), baseRefName='release', mergeable='MERGEABLE',
            statusCheckRollup=[{'state': 'SUCCESS'}], files=[{'path': 'package-lock.json'}])

    def merge(self, n, sha):
        self.assertEqual(self.views[n]['headRefOid'], sha)
        self.views[n].update(state='MERGED', mergedAt=iso(self.now))

    def run_pass(self):
        self.ctx.merge_requested = False
        ship._dependency_prs(self.ctx, 'x')

    def events(self):
        return self.led.q("SELECT * FROM events WHERE kind='dependency_adopted'")

    def reopen(self):
        self.led.close()
        self.led = Ledger(self.tmp.name + '/ledger.db', clock=lambda: self.now)
        self.ctx.led = self.led

    def requests(self):
        return [json.loads(r['value']) for r in self.led.q(
            "SELECT value FROM kv WHERE key LIKE 'dependency-rebase:x:%'")]

    def test_vet_gate_repairs_clone_and_failed_repair_stays_closed(self):
        from tests.test_runner import sh
        from pathlib import Path
        sh(self.tmp.name, "git", "init", "-q")
        cfg = Path(self.tmp.name) / ".git/config"
        sh(self.tmp.name, "git", "config", "example.preserve", "yes")
        sh(self.tmp.name, "git", "config", "core.worktree", self.tmp.name + "-missing/head")
        view = {"headRefOid": "abc", "baseRefName": "main"}
        def files(*args):
            sh(self.tmp.name, "git", "status", "--porcelain")
            return {}, {}
        self.gh.dependency_files.side_effect = files
        lock = cfg.with_name("config.lock")
        lock.write_text("held")
        detail, _ = ship._vet_gate(self.ctx, "x", {"number": 10}, 88, self.gh, view)
        self.assertIsNotNone(detail)
        self.gh.dependency_files.assert_not_called()
        self.assertFalse(self.led.get_kv('dependency-vetting-evidence:x#10:88:abc'))
        lock.unlink()
        self.assertEqual(ship._vet_gate(self.ctx, "x", {"number": 10}, 88, self.gh, view), (None, None))
        before = cfg.read_bytes()
        self.assertEqual(ship._vet_gate(self.ctx, "x", {"number": 10}, 88, self.gh, view), (None, None))
        self.assertEqual(cfg.read_bytes(), before)
        self.assertEqual(sh(self.tmp.name, "git", "config", "example.preserve"), "yes")
        self.assertEqual(len(self.led.q("SELECT * FROM events WHERE kind='clone_config_repaired'")), 1)

    def test_vet_gate_preserves_structured_transient_classification(self):
        self.gh.dependency_files.return_value = ({}, {})
        with mock.patch.object(ship.dependency_vetting, "changed_dependencies",
                               return_value=[object()]):
            for error, expected in (
                    (ship.dependency_vetting.TransientVettingError("unexpected transport failure"), True),
                    (ship.dependency_vetting.VettingError(
                        "registry/advisory lookup failed: invalid JSON response"), False)):
                with self.subTest(transient=expected), \
                        mock.patch.object(ship.dependency_vetting, "vet", side_effect=error):
                    detail, eligible_at = ship._vet_gate(
                        self.ctx, "x", {"number": 10}, 88, self.gh,
                        {"headRefOid": "abc", "baseRefName": "main"})

                self.assertIsNone(eligible_at)
                self.assertEqual(ship.dependency_vetting.is_transient_error(detail), expected)

    def test_rebase_transition_to_confirmed_adoption(self):
        self.gh.base_in_head.return_value = False
        self.run_pass()
        self.run_pass()
        self.gh.request_dependency_rebase.assert_called_once_with(10, 'dependabot')
        self.gh.pr_merge.assert_not_called()
        self.assertIsNone(self.led.get_kv('dependency-pending:x'))
        self.assertFalse(self.events())
        self.views[10].update(headRefOid='b' * 40, statusCheckRollup=[{'state': 'PENDING'}])
        self.run_pass()
        self.gh.pr_merge.assert_not_called()
        self.gh.base_in_head.return_value = True
        self.views[10]['statusCheckRollup'] = [{'state': 'SUCCESS'}]
        self.run_pass()
        self.run_pass()
        self.gh.pr_merge.assert_called_once_with(10, 'b' * 40)
        self.assertEqual(len(self.events()), 1)
        self.assertTrue(self.requests()[0]['resolved_at'])

    def test_rebase_once_per_head_across_restart_and_base_movement(self):
        for n, bot in ((10, 'dependabot'), (11, 'renovate')):
            self.add(n, bot=bot)
        self.gh.base_in_head.return_value = False
        self.run_pass()
        self.run_pass()
        self.run_pass()
        self.reopen()
        self.views[10]['baseRefName'] = 'other'
        self.run_pass()
        self.assertEqual(self.gh.request_dependency_rebase.call_args_list,
                         [mock.call(10, 'dependabot'), mock.call(11, 'renovate')])
        self.views[10]['headRefOid'] = 'b' * 40
        self.run_pass()
        self.assertEqual(self.gh.request_dependency_rebase.call_count, 3)

    def test_rebase_timeout_boundary_dedup_and_admission_holds(self):
        self.gh.base_in_head.return_value = False
        self.run_pass()
        self.led.upsert_item('x', 5, state='working')
        self.led.claim('x', 5, 'session', 'interactive', 120)
        self.cfg['projects']['x']['dependency_prs_daily_cap'] = 0
        with mock.patch.object(self.ctx, 'ping') as ping:
            self.now += timedelta(minutes=59, seconds=59)
            self.run_pass()
            ping.assert_not_called()
            self.now += timedelta(seconds=1)
            self.run_pass()
            ping.assert_called_once()
            self.assertIn(self.views[10]['url'], ping.call_args.args[1])
            self.assertIn(self.views[10]['headRefOid'], ping.call_args.args[1])
            self.run_pass()
            self.run_pass()
            self.reopen()
            self.run_pass()
            ping.assert_called_once()

    def test_stalled_rebase_recovery_path(self):
        self.gh.base_in_head.return_value = False
        self.gh.issue_by_marker.return_value = None
        self.run_pass()
        self.gh.request_dependency_rebase.reset_mock()
        with mock.patch.object(self.ctx, 'ping') as ping:
            self.now += timedelta(minutes=60)
            self.run_pass()  # first stall: alert + retry
            self.assertEqual(ping.call_count, 1)
            self.gh.request_dependency_rebase.assert_called_once_with(10, 'dependabot')
            self.now += timedelta(minutes=119)
            self.run_pass()  # still inside backoff
            self.gh.request_dependency_recreate.assert_not_called()
            self.now += timedelta(minutes=1)
            self.run_pass()  # second stall: recreate
            self.gh.request_dependency_recreate.assert_called_once_with(10)
            self.gh.create_issue.assert_not_called()
            self.now += timedelta(minutes=240)
            self.run_pass()  # third stall: visible fix item
            self.gh.create_issue.assert_called_once()
            self.assertEqual(ping.call_count, 2)
            self.now += timedelta(days=2)
            self.run_pass()
            self.gh.create_issue.assert_called_once()
            self.gh.request_dependency_recreate.assert_called_once()

    def test_stalled_renovate_rebase_alerts_once_without_recovery(self):
        self.add(10, bot='renovate')
        self.gh.base_in_head.return_value = False
        self.run_pass()
        self.gh.request_dependency_rebase.reset_mock()
        with mock.patch.object(self.ctx, 'ping') as ping:
            self.now += timedelta(minutes=60)
            self.run_pass()
            self.assertEqual(ping.call_count, 1)
            self.gh.request_dependency_rebase.assert_not_called()
            self.gh.request_dependency_recreate.assert_not_called()
            self.gh.create_issue.assert_not_called()

            self.now += timedelta(minutes=120)
            self.run_pass()
            self.now += timedelta(minutes=240)
            self.run_pass()

            self.assertEqual(ping.call_count, 1)
            self.gh.request_dependency_rebase.assert_not_called()
            self.gh.request_dependency_recreate.assert_not_called()
            self.gh.create_issue.assert_not_called()

    def test_stalled_rebase_recovers_when_head_moves_after_retry(self):
        self.gh.base_in_head.return_value = False
        self.run_pass()
        self.now += timedelta(minutes=60)
        self.run_pass()
        self.views[10]['headRefOid'] = 'c' * 40
        self.now += timedelta(hours=3)
        self.run_pass()
        self.gh.request_dependency_recreate.assert_not_called()
        self.gh.create_issue.assert_not_called()

    def test_green_clean_pr_ships_without_rebase(self):
        # A green, CLEAN Dependabot PR merges even though its head does not
        # contain the base tip; no rebase is requested (mahler#2144 review).
        self.gh.base_in_head.return_value = False
        self.views[10]['mergeStateStatus'] = 'CLEAN'
        self.run_pass()
        self.gh.pr_merge.assert_called_once_with(10, self.views[10]['headRefOid'])
        self.gh.request_dependency_rebase.assert_not_called()
        self.assertEqual(self.views[10]['state'], 'MERGED')

    def test_behind_pr_still_requests_rebase_not_merge(self):
        self.gh.base_in_head.return_value = False
        self.views[10]['mergeStateStatus'] = 'BEHIND'
        self.run_pass()
        self.gh.pr_merge.assert_not_called()
        self.gh.request_dependency_rebase.assert_called_once_with(10, 'dependabot')

    def test_clean_pr_past_final_stall_merges_instead_of_escalating(self):
        self.gh.base_in_head.return_value = False
        self.run_pass()
        request = self.requests()[0]
        request.update(attempts=2, alerted_at=iso(self.now),
                       next_at=iso(self.now - timedelta(minutes=1)))
        self.led.set_kv(f"dependency-rebase:x:10:{request['sha']}", json.dumps(request))
        self.views[10]['mergeStateStatus'] = 'CLEAN'
        self.now += timedelta(minutes=5)
        self.run_pass()
        self.gh.create_issue.assert_not_called()
        self.gh.request_dependency_recreate.assert_not_called()
        self.gh.pr_merge.assert_called_once()
        self.assertEqual(self.views[10]['state'], 'MERGED')

    def test_stalled_escalation_retries_after_transient_create_failure(self):
        self.gh.base_in_head.return_value = False
        self.gh.issue_by_marker.return_value = None
        self.run_pass()
        self.now += timedelta(minutes=60)
        self.run_pass()  # first stall: alert + retry
        self.now += timedelta(minutes=120)
        self.run_pass()  # second stall: recreate
        self.gh.request_dependency_recreate.assert_called_once_with(10)
        self.now += timedelta(minutes=240)
        self.gh.create_issue.side_effect = [
            gh_module.GHError('transient GitHub failure'),
            'https://github.com/x/y/issues/124']
        self.run_pass()  # final stall: escalation attempt fails transiently
        self.assertEqual(self.gh.create_issue.call_count, 1)
        self.assertFalse(self.requests()[0].get('escalated_at'))
        self.run_pass()  # next tick retries instead of suppressing forever
        self.assertEqual(self.gh.create_issue.call_count, 2)
        self.assertTrue(self.requests()[0].get('escalated_at'))
        self.now += timedelta(days=2)
        self.run_pass()
        self.assertEqual(self.gh.create_issue.call_count, 2)

    def test_rebase_admission_and_timeout_during_each_hold(self):
        self.gh.base_in_head.return_value = False
        for hold in ('disabled', 'dry-run', 'cap', 'ordinary', 'capacity', 'merge'):
            with self.subTest(hold=hold):
                self.cfg['projects']['x'].update(dependency_prs=hold != 'disabled',
                                                dependency_prs_daily_cap=0 if hold == 'cap' else 3)
                self.ctx.dry_run = hold == 'dry-run'
                self.led.upsert_item('x', 5, state='verifying' if hold == 'ordinary' else 'ready')
                if hold == 'capacity':
                    self.led.claim('x', 5, 'session', 'interactive', 120)
                self.ctx.merge_requested = hold == 'merge'
                ship._dependency_prs(self.ctx, 'x')
                self.gh.request_dependency_rebase.assert_not_called()
                self.led.release('x', 5)
        self.ctx.merge_requested = False
        self.run_pass()
        self.now += timedelta(hours=1)
        for hold in ('cap', 'ordinary', 'merge'):
            with self.subTest(timeout_hold=hold), mock.patch.object(self.ctx, 'ping') as ping:
                request = self.requests()[0]
                request.pop('alerted_at', None)
                self.led.set_kv(f"dependency-rebase:x:10:{request['sha']}", json.dumps(request))
                self.cfg['projects']['x']['dependency_prs_daily_cap'] = 0 if hold == 'cap' else 3
                self.led.set_state('x', 5, 'verifying' if hold == 'ordinary' else 'ready')
                self.ctx.merge_requested = hold == 'merge'
                ship._dependency_prs(self.ctx, 'x')
                ping.assert_called_once()

    def test_rebase_resolution_suppresses_stale_alert(self):
        self.gh.base_in_head.return_value = False
        self.add(11)
        self.add(12)
        self.run_pass()
        self.views[10]['state'] = 'CLOSED'
        self.views[11]['state'] = 'MERGED'
        self.views[12].update(headRefOid='b' * 40, statusCheckRollup=[{'state': 'PENDING'}])
        self.now += timedelta(hours=1)
        with mock.patch.object(self.ctx, 'ping') as ping:
            self.run_pass()
            ping.assert_not_called()
        self.assertTrue(all(r.get('resolved_at') for r in self.requests()))

    def test_rebase_error_is_durable_and_does_not_block_other_pr(self):
        self.add(11)
        self.gh.base_in_head.side_effect = lambda path, base, sha: sha != '10'.zfill(40)
        def fail(n, bot):
            self.assertEqual(self.requests()[0]['outcome'], 'uncertain')
            raise gh_module.GHError('response lost')
        self.gh.request_dependency_rebase.side_effect = fail
        self.run_pass()
        self.gh.pr_merge.assert_called_once_with(11, '11'.zfill(40))
        self.reopen()
        self.run_pass()
        self.gh.request_dependency_rebase.assert_called_once()
        self.assertEqual(self.requests()[0]['error'], 'response lost')
        self.now += timedelta(hours=1)
        with mock.patch.object(self.ctx, 'ping') as ping:
            self.run_pass()
            self.assertIn('response lost', ping.call_args.args[1])
            self.run_pass()
            ping.assert_called_once()

    def test_rebase_reconciliation_api_and_notification_failures(self):
        self.gh.base_in_head.return_value = False
        self.run_pass()
        self.now += timedelta(hours=1)
        self.led.upsert_item('x', 5, state='verifying')
        with mock.patch.object(self.ctx, 'ping', side_effect=RuntimeError('offline')) as ping:
            self.gh.dependency_pr_view.side_effect = gh_module.GHError('unavailable')
            self.run_pass()
            ping.assert_not_called()
            self.gh.dependency_pr_view.side_effect = lambda n: copy.deepcopy(self.views[n])
            self.run_pass()
            self.reopen()
            self.run_pass()
            ping.assert_called_once()
        self.gh.request_dependency_rebase.assert_called_once()

    def test_interrupted_rebase_intent_is_not_retried(self):
        self.gh.base_in_head.return_value = False
        self.gh.request_dependency_rebase.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.run_pass()
        self.reopen()
        self.gh.request_dependency_rebase.side_effect = None
        self.run_pass()
        self.gh.request_dependency_rebase.assert_called_once()
        self.assertEqual(self.requests()[0]['outcome'], 'uncertain')

    def test_patch_minor_and_actions(self):
        for bot in ('dependabot', 'renovate'):
            for after in ('1.2.4', '1.3.0'):
                with self.subTest(bot=bot, after=after):
                    self.add(10, after=after, bot=bot)
                    self.assertEqual(ship._dependency_update(self.views[10])['classification'],
                                     'minor' if after == '1.3.0' else 'patch')
        self.run_pass()
        self.gh.base_in_head.assert_called_once_with(self.tmp.name, 'release', '10'.zfill(40))
        self.assertEqual(len(self.events()), 1)
        self.add(11)
        self.views[11].update(headRefName='dependabot/github_actions/actions/checkout-5',
                             body='Bumps [actions/checkout](https://example.com) from 4 to 5.',
                             files=[{'path': '.github/workflows/ci.yml'}])
        self.run_pass()
        self.assertEqual(json.loads(self.events()[-1]['detail'])['classification'], 'github-actions')
        self.add(13)
        self.views[13].update(headRefName='dependabot/github_actions/actions/setup-python-6',
                              body='Bumps [actions/setup-python](https://example.com) from 5 to 6.',
                              files=[{'path': '.github/workflows/ci.yml'}],
                              statusCheckRollup=[{'state': 'FAILURE'}])
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        self.assertIn('Fix failing GitHub Actions update', self.gh.create_issue.call_args.args[0])
        self.assertEqual(len(self.events()), 2)
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        self.add(12, bot='renovate')
        self.views[12]['body'] = self.views[12]['body'].replace('dependencies', 'action').replace('`1.2.3` → `1.2.4`', '`abc123` → `def456`')
        self.views[12]['files'] = [{'path': '.github/workflows/ci.yml'}]
        self.run_pass()
        self.assertEqual(len(self.events()), 3)

    def test_dependabot_body_without_blank_line_before_details(self):
        """Dependabot emits <details> immediately after Bumps without empty line."""
        body = (
            "Bumps [actions/checkout](https://github.com/actions/checkout) from 4 to 7.\n"
            "<details>\n"
            "<summary>Release notes</summary>\n"
            "</details>\n"
        )
        view = {
            "headRefName": "dependabot/github_actions/actions/checkout-7",
            "author": {"login": "dependabot[bot]"},
            "isCrossRepository": False,
            "body": body,
            "files": [{"path": ".github/workflows/ci.yml"}],
        }
        res = ship._dependency_update(view)
        self.assertEqual(res, {
            "classification": "github-actions",
            "dependencies": ["[actions/checkout](https://github.com/actions/checkout)"],
        })

        npm_body = (
            "Bumps [@vitejs/plugin-react](https://github.com/vitejs/vite-plugin-react) from 5.2.0 to 6.1.1.\n"
            "<details>\n"
            "<summary>Release notes</summary>\n"
            "</details>\n"
        )
        npm_view = {
            "headRefName": "dependabot/npm_and_yarn/vitejs/plugin-react-6.1.1",
            "author": {"login": "dependabot[bot]"},
            "isCrossRepository": False,
            "body": npm_body,
            "files": [{"path": "package.json"}, {"path": "package-lock.json"}],
        }
        res_npm = ship._dependency_update(npm_view)
        self.assertEqual(res_npm, {
            "classification": "major",
            "dependencies": ["[@vitejs/plugin-react](https://github.com/vitejs/vite-plugin-react)"],
        })

        patch_body = (
            "Bumps foo from 1.2.3 to 1.2.4.\n"
            "<details>\n"
            "<summary>Release notes</summary>\n"
            "</details>\n"
        )
        patch_view = {
            "headRefName": "dependabot/pip/foo-1.2.4",
            "author": {"login": "dependabot[bot]"},
            "isCrossRepository": False,
            "body": patch_body,
            "files": [{"path": "requirements.txt"}],
        }
        res_patch = ship._dependency_update(patch_view)
        self.assertEqual(res_patch, {
            "classification": "patch",
            "dependencies": ["foo"],
        })

        comment_body = (
            "<!-- comment -->\n"
            "Bumps foo from 1.2.3 to 1.3.0.\n"
            "<details>\n"
        )
        comment_view = {
            "headRefName": "dependabot/pip/foo-1.3.0",
            "author": {"login": "dependabot[bot]"},
            "isCrossRepository": False,
            "body": comment_body,
            "files": [{"path": "requirements.txt"}],
        }
        res_comment = ship._dependency_update(comment_view)
        self.assertEqual(res_comment, {
            "classification": "minor",
            "dependencies": ["foo"],
        })

    def test_each_bot_patch_and_minor_merge(self):
        self.cfg['projects']['x']['dependency_prs_daily_cap'] = 10
        n = 10
        for bot in ('dependabot', 'renovate'):
            for after in ('1.2.4', '1.3.0'):
                with self.subTest(bot=bot, after=after):
                    self.add(n, after=after, bot=bot)
                    self.run_pass()
                    self.assertEqual(self.views[n]['state'], 'MERGED')
                    n += 1
        self.assertEqual(len(self.events()), 4)

    def test_dependency_metadata_uses_account_environment(self):
        env = {"GH_CONFIG_DIR": "/test/work-account"}
        with mock.patch.object(gh_module, "_gh", return_value="{}") as call:
            gh_module.GH("work/repo", env=env).dependency_pr_view(10)
        self.assertEqual(call.call_args.kwargs['env'], env)
        self.assertEqual(call.call_args.args[:6], ('pr', 'view', '10', '-R', 'work/repo', '--json'))
        for field in ('author', 'files', 'body', 'headRefOid', 'baseRefName', 'isDraft'):
            self.assertIn(field, call.call_args.args[-1].split(','))

    def test_rejected_request_retries_after_timeout_with_fresh_gates(self):
        self.gh.pr_merge.side_effect = gh_module.GHError('rejected')
        self.run_pass()
        self.now += timedelta(minutes=61)
        self.gh.pr_merge.side_effect = self.merge
        self.gh.base_in_head.return_value = False
        self.run_pass()
        self.assertEqual(self.gh.pr_merge.call_count, 1)
        self.gh.base_in_head.return_value = True
        self.run_pass()
        self.assertEqual(self.gh.pr_merge.call_count, 2)
        self.assertEqual(len(self.events()), 1)

    def test_refusals(self):
        original = copy.deepcopy(self.views[10])
        for changes in ({'isDraft': True}, {'state': 'CLOSED'}, {'mergeable': 'CONFLICTING'},
                {'mergeable': 'UNKNOWN'}, {'statusCheckRollup': [{'state': 'FAILURE'}]},
                {'statusCheckRollup': [{'state': 'PENDING'}]}, {'statusCheckRollup': []},
                {'body': 'Bumps package to latest'}, {'body': 'Bumps package from 1 to 2.'},
                {'body': 'Bumps package from 1.2.3 to 1.3.0-beta.'},
                {'author': {'login': 'someone'}}, {'isCrossRepository': True}):
            with self.subTest(changes=changes):
                self.views[10] = {**original, **changes}
                self.run_pass()
                self.gh.pr_merge.assert_not_called()
                self.gh.request_dependency_rebase.assert_not_called()
        self.views[10] = original
        self.gh.base_in_head.return_value = None
        self.run_pass()
        self.gh.pr_merge.assert_not_called()
        self.gh.base_in_head.side_effect = gh_module.GHError('fetch failed')
        self.run_pass()
        self.gh.pr_merge.assert_not_called()
        self.gh.request_dependency_rebase.assert_not_called()

    def test_changed_exact_head_base_checks_and_metadata(self):
        original = self.views[10]
        for changes in ({'headRefOid': 'b' * 40}, {'baseRefName': 'other'},
                        {'isDraft': True}, {'body': 'unknown'},
                        {'statusCheckRollup': [{'state': 'PENDING'}]}):
            with self.subTest(changes=changes):
                self.gh.dependency_pr_view.side_effect = [original, {**original, **changes}]
                self.run_pass()
                self.gh.pr_merge.assert_not_called()
        self.gh.request_dependency_rebase.assert_not_called()

    def test_red_github_actions_pr_tracked_once_never_merged(self):
        self.add(11)
        self.views[11].update(headRefName='dependabot/github_actions/actions/checkout-5',
                              body='Bumps [actions/checkout](https://example.com) from 4 to 5.',
                              files=[{'path': '.github/workflows/ci.yml'}],
                              statusCheckRollup=[{'state': 'FAILURE'}])
        self.run_pass()
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        title, body, labels = self.gh.create_issue.call_args.args
        self.assertIn('/pull/11', body)
        self.assertIn('Fix the failing checks', body)
        self.assertNotIn(11, [c.args[0] for c in self.gh.pr_merge.call_args_list])

    def test_grouped_workflow_only_dependabot_fixture_classified_github_actions(self):
        body = (
            "Bumps the minor-and-patch group with 2 updates in the / directory: "
            "[actions/checkout](https://github.com/actions/checkout) and [actions/setup-node](https://github.com/actions/setup-node).\n\n"
            "Updates `actions/checkout` from 4.1.1 to 4.2.0\n"
            "Updates `actions/setup-node` from 4.0.1 to 4.0.2\n\n"
            "| Package | From | To |\n| --- | --- | --- |\n"
            "| [actions/checkout](https://github.com/actions/checkout) | `4.1.1` | `4.2.0` |\n"
            "| [actions/setup-node](https://github.com/actions/setup-node) | `4.0.1` | `4.0.2` |\n"
        )
        actions_view = dict(
            self.views[10],
            headRefName='dependabot/github_actions/minor-and-patch-c1b827e',
            body=body,
            files=[{'path': '.github/workflows/ci.yml'}],
        )
        npm_view = dict(
            self.views[10],
            headRefName='dependabot/npm_and_yarn/minor-and-patch',
            body=self.GROUPED_TABLE,
            files=[{'path': 'package.json'}, {'path': 'package-lock.json'}],
        )
        self.assertEqual(
            ship._dependency_update(actions_view),
            {'classification': 'github-actions', 'dependencies': ['actions/checkout', 'actions/setup-node']}
        )
        self.assertEqual(
            ship._dependency_update(npm_view)['classification'],
            'major'
        )
        minor_npm = self.GROUPED_TABLE.replace('4.0.1', '3.23.0')
        self.assertEqual(
            ship._dependency_update(dict(npm_view, body=minor_npm))['classification'],
            'minor'
        )

    def test_grouped_red_actions_pr_stale_base_rebases_then_current_base_tracks(self):
        body = (
            "Bumps the minor-and-patch group with 2 updates in the / directory: "
            "[actions/checkout](https://github.com/actions/checkout) and [actions/setup-node](https://github.com/actions/setup-node).\n\n"
            "Updates `actions/checkout` from 4.1.1 to 4.2.0\n"
            "Updates `actions/setup-node` from 4.0.1 to 4.0.2\n\n"
            "| Package | From | To |\n| --- | --- | --- |\n"
            "| [actions/checkout](https://github.com/actions/checkout) | `4.1.1` | `4.2.0` |\n"
            "| [actions/setup-node](https://github.com/actions/setup-node) | `4.0.1` | `4.0.2` |\n"
        )
        self.views[10].update(
            headRefName='dependabot/github_actions/minor-and-patch-c1b827e',
            body=body,
            files=[{'path': '.github/workflows/ci.yml'}],
            statusCheckRollup=[{'state': 'FAILURE'}],
        )
        # 1. On stale base: requests rebase once, no issue, no merge
        self.gh.base_in_head.return_value = False
        self.run_pass()
        self.run_pass()
        self.gh.request_dependency_rebase.assert_called_once_with(10, 'dependabot')
        sha = self.views[10]['headRefOid']
        self.assertIsNotNone(self.led.get_kv(f"dependency-rebase:x:10:{sha}"))
        self.assertIsNone(self.led.get_kv('dependency-issue:x:10'))
        self.gh.create_issue.assert_not_called()
        self.gh.pr_merge.assert_not_called()

        # 2. On current base (after rebase): creates issue once
        self.gh.base_in_head.return_value = True
        self.run_pass()
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        title, issue_body, _ = self.gh.create_issue.call_args.args
        self.assertIn("Fix failing GitHub Actions update", title)
        self.assertIn("Fix the failing checks on", issue_body)
        self.assertEqual(self.led.get_kv('dependency-issue:x:10'), 'https://github.com/x/y/issues/123')
        self.assertIsNotNone(self.led.get_kv('dependency-identity:x:10'))
        self.gh.pr_merge.assert_not_called()

    def test_red_minor_npm_pr_stale_base_requests_rebase_once(self):
        self.add(10, before='1.2.3', after='1.3.0', bot='dependabot')
        self.views[10]['statusCheckRollup'] = [{'state': 'FAILURE'}]
        self.gh.base_in_head.return_value = False
        self.run_pass()
        self.run_pass()
        self.gh.request_dependency_rebase.assert_called_once_with(10, 'dependabot')
        sha = self.views[10]['headRefOid']
        self.assertIsNotNone(self.led.get_kv(f"dependency-rebase:x:10:{sha}"))
        self.assertIsNone(self.led.get_kv('dependency-issue:x:10'))
        self.gh.create_issue.assert_not_called()
        self.gh.pr_merge.assert_not_called()

    def test_red_minor_bot_pr_current_base_creates_issue_once_and_dedups(self):
        self.add(10, before='1.2.3', after='1.3.0', bot='dependabot')
        self.views[10]['statusCheckRollup'] = [{'state': 'FAILURE'}]
        self.gh.base_in_head.return_value = True
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        title, body, labels = self.gh.create_issue.call_args.args
        self.assertIn("Fix failing dependency update", title)
        self.assertIn("Fix the failing checks on", body)
        self.assertIn("/pull/10", body)
        self.assertEqual(self.led.get_kv('dependency-issue:x:10'), 'https://github.com/x/y/issues/123')
        self.assertIsNotNone(self.led.get_kv('dependency-identity:x:10'))
        self.gh.pr_merge.assert_not_called()

        # Repeated pass with same head: no duplicate issue, ping, or rebase
        with mock.patch.object(self.ctx, 'ping') as ping:
            self.run_pass()
            ping.assert_not_called()
        self.gh.create_issue.assert_called_once()
        self.gh.request_dependency_rebase.assert_not_called()

        # Head changes but same update identity: no duplicate issue
        self.views[10]['headRefOid'] = 'c' * 40
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        self.gh.request_dependency_rebase.assert_not_called()
        self.gh.pr_merge.assert_not_called()

    def test_bot_pr_whose_ci_billing_refused_files_no_issue(self):
        self.add(10, before='1.2.3', after='1.3.0', bot='dependabot')
        jobs = {7: {'conclusion': 'failure', 'runner_id': 0, 'steps': []},
                8: {'conclusion': 'failure', 'runner_id': 3, 'steps': [{'name': 'Run tests'}]}}
        self.gh.actions_job.side_effect = lambda job_id: jobs[int(job_id)]
        self.gh.check_run_annotations.return_value = [{'message': (
            'The job was not started because recent account payments have failed or your '
            'spending limit needs to be increased.')}]
        def ci(job):
            self.views[10]['statusCheckRollup'] = [{
                'name': 'verify', 'conclusion': 'FAILURE',
                'detailsUrl': f'https://github.com/x/y/actions/runs/42/job/{job}'}]
        ci(7)
        self.run_pass()
        self.run_pass()
        self.gh.create_issue.assert_not_called()
        self.gh.pr_merge.assert_not_called()
        self.assertIsNone(self.led.get_kv('dependency-issue:x:10'))
        self.gh.actions_job.assert_called_once()    # not looked up again every tick

        # Behind its base: the usual rebase request is what gets it fresh CI.
        self.gh.base_in_head.return_value = False
        self.run_pass()
        self.gh.request_dependency_rebase.assert_called_once_with(10, 'dependabot')
        self.gh.create_issue.assert_not_called()

        # A job that ran and failed is ordinary red, as before.
        self.gh.base_in_head.return_value = True
        ci(8)
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        self.assertIn('Fix failing dependency update', self.gh.create_issue.call_args.args[0])

    def test_major_dedup_and_scope(self):
        self.cfg['projects']['x'].update(scope='label', scope_label='custom')
        self.add(10, after='2.0.0')
        self.run_pass()
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        title, body, labels = self.gh.create_issue.call_args.args
        self.assertIn('Update package', title)
        self.assertIn('/pull/10', body)
        self.assertEqual(labels, ['type:chore', 'size:m', 'p2', 'custom'])
        self.gh.pr_merge.assert_not_called()
        self.led.set_kv('dependency-issue:x:10', None)
        self.gh.issue_by_marker.return_value = 'https://github.com/x/y/issues/123'
        self.run_pass()
        self.gh.create_issue.assert_called_once()

    def test_same_major_pair_not_duplicated_across_sha_change(self):
        self.add(10, after='2.0.0')
        self.run_pass()
        self.views[10]['headRefOid'] = 'c' * 40
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        self.gh.pr_merge.assert_not_called()

    def test_rewritten_major_to_patch_is_reconsidered(self):
        self.add(10, before='6.1.0', after='7.0.0')
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        self.gh.pr_merge.assert_not_called()
        self.add(10, before='6.1.1', after='6.1.2')
        self.run_pass()
        self.gh.pr_merge.assert_called_once_with(10, '10'.zfill(40))

    def test_rewritten_renovate_action_revision_is_reconsidered(self):
        def action(before, after, state):
            self.add(10, bot='renovate')
            v = self.views[10]
            v['body'] = v['body'].replace('dependencies', 'action').replace(
                '`1.2.3` → `1.2.4`', f'`{before}` → `{after}`')
            v['files'] = [{'path': '.github/workflows/ci.yml'}]
            v['statusCheckRollup'] = [{'state': state}]
        action('abc123', 'def456', 'FAILURE')
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        self.views[10]['headRefOid'] = 'c' * 40
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        action('abc123', '789abc', 'SUCCESS')
        self.run_pass()
        self.assertEqual(len(self.events()), 1)

    def test_legacy_marker_without_identity_reconsiders_patch(self):
        self.add(10, before='6.1.1', after='6.1.2')
        self.led.set_kv('dependency-issue:x:10', 'https://github.com/x/y/issues/20')
        self.run_pass()
        self.gh.pr_merge.assert_called_once_with(10, '10'.zfill(40))

    def test_legacy_marker_still_major_stays_suppressed(self):
        self.add(10, before='6.1.0', after='7.0.0')
        self.led.set_kv('dependency-issue:x:10', 'https://github.com/x/y/issues/20')
        self.run_pass()
        self.run_pass()
        self.gh.create_issue.assert_not_called()
        self.gh.pr_merge.assert_not_called()

    def test_daily_cap_restart_next_day_override_and_idempotence(self):
        for n in range(11, 15):
            self.add(n)
        for _ in range(4):
            self.run_pass()
        self.assertEqual(self.gh.pr_merge.call_count, 3)
        self.led.close()
        self.led = Ledger(self.tmp.name + '/ledger.db', clock=lambda: self.now)
        self.ctx.led = self.led
        self.run_pass()
        self.assertEqual(self.gh.pr_merge.call_count, 3)
        detail = json.loads(self.events()[0]['detail'])
        self.led.set_kv('dependency-pending:x', json.dumps(detail))
        self.run_pass()
        self.assertEqual(len(self.events()), 3)
        self.cfg['projects']['x']['dependency_prs_daily_cap'] = 4
        self.run_pass()
        self.assertEqual(self.gh.pr_merge.call_count, 4)
        self.now += timedelta(days=1)
        self.run_pass()
        self.assertEqual(self.gh.pr_merge.call_count, 5)

    def test_opt_out_capacity_precedence_dry_run_and_one_per_tick(self):
        self.cfg['projects']['x']['dependency_prs'] = False
        self.run_pass()
        self.gh.open_prs.assert_not_called()
        self.cfg['projects']['x']['dependency_prs'] = True
        self.ctx.dry_run = True
        self.run_pass()
        self.gh.open_prs.assert_not_called()
        self.ctx.dry_run = False
        self.led.upsert_item('x', 5, state='working')
        self.led.claim('x', 5, 'session', 'interactive', 30)
        self.run_pass()
        self.gh.pr_merge.assert_not_called()
        self.led.release('x', 5)
        self.led.set_state('x', 5, 'verifying')
        self.run_pass()
        self.gh.pr_merge.assert_not_called()
        self.led.set_state('x', 5, 'ready')
        self.ctx.merge_requested = True
        ship._dependency_prs(self.ctx, 'x')
        self.gh.pr_merge.assert_not_called()
        self.add(11)
        self.run_pass()
        self.gh.pr_merge.assert_called_once()

    def test_queue_and_uncertain_response_recovery(self):
        self.gh.pr_merge.side_effect = gh_module.GHError('response lost')
        self.run_pass()
        self.assertTrue(self.ctx.merge_requested)
        self.assertFalse(self.events())
        self.run_pass()
        self.gh.pr_merge.assert_called_once()
        self.merge(10, self.views[10]['headRefOid'])
        self.run_pass()
        self.assertEqual(len(self.events()), 1)

    def test_account_client_and_project_exception_isolation(self):
        with mock.patch.object(ship, '_ship_project'), mock.patch.object(ship, '_unowned_prs'):
            self.gh.open_prs.side_effect = gh_module.GHError('unavailable')
            ship.ship(self.ctx, [{'name': 'x'}, {'name': 'other'}])
        self.assertIn(mock.call('x'), self.ctx.gh.call_args_list)
        self.assertIn(mock.call('other'), self.ctx.gh.call_args_list)

    def test_renovate_ambiguous_group_and_conflicting_type(self):
        self.add(10, bot='renovate')
        body = self.views[10]['body']
        for change in (body.replace('patch', 'minor'), body + '| other | deps | minor | unknown |\n'):
            self.views[10]['body'] = change
            self.assertIsNone(ship._dependency_update(self.views[10]))

    GROUPED_TABLE = (
        "Bumps the npm_and_yarn group with 2 updates in the / directory: "
        "[vite](https://github.com/vitejs/vite) and [zod](https://github.com/colinhacks/zod).\n\n"
        "Updates `vite` from 5.4.1 to 5.4.9\n<details>...</details>\n\n"
        "Updates `zod` from 3.22.0 to 4.0.1\n\n"
        "| Package | From | To |\n| --- | --- | --- |\n"
        "| [vite](https://github.com/vitejs/vite) | `5.4.1` | `5.4.9` |\n"
        "| [zod](https://github.com/colinhacks/zod) | `3.22.0` | `4.0.1` |\n")
    PIP_RANGE = (
        "Updates the requirements on [flask](https://github.com/pallets/flask) to permit the latest version.\n"
        "Updates `flask` from >=3.0,<4 to >=3.1.3,<4\n")

    def update(self, body):
        view = dict(self.views[10], body=body)
        return ship._dependency_update(view)

    def test_grouped_table_and_lines_most_severe_wins(self):
        got = self.update(self.GROUPED_TABLE)
        self.assertEqual(got, {'classification': 'major', 'dependencies': ['vite', 'zod']})
        minor = self.GROUPED_TABLE.replace('4.0.1', '3.23.0')
        self.assertEqual(self.update(minor)['classification'], 'minor')

    def test_grouped_conflicts_and_incomplete_rows_fail_closed(self):
        body = self.GROUPED_TABLE
        self.assertIsNone(self.update(body.replace('Updates `vite` from 5.4.1 to 5.4.9', 'Updates `vite` from 5.4.1 to 5.4.8')))
        self.assertIsNone(self.update(body.replace('with 2 updates', 'with 3 updates')))
        self.assertIsNone(self.update(body + '| [x](https://e.com) | `1.0.0` |\n'))
        self.assertIsNone(self.update(body + 'Updates `y` to 2.0.0\n'))

    def test_pip_range_lower_bound_rule(self):
        self.assertEqual(self.update(self.PIP_RANGE),
                         {'classification': 'minor', 'dependencies': ['flask']})
        for bad in ('Updates `flask` from >=3.0,<4 to >=3.1.3,<5\n',
                    'Updates `flask` from <4 to <5\n',
                    'Updates `flask` from ~=3.0 to ~=3.1\n'):
            self.assertIsNone(self.update(self.PIP_RANGE.splitlines()[0] + '\n' + bad))

    def test_real_pip_range_title_only_evidence(self):
        body = ("Updates the requirements on [flask](https://github.com/pallets/flask) "
                "to permit the latest version.\n<details>notes</details>\n")
        t = lambda title: ship._dependency_update(dict(self.views[10], body=body, title=title))
        self.assertEqual(t('Update flask requirement from <4,>=3.0 to >=3.1.3,<4'),
                         {'classification': 'minor', 'dependencies': ['flask']})
        self.assertIsNone(t('Update flask requirement from <4,>=3.0 to >=3.1.3,<5'))
        self.assertIsNone(t('Update flask requirement from ~=3.0 to ~=3.1'))
        self.assertIsNone(t('Update flask requirement'))

    def test_group_with_non_increasing_row_keeps_major(self):
        body = ("Bumps the npm group with 3 updates in the / directory: "
                "[dotenv](https://x.io/d), [a](https://x.io/a) and [b](https://x.io/b).\n\n"
                "| Package | From | To |\n| --- | --- | --- |\n"
                "| [dotenv](https://x.io/d) | `18.0.6` | `18.0.5` |\n"
                "| [a](https://x.io/a) | `1.40.0` | `2.52.0` |\n"
                "| [b](https://x.io/b) | `2.0.0` | `2.0.1` |\n")
        self.assertEqual(self.update(body),
                         {'classification': 'major', 'dependencies': ['dotenv', 'a', 'b']})
        self.assertEqual(self.update(body.replace('2.52.0', '1.52.0'))['classification'], 'minor')

    GROUNDWORK_224 = 'Bumps the dependencies group with 17 updates in the / directory:\n\n| Package | From | To |\n| --- | --- | --- |\n| [@better-auth/drizzle-adapter](https://github.com/better-auth/better-auth/tree/HEAD/packages/drizzle-adapter) | `1.7.1` | `1.7.7` |\n| [@better-auth/passkey](https://github.com/better-auth/better-auth/tree/HEAD/packages/passkey) | `1.7.1` | `1.7.7` |\n| [@neondatabase/serverless](https://github.com/neondatabase/serverless) | `1.1.0` | `1.2.0` |\n| [@notionhq/client](https://github.com/makenotion/notion-sdk-js) | `5.26.0` | `5.27.0` |\n| [better-auth](https://github.com/better-auth/better-auth/tree/HEAD/packages/better-auth) | `1.7.1` | `1.7.7` |\n| [drizzle-orm](https://github.com/drizzle-team/drizzle-orm) | `0.45.2` | `0.45.3` |\n| [lucide-react](https://github.com/lucide-icons/lucide/tree/HEAD/packages/lucide-react) | `1.40.0` | `1.52.0` |\n| [react](https://github.com/react/react/tree/HEAD/packages/react) | `19.2.8` | `19.3.0` |\n| [@types/react](https://github.com/DefinitelyTyped/DefinitelyTyped/tree/HEAD/types/react) | `19.2.18` | `19.3.0` |\n| [react-dom](https://github.com/react/react/tree/HEAD/packages/react-dom) | `19.2.8` | `19.3.0` |\n| [@types/react-dom](https://github.com/DefinitelyTyped/DefinitelyTyped/tree/HEAD/types/react-dom) | `19.2.4` | `19.3.0` |\n| [zod](https://github.com/colinhacks/zod) | `4.4.3` | `4.6.5` |\n| [@playwright/test](https://github.com/microsoft/playwright) | `1.62.1` | `1.63.0` |\n| [@types/react](https://github.com/DefinitelyTyped/DefinitelyTyped/tree/HEAD/types/react) | `19.2.18` | `19.3.0` |\n| [@types/react-dom](https://github.com/DefinitelyTyped/DefinitelyTyped/tree/HEAD/types/react-dom) | `19.2.4` | `19.3.0` |\n| [dotenv](https://github.com/motdotla/dotenv) | `18.0.6` | `18.0.5` |\n| [drizzle-kit](https://github.com/drizzle-team/drizzle-orm) | `0.31.10` | `0.31.11` |\n| [pg](https://github.com/brianc/node-postgres/tree/HEAD/packages/pg) | `8.23.0` | `8.23.1` |\n| [tsx](https://github.com/privatenumber/tsx) | `4.23.12` | `4.23.15` |\n\n\nUpdates `@better-auth/drizzle-adapter` from 1.7.1 to 1.7.7\n'
    COUCH_TOUR_594 = 'Bumps the non-major group with 18 updates in the / directory:\n\n| Package | From | To |\n| --- | --- | --- |\n| androidx.core:core-ktx | `1.15.0` | `1.19.1` |\n| androidx.navigation:navigation-compose | `2.8.5` | `2.10.2` |\n| [androidx.media3:media3-exoplayer](https://github.com/androidx/media) | `1.10.1` | `1.11.1` |\n| [androidx.media3:media3-session](https://github.com/androidx/media) | `1.10.1` | `1.11.1` |\n| [androidx.media3:media3-common](https://github.com/androidx/media) | `1.10.1` | `1.11.1` |\n| [androidx.media3:media3-cast](https://github.com/androidx/media) | `1.10.1` | `1.11.1` |\n| [androidx.media3:media3-ui](https://github.com/androidx/media) | `1.10.1` | `1.11.1` |\n| [androidx.media3:media3-session](https://github.com/androidx/media) | `1.10.1` | `1.11.1` |\n| [androidx.media3:media3-common](https://github.com/androidx/media) | `1.10.1` | `1.11.1` |\n| [androidx.media3:media3-cast](https://github.com/androidx/media) | `1.10.1` | `1.11.1` |\n| [androidx.media3:media3-ui](https://github.com/androidx/media) | `1.10.1` | `1.11.1` |\n| com.google.android.gms:play-services-cast-framework | `22.1.0` | `22.3.1` |\n| [org.jetbrains.kotlinx:kotlinx-serialization-json](https://github.com/Kotlin/kotlinx.serialization) | `1.7.3` | `1.11.0` |\n| androidx.work:work-runtime-ktx | `2.11.2` | `2.12.0` |\n| [com.google.zxing:core](https://github.com/zxing/zxing) | `3.5.3` | `3.5.4` |\n| [org.robolectric:robolectric](https://github.com/robolectric/robolectric) | `4.14.1` | `4.17` |\n| [org.jetbrains.kotlinx:kotlinx-coroutines-test](https://github.com/Kotlin/kotlinx.coroutines) | `1.9.0` | `1.11.0` |\n| androidx.test:core | `1.6.1` | `1.7.0` |\n| [org.jetbrains.kotlin.android](https://github.com/JetBrains/kotlin) | `2.0.21` | `2.4.20` |\n| [org.jetbrains.kotlin.plugin.compose](https://github.com/JetBrains/kotlin) | `2.0.21` | `2.4.20` |\n| [org.jetbrains.kotlin.plugin.serialization](https://github.com/JetBrains/kotlin) | `2.0.21` | `2.4.20` |\n| [org.jetbrains.kotlin.plugin.compose](https://github.com/JetBrains/kotlin) | `2.0.21` | `2.4.20` |\n| [org.jetbrains.kotlin.plugin.serialization](https://github.com/JetBrains/kotlin) | `2.0.21` | `2.4.20` |\n| [com.google.devtools.ksp](https://github.com/google/ksp) | `2.0.21-1.0.28` | `2.3.12` |\n\n\nUpdates `androidx.core:core-ktx` from 1.15.0 to 1.19.1\n\nUpdates `androidx.navigation:navigation-compose` from 2.8.5 to 2.10.2\n\nUpdates `androidx.media3:media3-exoplayer` from 1.10.1 to 1.11.1\n'

    def test_real_groundwork_224_body(self):
        got = self.update(self.GROUNDWORK_224)
        self.assertEqual(got['classification'], 'minor')
        self.assertIn('dotenv', got['dependencies'])
        self.assertEqual(len(got['dependencies']), 17)

    def test_real_couch_tour_594_body(self):
        got = self.update(self.COUCH_TOUR_594)
        self.assertEqual(got['classification'], 'minor')
        self.assertIn('com.google.devtools.ksp', got['dependencies'])
        self.assertIn('org.robolectric:robolectric', got['dependencies'])

    # Frozen from hockey-draft-copilot#92: per-package lines only, no table.
    HOCKEY_92 = (
        'Bumps the non-major group with 1 update in the / directory: [ws](https://github.com/websockets/ws).\n\n'
        'Updates `ws` from 8.21.3 to 8.22.0\n<details>\n<summary>Release notes</summary>\n'
        '<p><em>Sourced from <a href="https://github.com/websockets/ws/releases">ws\'s releases</a>.</em></p>\n'
        '<blockquote>\n<h2>8.22.0</h2>\n</blockquote>\n</details>\n'
        '<details>\n<summary>Commits</summary>\n<ul>\n'
        '<li>See full diff in <a href="https://github.com/websockets/ws/compare/8.21.3...8.22.0">compare view</a></li>\n'
        '</ul>\n</details>\n<br />')
    # Frozen from mental-jukebox#24: pip range bump; the body has no version evidence.
    MENTAL_JUKEBOX_24 = (
        'Updates the requirements on [flask](https://github.com/pallets/flask) to permit the latest version.\n'
        '<details>\n<summary>Release notes</summary>\n'
        '<p><em>Sourced from <a href="https://github.com/pallets/flask/releases">flask\'s releases</a>.</em></p>\n'
        '<blockquote>\n<h2>3.1.3</h2>\n</blockquote>\n</details>\n'
        '<details>\n<summary>Commits</summary>\n<ul>\n'
        '<li>Additional commits viewable in <a href="https://github.com/pallets/flask/compare/3.0.0...3.1.3">compare view</a></li>\n'
        '</ul>\n</details>\n<br />')

    def test_real_hockey_92_body(self):
        self.assertEqual(self.update(self.HOCKEY_92),
                         {'classification': 'minor', 'dependencies': ['ws']})
        self.assertEqual(self.update(self.HOCKEY_92.replace('to 8.22.0', 'to 9.0.0'))['classification'], 'major')

    def test_real_mental_jukebox_24_body(self):
        title = 'Update flask requirement from <4,>=3.0 to >=3.1.3,<4'
        got = ship._dependency_update(dict(self.views[10], body=self.MENTAL_JUKEBOX_24, title=title))
        self.assertEqual(got, {'classification': 'minor', 'dependencies': ['flask']})
        self.assertIsNone(self.update(self.MENTAL_JUKEBOX_24))

    def test_grouped_major_enters_tracked_item_path(self):
        self.views[10]['body'] = self.GROUPED_TABLE
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        self.gh.pr_merge.assert_not_called()

    def test_unparseable_pr_opens_one_issue_and_never_merges(self):
        self.views[10]['body'] = 'Some unknown format'
        with mock.patch.object(self.ctx, 'ping') as ping:
            for _ in range(3):
                self.run_pass()
        ping.assert_not_called()
        self.gh.pr_merge.assert_not_called()
        self.gh.create_issue.assert_called_once()
        self.assertEqual(self.led.get_kv('dependency-issue:x:10'), 'https://github.com/x/y/issues/123')

    def test_prerelease_to_stable_opens_one_issue_then_bot_pr_closed(self):
        self.add(10, before='1.1.0-alpha06', after='1.1.0')
        for _ in range(3):
            self.run_pass()
        self.gh.create_issue.assert_called_once()
        self.gh.pr_merge.assert_not_called()
        self.led.upsert_item('x', 123, pr=30, state='shipped')
        self.gh.pr_merge_info.return_value = {'state': 'MERGED', 'mergedAt': '2026-01-01T00:00:00Z'}
        ship._close_superseded_bot_prs(self.ctx, 'x')
        self.gh.pr_close.assert_called_once()
        self.assertEqual(self.gh.pr_close.call_args.args[0], 10)

    def test_untrusted_author_ambiguous_pr_only_pings(self):
        self.add(10, before='1.1.0-alpha06', after='1.1.0')
        self.views[10]['author'] = {'login': 'mallory'}
        with mock.patch.object(self.ctx, 'ping') as ping:
            self.run_pass()
        ping.assert_called_once()
        self.gh.create_issue.assert_not_called()


class ReviewPinFallbackTests(unittest.TestCase):
    setUp = ShipTests.setUp
    item = ShipTests.item
    ship = ShipTests.ship

    def prepare(self):
        self.now = NOW
        self.led.clock = lambda: self.now
        self.led.upsert_item('x', 5, pr=88, title='database migration', labels='["size:m"]')
        self.cfg['routing']['review'] = ['claude', 'agy-gemini']
        self.cfg['platforms']['agy-gemini']['tier'] = 2
        self.refresh()

    def refresh(self, claude=100):
        for name, used in [('claude', claude), ('agy-gemini', 10)]:
            for window in ('5h', 'weekly'):
                self.led.record_usage(name, window, used, iso(NOW + timedelta(days=3)))

    def tick(self, success=True):
        with mock.patch.object(ship, 'start', return_value=success) as launch, \
                mock.patch.object(self.ctx, 'gh', return_value=self.gh), \
                mock.patch.object(self.ctx, 'ping') as ping:
            ship.ship(self.ctx, [{'name': 'x'}])
        ping.assert_not_called()
        return launch

    def events(self):
        return self.led.q("SELECT * FROM events WHERE kind='review_pin_fallback'")

    def test_six_hour_shipping_deadline_and_evidence(self):
        self.prepare()
        self.tick().assert_not_called()
        wait = ship._kv_json(self.led, 'review-wait:x#5')
        self.assertEqual(wait['retry_at'], iso(NOW + timedelta(hours=6)))
        self.now += timedelta(hours=6, seconds=-1)
        self.refresh()
        self.tick().assert_not_called()
        self.now += timedelta(seconds=1)
        self.refresh()
        launch = self.tick()
        self.assertEqual(launch.call_args.args[4], 'agy-gemini')
        evidence = json.loads(self.events()[0]['detail'])
        self.assertEqual(evidence['wait_seconds'], 21600)
        self.assertEqual((evidence['pr'], evidence['sha'], evidence['pin']), (88, 'abc123', 'claude'))
        self.assertIn('quota', evidence['reason'])
        self.tick().assert_not_called()
        self.assertEqual(len(self.events()), 1)

    def test_claude_returns_before_or_after_expiry(self):
        for hours in (2, 7):
            with self.subTest(hours=hours):
                self.led.set_kv('review:x#5', '')
                self.prepare()
                self.tick().assert_not_called()
                self.now += timedelta(hours=hours)
                self.refresh(claude=10)
                self.assertEqual(self.tick().call_args.args[4], 'claude')
                self.assertEqual(self.events(), [])

    def test_missing_stale_and_hold_preserve_window(self):
        for kind in ('missing', 'stale', 'hold'):
            with self.subTest(kind=kind):
                self.prepare()
                self.led.set_kv('review:x#5', '')
                if kind == 'missing':
                    self.cfg['platforms']['claude']['enabled'] = False
                elif kind == 'stale':
                    self.led.clear_usage('claude', ['5h', 'weekly'])
                else:
                    self.led.record_usage('claude', router.HOLD, 100, iso(NOW + timedelta(days=3)))
                self.tick().assert_not_called()
                wait = ship._kv_json(self.led, 'review-wait:x#5')
                self.assertLessEqual(router._ts(wait['recovery_at']), NOW + timedelta(hours=6))
                self.now += timedelta(hours=6)
                self.refresh()
                self.assertEqual(self.tick().call_args.args[4], 'agy-gemini')
                self.cfg['platforms']['claude']['enabled'] = True

    def test_restart_failed_launch_and_new_pr_head(self):
        self.prepare()
        self.tick().assert_not_called()
        self.now += timedelta(hours=6)
        self.refresh()
        # A fresh context uses only ledger evidence, including after a failed start.
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.assertEqual(self.tick(success=False).call_args.args[4], 'agy-gemini')
        self.assertEqual(self.events(), [])
        self.assertEqual(self.tick(success=False).call_args.args[4], 'agy-gemini')
        self.gh.head_sha = 'new-head'
        self.tick().assert_not_called()
        self.assertEqual(ship._kv_json(self.led, 'review-pin:x#5:88:new-head')['at'], iso(self.now))
        self.led.upsert_item('x', 5, pr=89)
        self.tick().assert_not_called()
        self.assertEqual(ship._kv_json(self.led, 'review-pin:x#5:89:new-head')['at'], iso(self.now))

    def test_dry_run_and_diagnostics_do_not_start_clock(self):
        self.prepare()
        self.ctx.dry_run = True
        self.tick().assert_not_called()
        ship._observe_wait(self.ctx, 'x', self.item(), 'review', 0)
        self.assertIsNone(self.led.get_kv('review-pin:x#5:88:abc123'))
        self.ctx.dry_run = False
        self.tick().assert_not_called()
        before = self.led.get_kv('review-pin:x#5:88:abc123')
        self.now += timedelta(hours=7)
        self.refresh()
        ship._observe_wait(self.ctx, 'x', self.item(), 'review', 2)
        self.assertEqual(self.led.get_kv('review-pin:x#5:88:abc123'), before)

    def test_global_full_does_not_age_available_claude_or_launch_fallback(self):
        self.prepare()
        self.cfg['concurrency']['total'] = 0
        self.refresh(claude=10)
        self.tick().assert_not_called()
        self.assertIsNone(self.led.get_kv('review-pin:x#5:88:abc123'))
        self.refresh()
        self.tick().assert_not_called()
        self.now += timedelta(hours=6)
        self.refresh()
        self.tick().assert_not_called()
        self.cfg['concurrency']['total'] = 1
        self.assertEqual(self.tick().call_args.args[4], 'agy-gemini')

    def test_fallback_obeys_gates(self):
        self.prepare()
        self.tick().assert_not_called()
        self.now += timedelta(hours=6)
        self.refresh()
        original = copy.deepcopy(self.cfg['platforms']['agy-gemini'])
        for gate in ('tier', 'account', 'disabled', 'quota', 'hold', 'unavailable', 'builder', 'repeat'):
            with self.subTest(gate=gate):
                self.cfg['platforms']['agy-gemini'] = copy.deepcopy(original)
                pc = self.cfg['platforms']['agy-gemini']
                self.led.set_state('x', 5, 'verifying', 'test retry')
                self.refresh()
                self.led.clear_usage('agy-gemini', [router.HOLD])
                self.led.set_kv('reviewdup:x#5', '')
                if gate == 'tier': pc['tier'] = 1
                if gate == 'account': pc['account'] = 'other'
                if gate == 'disabled': pc['enabled'] = False
                if gate == 'quota': self.led.record_usage('agy-gemini', 'weekly', 100, iso(self.now + timedelta(days=1)))
                if gate == 'hold': self.led.record_usage('agy-gemini', router.HOLD, 100, iso(self.now + timedelta(hours=1)))
                if gate == 'repeat':
                    self.led.set_kv('reviewdup:x#5', json.dumps({'sha': 'abc123', 'reviewer': 'agy-gemini'}))
                if gate == 'builder':
                    self.cfg['platforms']['builder-alias'] = dict(pc, slot='agy-gemini')
                    rid = self.led.create_run(project='x', number=5, role='build', platform='builder-alias', epoch=1, status='ended', outcome='DONE')
                with mock.patch.object(ship, 'start') as launch, mock.patch.object(self.ctx, 'ping'), \
                        mock.patch.object(platforms, 'available', side_effect=lambda conf: gate != 'unavailable' or conf is not pc):
                    ship._start_review_run(self.ctx, 'x', self.item(), 88, self.gh.pr_view(88), 'abc123')
                launch.assert_not_called()
                self.assertEqual(self.events(), [])
                if gate == 'builder': self.led.con.execute('DELETE FROM runs WHERE id=?', (rid,))

    def test_disk_reopen_retains_wait(self):
        self.led.close()
        path = os.path.join(self.tmp, 'ledger.db')
        self.led = Ledger(path, clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.now = NOW
        self.led.upsert_item('x', 5, state='verifying', branch='mahler/5-x')
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.prepare()
        self.tick().assert_not_called()
        self.led.close()
        self.now += timedelta(hours=6)
        self.led = Ledger(path, clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.refresh()
        self.assertEqual(self.tick().call_args.args[4], 'agy-gemini')

    def test_risk_wait_releases_capacity_for_second_item(self):
        self.prepare()
        self.led.claim('x', 5, 'conductor', 'auto', 10)
        self.tick().assert_not_called()
        self.assertEqual(self.led.lease('x', 5)['capacity'], 0)
        self.led.upsert_item('x', 6, state='ready', title='another item')
        lease, _ = self.led.claim('x', 6, 'run:99', 'auto', 10, max_parallel=1)
        self.assertIsNotNone(lease)

    def test_capacity_recovery_preserves_preference_and_tier(self):
        self.prepare()
        self.tick().assert_not_called()
        self.led.set_state('x', 5, 'needs_you', 'old capacity pause')
        ship._mark_capacity_wait(self.led, 'x', self.item(), 'review')
        with mock.patch.object(self.ctx, 'gh', return_value=self.gh):
            def recheck():
                ship.recover_capacity_waits(self.ctx, 'x')
                expire_waits(self.led)
                waits.recheck(self.ctx, 'x')
            recheck()
            self.assertEqual(self.item()['state'], 'waiting')
            self.now += timedelta(hours=6)
            self.refresh()
            self.cfg['platforms']['agy-gemini']['tier'] = 1
            recheck()
            self.assertEqual(self.item()['state'], 'waiting')
            self.cfg['platforms']['agy-gemini']['tier'] = 2
            recheck()
            self.assertEqual(self.item()['state'], 'verifying')
        self.assertEqual(self.tick().call_args.args[4], 'agy-gemini')

    def test_busy_claude_waits_then_uses_free_reviewer(self):
        self.prepare()
        self.cfg['concurrency']['total'] = 2
        self.led.create_run(project='x', number=6, role='build', platform='claude',
                            epoch=1, status='running')
        self.refresh(claude=10)
        self.tick().assert_not_called()
        self.now += timedelta(hours=6)
        self.refresh(claude=10)
        self.assertEqual(self.tick().call_args.args[4], 'agy-gemini')

    PIN_KEY = 'review-pin:x#5:88:abc123'

    def prepare_gh_read(self, *readers):
        self.prepare()
        self.led.set_kv('review:x#5', '')
        self.led.set_kv('review-wait:x#5', '')
        self.led.upsert_item('x', 5, state='verifying', labels='["size:m", "needs:gh-read"]')
        for name in ('claude', 'agy-gemini'):
            self.cfg['platforms'][name]['reads_github'] = name in readers

    def preference(self, **kwargs):
        return ship._review_preference(self.ctx, 'x', self.item(), 'abc123', **kwargs)

    def test_gh_read_item_never_waits_for_a_claude_that_cannot_read(self):
        for used in (10, 100):          # with headroom, and out of quota
            with self.subTest(used=used):
                self.prepare_gh_read('agy-gemini')
                self.refresh(claude=used)
                route, key, wait, fallback = self.preference(persist=True)
                self.assertEqual((route['pin'], route['min_tier']), (None, 2))
                self.assertEqual((key, wait, fallback), (self.PIN_KEY, {}, False))
                self.assertIsNone(self.led.get_kv(self.PIN_KEY))
                self.assertEqual(self.tick().call_args.args[4], 'agy-gemini')
                self.assertFalse(self.led.get_kv(self.PIN_KEY))
                self.assertEqual(self.events(), [])
                self.led.set_kv(self.PIN_KEY, None)

    def test_gh_read_bypass_covers_an_unconfigured_claude_and_an_old_wait(self):
        self.prepare_gh_read('agy-gemini')
        # A wait recorded before the label was added must not resume.
        self.led.set_kv(self.PIN_KEY, json.dumps({'at': iso(NOW), 'reason': 'quota'}))
        self.assertEqual(self.preference()[2:], ({}, False))
        del self.cfg['platforms']['claude']
        route, _, wait, fallback = self.preference()
        self.assertEqual((route['pin'], route['min_tier'], wait, fallback), (None, 2, {}, False))

    def test_gh_read_bypass_keeps_an_existing_pin_and_the_escalated_tier(self):
        self.prepare_gh_read('agy-gemini')
        with mock.patch.object(ship, '_review_route', return_value=('agy-gemini', 'm', set())):
            self.assertEqual(self.preference()[0], {
                'pin': 'agy-gemini', 'size': 'm', 'exclude': set(), 'min_tier': 2})
        self.led.set_kv('reviewescalate:x#5:abc123', '1')
        self.assertEqual(self.preference()[0]['min_tier'], 2)

    def test_gh_read_bypass_still_requires_a_strong_reader(self):
        self.prepare_gh_read('agy-gemini')
        self.cfg['platforms']['agy-gemini']['tier'] = 1
        self.tick().assert_not_called()
        self.assertEqual(ship._kv_json(self.led, 'review-wait:x#5')['state'], 'missing_tier')
        self.assertIsNone(self.led.get_kv(self.PIN_KEY))
        self.assertEqual(self.item()['state'], 'waiting')
        record = waits.load(self.led, 'x', 5)
        with mock.patch.object(self.ctx, 'gh', return_value=self.gh):
            self.assertFalse(waits._wake_capacity(self.ctx, 'x', self.item(), record)[0])
            self.cfg['platforms']['agy-gemini']['tier'] = 2
            self.assertTrue(waits._wake_capacity(self.ctx, 'x', self.item(), record)[0])

    def test_gh_read_item_keeps_the_preference_for_a_claude_that_can_read(self):
        self.prepare_gh_read('claude', 'agy-gemini')
        self.tick().assert_not_called()
        self.assertEqual(ship._kv_json(self.led, self.PIN_KEY)['at'], iso(NOW))
        self.assertEqual(self.preference()[0]['pin'], 'claude')
        self.refresh(claude=10)
        self.assertEqual(self.tick().call_args.args[4], 'claude')


class TestShip(unittest.TestCase):
    setUp = ShipTests.setUp
    item = ShipTests.item
    ship = ShipTests.ship
    same_head_setup = ShipTests.same_head_setup
    same_head_gate = ShipTests.same_head_gate
    same_head_counters = ShipTests.same_head_counters

    def test_retry_re_evaluates_gate_and_triggers_fresh_review_on_unchanged_head(self):
        rid = self.same_head_setup()
        self.led.update_run(rid, status='ended', outcome='launch failed: login')
        self.led.upsert_item('x', 5, state='needs_you', attempts=9)
        old = self.led.get_kv('review:x#5')
        with mock.patch.object(ship, '_vet_pr_dependencies', return_value=False) as gate:
            self.same_head_gate()
            gate.assert_called_once()
        sync.resume_item(self.led, 'x', 5)
        self.assertEqual(self.item()['state'], 'verifying')
        self.assertIsNone(self.led.get_kv('review:x#5'))
        self.assertFalse(self.led.get_kv('reviewfix:x#5:88:abc123:charged'))
        # An old run finishing late must not restore the pre-retry verdict.
        self.led.set_kv('review:x#5', old)
        with mock.patch.object(ship, '_vet_pr_dependencies', return_value=True) as gate:
            ping = self.ship()
            gate.assert_called_once()
        self.assertEqual(self.same_head_calls[-1][0], 'review')
        self.assertEqual(self.item()['state'], 'verifying')
        self.assertEqual(self.item()['attempts'], 0)
        self.assertFalse(any('Review keeps blocking' in str(c) for c in ping.call_args_list))

    def test_failed_same_head_fixes_do_not_spend_review_budget(self):
        from mahler import review
        rid = self.same_head_setup()
        self.assertEqual(len(review.window(self.led, "x", 5, 88)), 1)
        attempts = self.item()["attempts"]
        # Launch failure does not spend attempt or review budget.
        self.led.update_run(rid, status="ended", outcome="launch failed: login")
        self.same_head_gate()
        self.assertEqual(self.item()["attempts"], attempts)
        self.assertEqual(len(review.window(self.led, "x", 5, 88)), 1)
        self.assertEqual(self.item()["state"], "verifying")
        # Genuine fix failure spends fix attempt, but never adds review round.
        rid = self.led.last_run("x", 5, roles=("fix",))["id"]
        self.led.update_run(rid, status="ended", outcome="failed")
        self.same_head_gate()
        self.assertEqual(self.item()["attempts"], attempts + 1)
        self.assertEqual(len(review.window(self.led, "x", 5, 88)), 1)
        self.assertEqual(self.item()["state"], "verifying")

    def test_exhaustion_requires_completed_review_in_retry_cycle(self):
        rid = self.same_head_setup()
        self.led.update_run(rid, status='ended', outcome='failed')
        old = self.led.get_kv('review:x#5')
        sync.resume_item(self.led, 'x', 5)
        self.led.set_kv('fresh-rebuild:x#5', '1')
        self.led.set_kv('review:x#5', old)
        with mock.patch.object(self.ctx, 'gh', return_value=self.gh), \
                mock.patch.object(self.ctx, 'ping') as ping, \
                mock.patch.object(ship, '_start_review_run') as start:
            ship._review_exhausted(self.ctx, 'x', self.item(), 88,
                                   self.gh.pr_view(88), 'security blocker', 'm')
            self.assertEqual(self.item()['state'], 'verifying')
            ping.assert_not_called()
            start.assert_called_once()
            fresh = self.led.create_run(project='x', number=5, role='review',
                                        platform='claude', epoch=1)
            self.led.update_run(fresh, status='ended', outcome='REVIEW-FAIL')
            info = json.loads(old)
            info['run_id'] = fresh
            self.led.set_kv('review:x#5', json.dumps(info))
            ship._review_exhausted(self.ctx, 'x', self.item(), 88,
                                   self.gh.pr_view(88), 'security blocker', 'm')
            self.assertEqual(self.item()['state'], 'needs_you')
            ping.assert_called_once()


    def test_manual_ship_invalidates_blocking_review(self):
        rid = self.same_head_setup()
        self.led.update_run(rid, status="ended", outcome="failed")
        self.led.upsert_item("x", 5, state="needs_you", attempts=8)
        args = SimpleNamespace(item=("x", 5), pr=88, branch=None, holder="test", summary=None)
        with mock.patch.object(cli, "project_client", return_value=self.gh):
            self.assertEqual(cli.cmd_ship(args, self.cfg, self.led), 0)
        self.assertEqual(self.item()["state"], "verifying")
        self.assertEqual(self.item()["attempts"], 0)
        self.assertIsNone(self.led.get_kv("review:x#5"))
        self.assertIsNone(self.led.get_kv("reviewfix:x#5:88:abc123:run"))
        self.same_head_gate()
        self.assertEqual(self.same_head_calls[-1][0], "review")

    def test_fix_push_comment_posted_on_push_to_existing_pr(self):
        self.led.upsert_item("x", 5, pr=88, branch="mahler/snapshot/5-run1")
        self.gh.existing_pr = 88
        self.gh.head_sha = "1111111111111111111111111111111111111111"
        rid = self.led.create_run(project="x", number=5, role="fix", platform="claude", epoch=1)
        self.led.update_run(rid, status="ended", outcome="DONE fix the broken check")
        self.led.set_kv(f"fix-trigger:{rid}", "test_foo (failure)")
        with mock.patch.object(self.gh, "push_branch", return_value="2222222222222222222222222222222222222222"):
            with mock.patch.object(self.ctx, "gh", return_value=self.gh):
                ship._open_pr(self.ctx, "x", self.item(), self.gh, self.cfg["projects"]["x"])
        self.assertEqual(len(self.gh.comments), 1)
        c = self.gh.comments[0]
        self.assertTrue(c.startswith(gh_module.AGENT_MARK))
        self.assertIn("Fix run", c)
        self.assertIn("claude", c)
        self.assertIn("test_foo (failure)", c)
        self.assertIn("fix the broken check", c)
        self.assertIn("1111111111111111111111111111111111111111..2222222222222222222222222222222222222222", c)
        self.assertIn("file1.py", c)
        self.assertIn("git revert --no-edit 1111111111111111111111111111111111111111..2222222222222222222222222222222222222222", c)
        self.assertIn("/mahler park", c)

    def test_fix_push_comment_deduped(self):
        self.led.upsert_item("x", 5, pr=88, branch="mahler/snapshot/5-run1")
        self.gh.existing_pr = 88
        self.gh.head_sha = "1111111111111111111111111111111111111111"
        rid = self.led.create_run(project="x", number=5, role="fix", platform="claude", epoch=1)
        self.led.update_run(rid, status="ended", outcome="DONE fix the broken check")
        with mock.patch.object(self.gh, "push_branch", return_value="2222222222222222222222222222222222222222"):
            with mock.patch.object(self.ctx, "gh", return_value=self.gh):
                ship._open_pr(self.ctx, "x", self.item(), self.gh, self.cfg["projects"]["x"])
                ship._open_pr(self.ctx, "x", self.item(), self.gh, self.cfg["projects"]["x"])
        self.assertEqual(len(self.gh.comments), 1)

    def test_fix_push_comment_not_posted_without_push(self):
        self.led.upsert_item("x", 5, pr=88, branch="mahler/snapshot/5-run1")
        self.gh.existing_pr = 88
        self.gh.head_sha = "1111111111111111111111111111111111111111"
        rid = self.led.create_run(project="x", number=5, role="fix", platform="claude", epoch=1)
        self.led.update_run(rid, status="ended", outcome="DONE fix the broken check")
        with mock.patch.object(self.gh, "push_branch", return_value="1111111111111111111111111111111111111111"):
            with mock.patch.object(self.ctx, "gh", return_value=self.gh):
                ship._open_pr(self.ctx, "x", self.item(), self.gh, self.cfg["projects"]["x"])
        self.assertEqual(len(self.gh.comments), 0)

    def test_fix_push_comment_not_posted_for_build_run(self):
        self.led.upsert_item("x", 5, pr=88, branch="mahler/snapshot/5-run1")
        self.gh.existing_pr = 88
        self.gh.head_sha = "1111111111111111111111111111111111111111"
        rid = self.led.create_run(project="x", number=5, role="build", platform="claude", epoch=1)
        self.led.update_run(rid, status="ended", outcome="DONE implement feature")
        with mock.patch.object(self.gh, "push_branch", return_value="2222222222222222222222222222222222222222"):
            with mock.patch.object(self.ctx, "gh", return_value=self.gh):
                ship._open_pr(self.ctx, "x", self.item(), self.gh, self.cfg["projects"]["x"])
        self.assertEqual(len(self.gh.comments), 0)

    def test_fix_push_comment_posting_failure_is_harmless(self):
        self.led.upsert_item("x", 5, pr=88, branch="mahler/snapshot/5-run1")
        self.gh.existing_pr = 88
        self.gh.head_sha = "1111111111111111111111111111111111111111"
        rid = self.led.create_run(project="x", number=5, role="fix", platform="claude", epoch=1)
        self.led.update_run(rid, status="ended", outcome="DONE fix the broken check")
        with mock.patch.object(self.gh, "push_branch", return_value="2222222222222222222222222222222222222222"), \
                mock.patch.object(self.gh, "comment", side_effect=gh_module.GHError("comment api error")):
            with mock.patch.object(self.ctx, "gh", return_value=self.gh):
                ship._open_pr(self.ctx, "x", self.item(), self.gh, self.cfg["projects"]["x"])
        self.assertTrue(any("couldn't post fix-push comment on PR #88" in line for line in self.ctx.lines))
        self.assertEqual(self.item()["pr"], 88)

class ManualStepsShippingTests(unittest.TestCase):
    def test_ci_failure_pr_body_redacts_token_and_registered_secret(self):
        from mahler import redact
        registered = "registered-secret-value-789"
        redact.register(registered)
        self.addCleanup(redact._REGISTERED.discard, registered)
        ghp = "ghp_" + "c" * 36
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        led.upsert_item("x", 5, manual_steps=f"1. use {registered}")
        led.set_kv("pr-body:x#5", f"## Evidence\n{ghp}")
        gh = mock.Mock()
        updated = ship._apply_run_pr_body(led, "x", led.item("x", 5), 12, gh, {"body": "Fixes #5"})
        written = gh.pr_edit_body.call_args.args[1]
        for text in (written, updated["body"]):
            self.assertNotIn(ghp, text)
            self.assertNotIn(registered, text)
            self.assertEqual(text.count(redact.MARK), 2)

    def test_pr_body_forbidden_falls_back_to_comment_and_preserves_view(self):
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        led.upsert_item("x", 5)
        addition = "## Evidence\nPorted commits: abc"
        led.set_kv("pr-body:x#5", addition)
        gh = mock.Mock()
        gh.pr_edit_body.side_effect = gh_module.GHError("Resource not accessible by integration (HTTP 403)")
        view = {"body": "Original"}
        self.assertEqual(ship._apply_run_pr_body(led, "x", led.item("x", 5), 12, gh, view), view)
        gh.comment.assert_called_once_with(12, addition)
        self.assertIsNone(led.get_kv("pr-body:x#5"))

    def test_pr_body_other_errors_and_failed_comment_keep_pending(self):
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        led.upsert_item("x", 5)
        for edit_error, comment_error in (("HTTP 500", None), ("HTTP 403", "HTTP 500")):
            with self.subTest(edit_error=edit_error):
                led.set_kv("pr-body:x#5", "## Evidence\nDetails")
                gh = mock.Mock()
                gh.pr_edit_body.side_effect = gh_module.GHError(edit_error)
                if comment_error:
                    gh.comment.side_effect = gh_module.GHError(comment_error)
                with self.assertRaises(gh_module.GHError):
                    ship._apply_run_pr_body(led, "x", led.item("x", 5), 12, gh, {"body": ""})
                self.assertIsNotNone(led.get_kv("pr-body:x#5"))

    def test_forbidden_manual_steps_are_not_repeated_each_tick(self):
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        led.upsert_item("x", 5, manual_steps="None")
        gh = mock.Mock()
        gh.pr_edit_body.side_effect = gh_module.GHError("HTTP 403")
        for _ in range(2):
            ship._apply_run_pr_body(led, "x", led.item("x", 5), 12, gh, {"body": ""})
        gh.comment.assert_called_once()

    def test_stored_steps_survive_restart_and_replace_pr_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.db")
            led = Ledger(path)
            try:
                led.upsert_item("x", 5, manual_steps="1. Open https://example.com and tap Save.")
                led.set_kv("pr-body:x#5", "## Checks\nPassed\n\n## Manual steps for the owner\nNone")
            finally:
                led.close()
            led = Ledger(path)
            try:
                gh = mock.Mock()
                view = {"body": "Fixes #5\n\n## Manual steps for the owner\n1. Old action."}
                updated = ship._apply_run_pr_body(led, "x", led.item("x", 5), 12, gh, view)
                self.assertEqual(updated["body"].count("## Manual steps for the owner"), 1)
                self.assertIn("1. Open https://example.com and tap Save.", updated["body"])
                self.assertNotIn("Old action.", updated["body"])
                self.assertIn("## Checks\nPassed", updated["body"])
                self.assertIsNone(led.get_kv("pr-body:x#5"))
                gh.reset_mock()
                self.assertEqual(ship._apply_run_pr_body(
                    led, "x", led.item("x", 5), 12, gh, updated), updated)
                gh.pr_edit_body.assert_not_called()
                self.assertEqual(led.item("x", 5)["manual_steps"],
                                 "1. Open https://example.com and tap Save.")
            finally:
                led.close()


class SupersededDependabotGroupTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(':memory:', clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg['projects']['x'] = {'path': '/tmp', 'repo': 'x/y'}
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh = mock.Mock()
        self.views = {}
        self.gh.dependency_pr_view.side_effect = lambda n: self.views[n]

    def bot(self, n, group, eco="gradle", **kw):
        return {"number": n, "state": "OPEN", "isDraft": False, "isCrossRepository": False,
                "headRefName": f"dependabot/{eco}/{group}-{n}",
                "author": {"login": "dependabot[bot]"}, "url": f"https://x/pull/{n}",
                "body": f"Bumps the {group} group with 2 updates in the / directory.\n", **kw}

    def run_pass(self, *views):
        self.views = {v["number"]: v for v in views}
        self.gh.open_prs.return_value = [{"number": v["number"], "headRefName": v["headRefName"]}
                                         for v in views]
        ship._close_superseded_dependency_groups(self.ctx, 'x', self.gh)

    def test_older_group_pr_closed_with_tracking_issue(self):
        self.led.set_kv('dependency-issue:x:853', 'https://github.com/x/y/issues/851')
        self.led.upsert_item('x', 851, state='waiting')
        self.run_pass(self.bot(853, "android"), self.bot(900, "android"))
        self.gh.pr_close.assert_called_once()
        self.assertEqual(self.gh.pr_close.call_args.args[0], 853)
        self.assertIn("#900", self.gh.pr_close.call_args.args[1])
        self.gh.close_issue.assert_called_once()
        self.assertEqual(self.gh.close_issue.call_args.args[0], 851)

    def test_different_group_or_ecosystem_is_left_alone(self):
        self.run_pass(self.bot(853, "android"), self.bot(900, "ios"), self.bot(901, "android", eco="npm"))
        self.gh.pr_close.assert_not_called()
        self.gh.close_issue.assert_not_called()

    def test_shipped_tracking_item_issue_not_closed(self):
        self.led.set_kv('dependency-issue:x:853', 'https://github.com/x/y/issues/851')
        self.led.upsert_item('x', 851, state='shipped')
        self.run_pass(self.bot(853, "android"), self.bot(900, "android"))
        self.gh.pr_close.assert_called_once()
        self.gh.close_issue.assert_not_called()
