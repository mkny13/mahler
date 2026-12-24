import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import tests
from mahler import config, scheduler, tick
from mahler.ledger import Ledger, iso
from mahler.gh import GHError

NOW = datetime(2026, 9, 13, 12, 0, tzinfo=timezone.utc)

def proj(**over):
    pol = {"name": "mahler", "enabled": True, "repo": "mkny13/mahler", "path": "/tmp"}
    pol.update(over)
    return pol

class MaintenanceQueueTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.cfg = {"defaults": {}, "projects": {"mahler": proj()}}
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh_mock = mock.Mock()
        self.ctx._gh["mkny13/mahler"] = self.gh_mock
        
        # Make all passes NOT due
        for pass_name in config.MAINTENANCE_PASSES:
            self.led.set_maintenance_checkpoint("mahler", pass_name, last_filed_at=NOW)
        # Make security due
        self.led.set_maintenance_checkpoint("mahler", "security", 
                                            last_filed_at=NOW - timedelta(days=40))

    def make_health_due(self):
        self.led.set_maintenance_checkpoint(
            "mahler", "health", last_filed_at=NOW - timedelta(days=40),
            merged_since=25)

    def test_unrelated_pass_labels_do_not_block_maintenance(self):
        for number, label in enumerate(("pass:verify", "pass:other"), 90):
            self.led.upsert_item("mahler", number, labels=json.dumps([label]), state="ready")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.ensure_pass_label.assert_called_once_with("security")

    def test_never_filed_pass_precedes_older_checkpoints(self):
        self.cfg["projects"]["mahler"]["maintenance"] = {
            "passes": ["security"], "custom": {
                "parity": {"title": "Parity scan", "text": "Compare features."}}}
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.ensure_pass_label.assert_called_once_with("parity")

    def test_oldest_due_pass_wins_with_configured_order_for_ties(self):
        self.cfg["projects"]["mahler"]["maintenance"] = {
            "passes": ["security", "drift", "health"]}
        self.led.set_maintenance_checkpoint(
            "mahler", "drift", last_filed_at=NOW - timedelta(days=60))
        self.led.set_maintenance_checkpoint(
            "mahler", "health", last_filed_at=NOW - timedelta(days=60))
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.ensure_pass_label.assert_called_once_with("drift")

    def test_max_in_flight_allows_distinct_pass_then_blocks_at_limit(self):
        self.cfg["projects"]["mahler"]["maintenance"] = {"max_in_flight": 2}
        self.make_health_due()
        self.led.upsert_item("mahler", 90, labels=json.dumps(["pass:security"]),
                             state="ready")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.ensure_pass_label.assert_called_once_with("health")
        self.led.upsert_item("mahler", 91, title="Codebase Health & Refactoring Pass",
                             labels=json.dumps(["pass:health"]), state="working")
        next_ctx = scheduler.Ctx(self.cfg, self.led)
        next_ctx._gh["mkny13/mahler"] = self.gh_mock
        self.led.set_maintenance_checkpoint(
            "mahler", "drift", last_filed_at=NOW - timedelta(days=60))
        tick.queue_maintenance(next_ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()

    def test_max_in_flight_normalizes_invalid_values(self):
        self.assertEqual(config.maintenance_policy(self.cfg, "mahler")["max_in_flight"], 1)
        for value in (0, -1, True, 1.5, "2", None):
            with self.subTest(value=value):
                self.cfg["projects"]["mahler"]["maintenance"] = {"max_in_flight": value}
                with self.assertLogs("mahler.config", level="WARNING"):
                    self.assertEqual(config.maintenance_policy(self.cfg, "mahler")["max_in_flight"], 1)
        self.cfg["projects"]["mahler"]["maintenance"] = {"max_in_flight": 2}
        self.assertEqual(config.maintenance_policy(self.cfg, "mahler")["max_in_flight"], 2)

    def test_only_one_due_pass_files_and_other_waits_until_closed(self):
        self.make_health_due()
        before = {name: self.led.maintenance_checkpoint("mahler", name)
                  for name in config.MAINTENANCE_PASSES}
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()
        changed = [name for name, cp in before.items()
                   if self.led.maintenance_checkpoint("mahler", name) != cp]
        self.assertEqual(changed, ["security"])
        self.assertTrue(self.led.maintenance_due("mahler", "health"))

        # Re-entry before sync must also respect this tick's filing.
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()

        # Next tick's sync sees the open issue; health remains due.
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:security"]),
                             state="ready")
        next_ctx = scheduler.Ctx(self.cfg, self.led)
        next_ctx._gh["mkny13/mahler"] = self.gh_mock
        tick.queue_maintenance(next_ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()
        self.assertTrue(self.led.maintenance_due("mahler", "health"))

        self.led.set_state("mahler", 99, "done")
        tick.queue_maintenance(next_ctx, [proj()])
        self.assertEqual(self.gh_mock.create_issue.call_count, 2)
        self.assertIn("pass:health", self.gh_mock.create_issue.call_args.args[2])

    def test_multiple_due_dry_run_names_one_and_preserves_checkpoints(self):
        self.make_health_due()
        before = {name: self.led.maintenance_checkpoint("mahler", name)
                  for name in config.MAINTENANCE_PASSES}
        self.ctx.dry_run = True
        tick.queue_maintenance(self.ctx, [proj()])
        self.assertEqual(self.ctx.lines, ["mahler: queuing security pass"])
        self.gh_mock.create_issue.assert_not_called()
        self.assertEqual(before, {
            name: self.led.maintenance_checkpoint("mahler", name)
            for name in config.MAINTENANCE_PASSES})

    def test_filing_failure_allows_next_due_pass(self):
        self.make_health_due()
        before = self.led.maintenance_checkpoint("mahler", "security")
        self.gh_mock.create_issue.side_effect = [GHError("unavailable"), 100]
        tick.queue_maintenance(self.ctx, [proj()])
        self.assertEqual(self.gh_mock.create_issue.call_count, 2)
        self.assertEqual(before, self.led.maintenance_checkpoint("mahler", "security"))
        self.assertEqual(self.ctx.passes_filed, {"mahler"})
        self.assertIn("pass:health", self.gh_mock.create_issue.call_args.args[2])

    def test_one_filing_per_project(self):
        other = proj(name="other", repo="mkny13/other")
        self.cfg["projects"]["other"] = other
        other_gh = mock.Mock()
        self.ctx._gh["mkny13/other"] = other_gh
        tick.queue_maintenance(self.ctx, [proj(), other])
        self.gh_mock.create_issue.assert_called_once()
        other_gh.create_issue.assert_called_once()
        self.assertEqual(self.ctx.passes_filed, {"mahler", "other"})

    def test_every_pass_has_maintenance_text(self):
        # regression guard: tick.MAINTENANCE_TEXT[pass_name] is a plain dict
        # lookup with no default — a name in config.MAINTENANCE_PASSES without
        # a matching entry here would KeyError the first time it's due.
        for pass_name in config.MAINTENANCE_PASSES:
            self.assertIn(pass_name, tick.MAINTENANCE_TEXT)
            title, body = tick.MAINTENANCE_TEXT[pass_name]
            self.assertTrue(title)
            self.assertTrue(body)

    def test_docs_pass_files_actionable_review(self):
        self.led.set_maintenance_checkpoint(
            "mahler", "security", last_filed_at=NOW)
        self.led.set_maintenance_checkpoint(
            "mahler", "docs", last_filed_at=NOW - timedelta(days=40))

        tick.queue_maintenance(self.ctx, [proj()])

        self.gh_mock.ensure_pass_label.assert_called_once_with("docs")
        title, body, labels = self.gh_mock.create_issue.call_args.args
        self.assertEqual(title, "Documentation Accuracy & Onboarding Review")
        self.assertIn("README", body)
        self.assertIn("current code and CLI help", body)
        self.assertEqual(labels, ["type:chore", "size:l", "p2", "pass:docs"])

    def test_files_due_pass_and_resets(self):
        tick.queue_maintenance(self.ctx, [proj()])
        
        self.gh_mock.ensure_pass_label.assert_called_once_with("security")
        self.gh_mock.create_issue.assert_called_once()
        args, kwargs = self.gh_mock.create_issue.call_args
        self.assertEqual(args[0], "Security & Surface Area Audit")
        self.assertIn("type:chore", args[2])
        self.assertIn("pass:security", args[2])
        
        # Checkpoint is reset
        cp = self.led.maintenance_checkpoint("mahler", "security")
        self.assertEqual(iso(NOW), cp["last_filed_at"])

    def test_dry_run_never_files(self):
        self.ctx.dry_run = True
        tick.queue_maintenance(self.ctx, [proj()])
        
        self.gh_mock.create_issue.assert_not_called()
        self.gh_mock.ensure_pass_label.assert_not_called()
        
        # Checkpoint NOT reset
        cp = self.led.maintenance_checkpoint("mahler", "security")
        self.assertNotEqual(iso(NOW), cp["last_filed_at"])

    def test_due_but_already_open(self):
        # Open issue with pass:security
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:security"]), state="ready")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_due_but_in_cooldown(self):
        # Closed issue with pass:security, closed 5 days ago
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:security"]))
        self.led.set_state("mahler", 99, "done")
        # set_state overwrites state_changed_at, fix it:
        self.led.upsert_item("mahler", 99, state_changed_at=iso(NOW - timedelta(days=5)))
        
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_due_and_clear_of_cooldown(self):
        # Closed issue with pass:security, closed 20 days ago (cooldown default 14)
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:security"]))
        self.led.set_state("mahler", 99, "done")
        self.led.upsert_item("mahler", 99, state_changed_at=iso(NOW - timedelta(days=20)))
        
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()

    def test_not_due(self):
        self.led.set_maintenance_checkpoint("mahler", "security", 
                                            last_filed_at=NOW - timedelta(days=10))
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_pass_issue_carries_scope_label(self):
        """D20: when scope=label, the filed pass issue carries the project's
        scope_label so Mahler's sync recognises it as in-scope."""
        self.cfg = {"defaults": {}, "projects": {"mahler": proj(scope="label", scope_label="project-scope")}}
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh_mock = mock.Mock()
        self.ctx._gh["mkny13/mahler"] = self.gh_mock

        tick.queue_maintenance(self.ctx, [proj(scope="label", scope_label="project-scope")])

        self.gh_mock.create_issue.assert_called_once()
        args, kwargs = self.gh_mock.create_issue.call_args
        self.assertIn("project-scope", args[2])

    def test_pass_issue_no_scope_label_when_scope_all(self):
        """When scope=all, no scope_label is added to the pass issue: the
        label list is exactly the base set, nothing extra appended."""
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()
        args, kwargs = self.gh_mock.create_issue.call_args
        self.assertEqual(args[2], ["type:chore", "size:l", "p2", "pass:security"])

    def test_pass_with_undone_parent_is_skipped(self):
        """A pass item whose parent (e.g. a sub-issue split) isn't done yet
        blocks re-filing that pass, even though the pass item itself is done."""
        self.led.upsert_item("mahler", 50, state="ready")   # parent: not done
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:security"]),
                              parent=50)
        self.led.set_state("mahler", 99, "done")
        self.led.upsert_item("mahler", 99, state_changed_at=iso(NOW - timedelta(days=20)))

        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_one_pass_in_flight_blocks_all_passes(self):
        """D20: if any pass:* item is open, no new passes are filed."""
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:health"]), state="working")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_open_pass_blocks_different_pass(self):
        """An open pass:health blocks filing the due pass:security."""
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:health"]), state="ready")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_all_passes_done_allows_new_pass(self):
        """D20: only blocks while a pass is open; once all pass items are
        done, filing proceeds for due passes."""
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:health"]))
        self.led.set_state("mahler", 99, "done")
        self.led.upsert_item("mahler", 99, state_changed_at=iso(NOW - timedelta(days=20)))

        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()
        args, kwargs = self.gh_mock.create_issue.call_args
        self.assertIn("pass:security", args[2])

    def test_open_pass_blocks_dry_run_too(self):
        """The in-flight guard applies even in dry-run."""
        self.ctx.dry_run = True
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:health"]), state="working")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_due_but_open_issue_with_matching_title_and_no_pass_label(self):
        """An open type:goal item with a title matching a pass title but no
        pass:* label blocks filing a duplicate pass (issue #204)."""
        self.led.upsert_item("mahler", 57, title="Security & Surface Area Audit",
                              labels=json.dumps(["type:goal"]), state="ready")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_open_issue_with_matching_title_case_and_whitespace_blocks_pass(self):
        """Title matching handles case and whitespace normalization."""
        self.led.upsert_item("mahler", 57, title="  security & surface area audit  ",
                              labels=json.dumps(["type:goal", "mahler:parent"]), state="working")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_open_issue_with_matching_title_of_another_pass_blocks_all_passes(self):
        """D20: an open manual issue matching Codebase Health blocks the due security pass."""
        self.led.upsert_item("mahler", 58, title="Codebase Health & Refactoring Pass",
                              labels=json.dumps(["type:goal"]), state="ready")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_closed_issue_with_matching_title_respects_cooldown(self):
        """A completed issue with a matching title respects the cooldown window."""
        self.led.upsert_item("mahler", 57, title="Security & Surface Area Audit",
                              labels=json.dumps(["type:goal"]))
        self.led.set_state("mahler", 57, "done")
        self.led.upsert_item("mahler", 57, state_changed_at=iso(NOW - timedelta(days=5)))

        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_closed_issue_with_matching_title_past_cooldown_allows_filing(self):
        """A completed issue with a matching title past cooldown allows filing."""
        self.led.upsert_item("mahler", 57, title="Security & Surface Area Audit",
                              labels=json.dumps(["type:goal"]))
        self.led.set_state("mahler", 57, "done")
        self.led.upsert_item("mahler", 57, state_changed_at=iso(NOW - timedelta(days=20)))

        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()
        args, kwargs = self.gh_mock.create_issue.call_args
        self.assertIn("pass:security", args[2])

    def test_manual_pass_with_undone_parent_is_skipped(self):
        """A manual pass item whose parent is not done blocks re-filing that pass."""
        self.led.upsert_item("mahler", 50, state="ready")
        self.led.upsert_item("mahler", 57, title="Security & Surface Area Audit",
                              labels=json.dumps(["type:goal"]), parent=50)
        self.led.set_state("mahler", 57, "done")
        self.led.upsert_item("mahler", 57, state_changed_at=iso(NOW - timedelta(days=20)))

        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()


class ModelChangeGuidanceTests(unittest.TestCase):
    def setUp(self):
        MaintenanceQueueTests.setUp(self)
        self.cfg["projects"]["mahler"]["maintenance"] = {"passes": ["guidance"]}
        self.cfg["platforms"] = {"codex": {"kind": "codex", "model": "old"}}
        self.led.set_maintenance_checkpoint(
            "mahler", "guidance", last_filed_at=NOW - timedelta(days=2),
            merged_since=3)

    def change_model(self):
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()
        self.cfg["platforms"]["codex"]["model"] = "new"

    def test_extracts_enabled_base_defaults_and_preserves_claude_roles(self):
        self.assertEqual(tick.configured_default_models({"platforms": {
            "claude": {"kind": "claude", "build_model": "big", "sort_model": "small"},
            "codex": {"kind": "codex", "model": "default", "effort": "high"},
            "disabled": {"enabled": False, "model": "ignored"},
            "variant": {"slot": "codex", "model": "ignored"},
        }}), {"claude": {"build_model": "big", "sort_model": "small"},
              "codex": {"model": "default"}})

    def test_initial_snapshot_is_only_a_baseline(self):
        tick.queue_maintenance(self.ctx, [proj()])
        self.assertEqual(json.loads(self.led.get_kv("platform_default_models")),
                         {"codex": {"model": "old"}})
        self.assertIsNone(self.led.get_kv("platform_models_changed_at"))
        self.gh_mock.create_issue.assert_not_called()

    def test_change_files_early_resets_checkpoint_and_is_idempotent(self):
        self.change_model()
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()
        title, body, labels = self.gh_mock.create_issue.call_args.args
        self.assertIn("pass:guidance", labels)
        self.assertIn("platform default model update", body)
        self.assertIn("older models", body)
        self.assertEqual(self.led.get_kv("platform_models_changed_at"), iso(NOW))
        self.assertEqual(json.loads(self.led.get_kv("platform_default_models")),
                         {"codex": {"model": "new"}})
        self.assertEqual(self.led.maintenance_checkpoint("mahler", "guidance"),
                         {"last_filed_at": iso(NOW), "merged_since": 0})
        self.ctx.passes_filed.clear()
        self.led.clock = lambda: NOW + timedelta(days=1)
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()
        self.assertEqual(self.led.get_kv("platform_models_changed_at"), iso(NOW))

    def test_cooldown_defers_until_elapsed(self):
        self.change_model()
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:guidance"]),
                             state="done", state_changed_at=iso(NOW - timedelta(days=13)))
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()
        self.led.clock = lambda: NOW + timedelta(days=1)
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()

    def test_any_open_pass_defers_guidance(self):
        self.change_model()
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:security"]),
                             state="ready")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()
        self.led.set_state("mahler", 99, "done")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()

    def test_opt_out_and_disabled_maintenance(self):
        self.change_model()
        for policy in ({"passes": ["tests"]}, {"enabled": False}):
            with self.subTest(policy=policy):
                self.cfg["projects"]["mahler"]["maintenance"] = policy
                tick.queue_maintenance(self.ctx, [proj()])
                self.gh_mock.create_issue.assert_not_called()

    def test_projects_use_their_own_history(self):
        self.change_model()
        other = proj(name="other", repo="mkny13/other",
                     maintenance={"passes": ["guidance"]})
        self.cfg["projects"]["other"] = other
        other_gh = mock.Mock()
        self.ctx._gh["mkny13/other"] = other_gh
        # The other project has already reviewed guidance at the change time.
        self.led.set_maintenance_checkpoint("other", "guidance", last_filed_at=NOW)
        tick.queue_maintenance(self.ctx, [proj(), other])
        self.gh_mock.create_issue.assert_called_once()
        other_gh.create_issue.assert_not_called()
        self.cfg["platforms"]["codex"]["model"] = "newer"
        self.led.clock = lambda: NOW + timedelta(days=1)
        self.ctx.passes_filed.clear()
        tick.queue_maintenance(self.ctx, [proj(), other])
        self.assertEqual(self.gh_mock.create_issue.call_count, 2)
        other_gh.create_issue.assert_called_once()

    def test_failed_filing_retries_without_consuming_change(self):
        self.change_model()
        before = self.led.maintenance_checkpoint("mahler", "guidance")
        self.gh_mock.create_issue.side_effect = GHError("unavailable")
        tick.queue_maintenance(self.ctx, [proj()])
        self.assertEqual(self.led.maintenance_checkpoint("mahler", "guidance"), before)
        self.gh_mock.create_issue.side_effect = None
        tick.queue_maintenance(self.ctx, [proj()])
        self.assertEqual(self.gh_mock.create_issue.call_count, 2)


class EscapesQueueTests(unittest.TestCase):
    def setUp(self):
        MaintenanceQueueTests.setUp(self)
        self.led.set_maintenance_checkpoint("mahler", "security", last_filed_at=NOW)
        self.previous = NOW - timedelta(days=40)
        self.led.set_maintenance_checkpoint(
            "mahler", "escapes", last_filed_at=self.previous, merged_since=25)

    def test_slow_filing_keeps_consecutive_review_intervals_contiguous(self):
        self.cfg["projects"]["mahler"]["maintenance"] = {"passes": ["escapes"]}
        clock = mock.Mock(return_value=NOW)
        self.led.clock = clock

        def finish_request(*args):
            clock.return_value = NOW + timedelta(seconds=10)

        self.gh_mock.create_issue.side_effect = finish_request
        tick.queue_maintenance(self.ctx, [proj()])
        first_body = self.gh_mock.create_issue.call_args.args[1]
        self.assertIn(f"< closedAt <= {iso(NOW)}", first_body)
        self.assertEqual(self.led.maintenance_checkpoint("mahler", "escapes"),
                         {"last_filed_at": iso(NOW), "merged_since": 0})

        clock.return_value = NOW + timedelta(days=31)
        self.ctx.passes_filed.clear()
        self.gh_mock.create_issue.side_effect = None
        tick.queue_maintenance(self.ctx, [proj()])
        next_body = self.gh_mock.create_issue.call_args.args[1]
        self.assertIn(
            f"{iso(NOW)} < closedAt <= {iso(clock.return_value)}", next_body)

    def test_default_brief_interval_and_reset(self):
        policy = config.maintenance_policy(self.cfg, "mahler")
        self.assertTrue(policy["enabled"])
        self.assertIn("escapes", policy["passes"])
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.ensure_pass_label.assert_called_once_with("escapes")
        title, body, labels = self.gh_mock.create_issue.call_args.args
        self.assertEqual(title, "Escaped-Bug Gate Improvement Review")
        self.assertEqual(labels, ["type:chore", "size:l", "p2", "pass:escapes"])
        for fragment in (
            "Inspect only `type:bug` issues closed", "paginate results",
            "Group source bugs", "escape cause / failure class",
            "existing open and closed", "Reuse and link existing adequate work",
            "one proposed mechanical-check issue per uncovered class",
            "linking every source bug", "acceptance check", "no feasible mechanical check",
            f"{iso(self.previous)} < closedAt <= {iso(NOW)}",
            "previous escapes pass filing checkpoint",
        ):
            self.assertIn(fragment, body)
        self.assertEqual(self.led.maintenance_checkpoint("mahler", "escapes"),
                         {"last_filed_at": iso(NOW), "merged_since": 0})
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()

    def test_first_pass_has_bounded_history(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        self.ctx.led = led
        for name in config.MAINTENANCE_PASSES:
            if name != "escapes":
                led.set_maintenance_checkpoint("mahler", name, last_filed_at=NOW)
        tick.queue_maintenance(self.ctx, [proj()])
        body = self.gh_mock.create_issue.call_args.args[1]
        self.assertIn("First pass: no prior checkpoint", body)
        self.assertIn(f"{iso(NOW - timedelta(days=30))} < closedAt <= {iso(NOW)}", body)

    def test_explicit_pass_list_opts_out(self):
        self.cfg["projects"]["mahler"]["maintenance"] = {"passes": ["tests"]}
        self.assertNotIn("escapes", config.maintenance_policy(self.cfg, "mahler")["passes"])
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_cadence_and_volume(self):
        for days, merged, expected in ((29, 0, False), (30, 0, True),
                                       (13, 19, False), (13, 20, True)):
            with self.subTest(days=days, merged=merged):
                self.ctx.passes_filed.clear()
                self.gh_mock.reset_mock()
                self.led.set_maintenance_checkpoint(
                    "mahler", "escapes", last_filed_at=NOW - timedelta(days=days),
                    merged_since=merged)
                tick.queue_maintenance(self.ctx, [proj()])
                self.assertEqual(self.gh_mock.create_issue.called, expected)
                if expected:
                    self.assertEqual(self.led.maintenance_checkpoint("mahler", "escapes"),
                                     {"last_filed_at": iso(NOW), "merged_since": 0})

    def test_failure_preserves_interval_for_retry(self):
        before = self.led.maintenance_checkpoint("mahler", "escapes")
        self.gh_mock.create_issue.side_effect = GHError("unavailable")
        tick.queue_maintenance(self.ctx, [proj()])
        self.assertEqual(before, self.led.maintenance_checkpoint("mahler", "escapes"))

    def test_cooldown_and_in_flight(self):
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:escapes"]),
                             state="working")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()
        self.led.upsert_item("mahler", 99, state="done",
                             state_changed_at=iso(NOW - timedelta(days=13)))
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()
        self.led.upsert_item("mahler", 99, state_changed_at=iso(NOW - timedelta(days=14)))
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()


class GateCoverageQueueTests(unittest.TestCase):
    def setUp(self):
        MaintenanceQueueTests.setUp(self)
        # Simulate an existing project when this new default pass first arrives.
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.ctx.led = self.led
        for name in config.MAINTENANCE_PASSES:
            if name != "gate-coverage":
                self.led.set_maintenance_checkpoint("mahler", name, last_filed_at=NOW)

    def test_default_first_run_brief_scope_and_checkpoint(self):
        policy = config.maintenance_policy(self.cfg, "mahler")
        self.assertTrue(policy["enabled"])
        self.assertIn("gate-coverage", policy["passes"])
        self.assertTrue(self.led.maintenance_due("mahler", "gate-coverage", policy=policy))
        self.cfg["projects"]["mahler"].update(scope="label", scope_label="project-scope")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.ensure_pass_label.assert_called_once_with("gate-coverage")
        title, body, labels = self.gh_mock.create_issue.call_args.args
        self.assertEqual(title, "Shipped-Artifact Gate Coverage Audit")
        for instruction in (
            "Inventory every artifact/target", "effective project `verify`",
            "| Artifact/target | verify | PR CI | release-only |",
            "exact command and file/workflow path", "path filters and conditions",
            "unknown", "one deduplicated", "reuse and link an existing issue",
            "linked back to this audit", "acceptance check",
            "Never edit `~/.mahler/config.toml`", "owner\ndecision",
            "do not automatically\nchange workflows", "non-applicability",
        ):
            with self.subTest(instruction=instruction):
                self.assertIn(instruction, body)
        self.assertEqual(labels, ["type:chore", "size:l", "p2",
                                  "pass:gate-coverage", "project-scope"])
        self.assertEqual(self.led.maintenance_checkpoint("mahler", "gate-coverage"),
                         {"last_filed_at": iso(NOW), "merged_since": 0})
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()

    def test_explicit_pass_list_opts_out(self):
        self.cfg["projects"]["mahler"]["maintenance"] = {"passes": ["tests"]}
        self.assertNotIn("gate-coverage", config.maintenance_policy(self.cfg, "mahler")["passes"])
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_cadence_and_throughput(self):
        for days, merged, expected in ((29, 0, False), (30, 0, True),
                                       (13, 19, False), (13, 20, True)):
            with self.subTest(days=days, merged=merged):
                self.ctx.passes_filed.clear()
                self.gh_mock.reset_mock()
                self.led.set_maintenance_checkpoint(
                    "mahler", "gate-coverage", last_filed_at=NOW - timedelta(days=days),
                    merged_since=merged)
                tick.queue_maintenance(self.ctx, [proj()])
                self.assertEqual(self.gh_mock.create_issue.called, expected)

    def test_completed_audit_cooldown(self):
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:gate-coverage"]),
                             state="done", state_changed_at=iso(NOW - timedelta(days=13)))
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()
        self.led.upsert_item("mahler", 99, state_changed_at=iso(NOW - timedelta(days=14)))
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()

    def test_open_audit_blocks_first_run(self):
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:tests"]), state="ready")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_tests_brief_checks_upstream_contracts(self):
        self.cfg["projects"]["mahler"]["maintenance"] = {"passes": ["tests"]}
        self.led.set_maintenance_checkpoint("mahler", "tests", last_filed_at=NOW - timedelta(days=30))
        tick.queue_maintenance(self.ctx, [proj()])
        body = self.gh_mock.create_issue.call_args.args[1]
        self.assertIn("fixtures hand-written to match the decoder rather than recorded from the real upstream service", body)
        self.assertIn("no scheduled check that upstream API shapes still match", body)


class CustomMaintenanceQueueTests(unittest.TestCase):
    """Custom definitions share the built-in D20 queue contract."""
    def setUp(self):
        MaintenanceQueueTests.setUp(self)
        # Replace the fixture's due security pass with a custom equivalent.
        self.cfg["projects"]["mahler"]["maintenance"] = {
            "passes": [], "custom": {"parity": {
                "title": "macOS/Android parity scan", "text": "Compare features.\nFile gaps."}}}

    def test_custom_issue_content_scope_and_checkpoint_reset(self):
        self.cfg["projects"]["mahler"].update(scope="label", scope_label="couch-tour")
        self.led.set_maintenance_checkpoint("mahler", "parity",
                                           last_filed_at=NOW - timedelta(days=31), merged_since=7)
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.ensure_pass_label.assert_called_once_with("parity")
        self.gh_mock.create_issue.assert_called_once_with(
            "macOS/Android parity scan", "Compare features.\nFile gaps.",
            ["type:chore", "size:l", "p2", "pass:parity", "couch-tour"])
        self.assertEqual(self.led.maintenance_checkpoint("mahler", "parity"),
                         {"last_filed_at": iso(NOW), "merged_since": 0})
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()

    def test_custom_throughput_trigger_uses_effective_passes(self):
        self.led.set_maintenance_checkpoint("mahler", "parity",
                                           last_filed_at=NOW - timedelta(days=15), merged_since=19)
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()
        pol = config.maintenance_policy(self.cfg, "mahler")
        self.led.event("shipped", "mahler", 1, passes=pol["passes"])
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()

    def test_custom_title_dedupe_and_completion_cooldown(self):
        self.led.upsert_item("mahler", 99, title="  MACOS/ANDROID PARITY SCAN  ", state="ready")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()
        self.led.set_state("mahler", 99, "done")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()
        self.led.upsert_item("mahler", 99, state_changed_at=iso(NOW - timedelta(days=15)))
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()

    def test_builtin_in_flight_blocks_custom(self):
        self.led.upsert_item("mahler", 99, labels=json.dumps(["pass:security"]), state="ready")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_custom_title_in_flight_blocks_builtin(self):
        self.cfg["projects"]["mahler"]["maintenance"]["passes"] = ["security"]
        self.led.upsert_item("mahler", 99, title="macOS/Android parity scan", state="ready")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_invalid_project_entry_does_not_block_other_project(self):
        self.cfg["projects"]["mahler"]["maintenance"]["custom"] = {"broken": {"title": 2}}
        other = proj(name="other", repo="mkny13/other", maintenance={
            "passes": [], "custom": {"parity": {"title": "Other scan", "text": "Other text"}}})
        self.cfg["projects"]["other"] = other
        other_gh = mock.Mock()
        self.ctx._gh["mkny13/other"] = other_gh
        with self.assertLogs("mahler.config", level="WARNING"):
            tick.queue_maintenance(self.ctx, [proj(), other])
        self.gh_mock.create_issue.assert_not_called()
        other_gh.create_issue.assert_called_once_with(
            "Other scan", "Other text", ["type:chore", "size:l", "p2", "pass:parity"])


class LessonsPassTests(unittest.TestCase):
    def setUp(self):
        EscapesQueueTests.setUp(self)
        self.led.set_maintenance_checkpoint("mahler", "escapes", last_filed_at=NOW)
        self.led.set_maintenance_checkpoint("mahler", "lessons",
                                            last_filed_at=NOW - timedelta(days=40), merged_since=25)

    def test_inventory_uses_all_authorized_accounts_only(self):
        from tests.test_lessons import _lesson

        safe = [{"name": "lesson-a", "hash": "abc"}]
        # A recent cite exists only on the second routing account. Older
        # citations on the first account must not hide it either.
        for run, project, account, days in (
                (1, "mahler", "work", 1),
                (2, "mahler", "personal", 35),
                (3, "other", "personal", 0),
                (4, "mahler", "unconfigured", 0)):
            self.led.clock = lambda days=days: NOW - timedelta(days=days)
            self.led.record_lesson_exposure(project, account, run, safe)
            self.led.record_lesson_citations(project, account, run, ["lesson-a"])
        self.led.clock = lambda: NOW
        fixtures = {"lesson-a": _lesson("2026-07-01", "2026-07-01", mid="3a46166e70883125")}
        for accounts, state, days, count in (
                (["personal", "work"], "active", 1, 2),
                (["work", "personal"], "active", 1, 2),
                (["unused", "work"], "active", 1, 1),
                (["personal"], "archive-eligible", 35, 1),
                (["unused"], "archive-eligible", 74, 0)):
            with self.subTest(accounts=accounts):
                self.cfg["projects"]["mahler"]["accounts"] = accounts
                self.ctx.passes_filed.clear()
                self.led.set_maintenance_checkpoint(
                    "mahler", "lessons", last_filed_at=NOW - timedelta(days=40))
                with mock.patch("mahler.lessons.read_base", return_value=fixtures) as read:
                    tick.queue_maintenance(self.ctx, [proj()])
                read.assert_called_once_with("/tmp", "origin/main")
                body = self.gh_mock.create_issue.call_args.args[1]
                self.assertIn(f"state={state} unused_days={days} cited_runs={count}", body)

    def test_exactly_one_builtin_and_omittable(self):
        self.assertEqual(config.MAINTENANCE_PASSES.count("lessons"), 1)
        self.cfg["projects"]["mahler"]["maintenance"] = {"passes": ["security"]}
        self.assertNotIn("lessons", config.maintenance_policy(self.cfg, "mahler")["passes"])

    def test_files_with_scope_label_and_resets_checkpoint(self):
        self.cfg["projects"]["mahler"].update(scope="label", scope_label="area:x")
        tick.queue_maintenance(self.ctx, [proj()])
        title, body, labels = self.gh_mock.create_issue.call_args.args
        self.assertEqual(title, "Repo Lesson Curation & Gate Promotion")
        self.assertEqual(labels, ["type:chore", "size:l", "p2", "pass:lessons", "area:x"])
        for needle in ("skills-archive/_snapshots", "Never delete", "lesson-gate:<project>",
                       "Proposal only (D39)", "Lesson inventory"):
            self.assertIn(needle, body)
        self.assertEqual(self.led.maintenance_checkpoint("mahler", "lessons")["merged_since"], 0)

    def test_one_open_pass_blocks(self):
        self.led.upsert_item("mahler", 5, labels=json.dumps(["pass:docs"]), state="ready")
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

    def test_cooldown_blocks(self):
        self.led.upsert_item("mahler", 6, labels=json.dumps(["pass:lessons"]), state="done")
        self.led.con.execute("UPDATE items SET state_changed_at=? WHERE number=6",
                             (iso(NOW - timedelta(days=3)),))
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()


if __name__ == "__main__":
    unittest.main()
