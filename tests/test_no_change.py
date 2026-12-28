"""No-PR claim lifecycle: isolated ledger and fake external side effects."""

import copy
import json
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

import tests
from mahler import config, finalize, no_change, router, scheduler, ship, waits
from mahler.console import state
from mahler.gh import GHError
from mahler.ledger import Ledger, iso


class ClaimTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["x"] = {"repo": "x/y", "path": tmp.name, "base": "release"}
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        self.led.upsert_item("x", 5, state="verifying", title="claim", sorted_at=iso(self.led.now()))
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.comments = []
        self.closed = False
        self.gh = mock.Mock()
        self.gh.issue_body.return_value = ""
        self.gh.issue_comments.side_effect = lambda n: [{"body": c} for c in self.comments]
        self.gh.comment.side_effect = lambda n, body: self.comments.append(body)
        self.gh.issue_state.side_effect = lambda n: "CLOSED" if self.closed else "OPEN"
        self.gh.close_issue.side_effect = lambda n: setattr(self, "closed", True)
        for target, name, value in ((self.ctx, "gh", self.gh),
                                     (no_change, "fetched_base", "base"),
                                     (self.ctx, "ping", None)):
            patch = mock.patch.object(target, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        self.record = {"mode": "claim", "claim_run": 1, "base_sha": "base",
                       "evidence": "source already implements issue", "build_evidence": "tests pass",
                       "human_checks": [], "phase": "waiting", "inconclusive": 0}
        self.save()

    def save(self):
        no_change.save(self.led, "x", 5, self.record)

    def read(self):
        return no_change.read(self.led, "x", 5)

    def advance(self):
        ship._ship_item(self.ctx, "x", self.led.item("x", 5))

    def verdict(self, verdict="pass", checks=None):
        self.record.update(phase="verdict", verdict=verdict, run_id=2,
                           review_evidence=["module.py:12 satisfies acceptance; test suite passed"],
                           human_checks=checks or [])
        self.save()

    def ending(self, text, verb="REVIEW-PASS", epoch=1, run_id=2):
        self.record.update(phase="reviewing", run_id=2, epoch=1)
        self.save()
        return finalize.Ending(self.ctx, {"id": run_id, "epoch": epoch,
                    "project": "x", "number": 5, "platform": "claude"},
                    self.led.item("x", 5), self.ctx.policy("x"), {}, "claude", verb,
                    text, None, verb)

    def test_followup_for_merged_pr_body_passes_as_moot(self):
        self._claim_checks([{"kind": "pr_metadata_moot", "pr": 854,
                             "text": "PR #854 body lacks Supersedes #849"}])
        self.gh.pr_view.return_value = {"state": "MERGED", "body": "Missing reference"}
        self.advance()
        self.advance()
        self.assertEqual(self.read()["phase"], "done")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        self.gh.close_issue.assert_called_once_with(5)
        self.gh.pr_view.assert_called_once_with(854)
        self.assertIn("moot", self.comments[0])

    def test_metadata_claim_requires_merged_pr(self):
        for state in ("OPEN", "CLOSED", ""):
            with self.subTest(state=state):
                self.gh.pr_view.return_value = {"state": state}
                failed, lines = no_change._verify_checks(self.gh, "base", [
                    {"kind": "pr_metadata_moot", "pr": 854, "text": "PR body lacks X"}])
                self.assertTrue(failed)
                self.assertIn("FAILED", lines[0])

    def test_pass_closes_once_without_shipping_or_attempts(self):
        self.verdict()
        with mock.patch.object(ship, "_open_pr") as pr:
            self.advance()
            self.advance()
        pr.assert_not_called()
        self.assertEqual(self.led.item("x", 5)["state"], "done")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        self.assertEqual(len(self.comments), 1)
        self.gh.close_issue.assert_called_once_with(5)
        self.assertEqual(self.led.con.execute("SELECT count(*) FROM release_items").fetchone()[0], 0)

    def _claim_checks(self, checks):
        e = self.ending(json.dumps({"mode": "claim", "evidence": ["source ok"], "human_checks": [],
                                    "conductor_checks": checks}))
        no_change.finish(e)

    def test_github_only_criteria_pass_when_conductor_verifies_ci_and_pr(self):
        checks = [{"kind": "base_ci", "text": "CI green on main"},
                  {"kind": "pr_merged", "pr": 7, "text": "PR 7 merged"}]
        self._claim_checks(checks)
        self.assertEqual(self.read()["conductor_checks"], checks)
        self.gh.base_checks.return_value = [{"name": "t", "status": "COMPLETED", "conclusion": "SUCCESS"}]
        self.gh.pr_view.return_value = {"state": "MERGED", "body": "b"}
        self.advance()
        self.advance()
        self.assertEqual(self.led.item("x", 5)["state"], "done")
        self.gh.pr_view.assert_called_with(7)
        self.assertIn("Conductor-verified", self.comments[0])

    def test_pr_criterion_false_is_rejected_not_accepted(self):
        self._claim_checks([{"kind": "pr_merged", "pr": 7, "text": "PR 7 merged"}])
        self.gh.pr_view.return_value = {"state": "CLOSED", "body": ""}
        self.advance()
        self.assertEqual(self.read()["phase"], "rejected")
        self.gh.close_issue.assert_not_called()

    def test_unverifiable_free_text_check_cannot_pass(self):
        e = self.ending(json.dumps({"mode": "claim", "evidence": ["x"], "human_checks": [],
                                    "conductor_checks": ["PR body mentions foo"]}))
        no_change.finish(e)
        self.assertEqual(self.read()["phase"], "waiting")
        self.gh.close_issue.assert_not_called()

    def test_conductor_check_fails_when_base_ci_red_and_is_not_ci_failed(self):
        from mahler import failures
        e = self.ending(json.dumps({"mode": "claim", "evidence": ["source ok"], "human_checks": [],
                                    "conductor_checks": [{"kind": "base_ci", "text": "CI green on main"}]}))
        no_change.finish(e)
        self.gh.base_checks.return_value = [{"name": "t", "status": "COMPLETED", "conclusion": "FAILURE"}]
        with mock.patch.object(finalize, "retry_or_fail") as retry:
            self.advance()
        self.assertEqual(self.read()["phase"], "rejected")
        self.gh.close_issue.assert_not_called()
        self.assertEqual(failures.failure_class(retry.call_args[0][4]), "review_rejected")

    def test_rejection_reason_is_review_rejected_even_if_evidence_mentions_ci(self):
        from mahler import failures
        self.verdict("fail")
        self.record["review_evidence"] = ["CI on main is red"]
        self.save()
        with mock.patch.object(finalize, "retry_or_fail") as retry:
            self.advance()
        self.assertEqual(failures.failure_class(retry.call_args[0][4]), "review_rejected")

    def test_github_facts_collected_for_reviewer(self):
        self.gh.base_checks.return_value = [{"name": "t", "status": "COMPLETED", "conclusion": "SUCCESS"}]
        facts = no_change.github_facts(self.gh, "release")
        self.assertIn("success", facts.lower())

    def test_fail_charges_once_and_returns_to_build(self):
        self.verdict("fail")
        self.advance()
        self.advance()
        self.assertEqual(self.read()["phase"], "rejected")
        self.assertEqual(self.led.item("x", 5)["attempts"], 1)
        self.assertEqual(self.led.item("x", 5)["state"], "ready")
        self.assertIn("module.py:12", self.comments[0])
        self.gh.close_issue.assert_not_called()

    def test_failed_review_waits_uncharged_while_issue_drafts_are_unfiled(self):
        """An audit whose only output is issues has no PR, so review_gate never sees it
        (mahler#2441)."""
        drafts = {"F1": {"title": "Finding F1", "body": "Details."}}
        self.led.set_kv("issue-drafts:x#5", json.dumps({"drafts": drafts}))
        self.record["practices_evidence"] = ["from the discarded review"]
        self.verdict("fail")
        self.advance()
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"]), ("waiting", 0))
        wait = waits.load(self.led, "x", 5)
        self.assertEqual((wait["cause"], wait["resume"]), ("issue_drafts", "verifying"))
        self.assertIn("F1", wait["reason"])
        self.assertIsNone(self.led.lease("x", 5))
        self.assertEqual(self.read()["phase"], "waiting")
        for field in ("verdict", "run_id", "practices_evidence"):
            self.assertNotIn(field, self.read())

        # Once the draft has its issue, the same claim gets a fresh review ...
        drafts["F1"]["url"] = "https://github.com/x/y/issues/9"
        self.led.set_kv("issue-drafts:x#5", json.dumps({"drafts": drafts}))
        waits.recheck(self.ctx, "x")
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        with mock.patch.object(ship, "_review_route", return_value=(None, "m", set())), \
                mock.patch.object(no_change.router, "capacity_recovery", return_value=(True, None, None)), \
                mock.patch.object(no_change.router, "pick_for_project", return_value=("claude", [])), \
                mock.patch.object(ship, "start", return_value=True) as start:
            self.advance()
        start.assert_called_once()
        self.assertEqual(start.call_args.args[3], "review")

        # ... and a failure reached with the links in hand is charged as usual.
        self.verdict("fail")
        self.advance()
        self.assertEqual(self.read()["phase"], "rejected")
        self.assertEqual(self.led.item("x", 5)["attempts"], 1)

    def test_optional_observation_is_durable_and_non_gating(self):
        self.verdict(checks=["Verify on owner's phone"])
        self.advance()
        self.advance()
        self.assertEqual(self.read()["human_checks"], ["Verify on owner's phone"])
        self.assertEqual(self.read()["phase"], "done")
        self.assertEqual(self.led.item("x", 5)["state"], "done")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        self.gh.close_issue.assert_called_once()

    def test_invalid_verdicts_are_bounded_without_build_attempts(self):
        for text in ('', 'no findings', '{}', '[]', '{"mode":"claim","evidence":[],"human_checks":[]}',
                     '{"mode":"claim","evidence":["x"],"human_checks":"none"}'):
            with self.subTest(text=text):
                e = self.ending(text)
                e.run['id'] = 20 + self.record['inconclusive']
                self.record['run_id'] = e.run['id']
                self.save()
                no_change.finish(e)
                self.record = self.read()
                self.assertEqual(self.record["phase"], "waiting")
        self.advance()
        self.advance()
        self.assertEqual(self.read()["phase"], "exhausted")
        self.assertEqual(self.led.item("x", 5)["state"], "waiting")
        self.assertEqual(json.loads(self.led.get_kv("wait:x#5"))["cause"], "review_inconclusive")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        self.ctx.ping.assert_not_called()

    def test_run_and_epoch_fence_and_replayed_verdict(self):
        payload = json.dumps({"mode": "claim", "evidence": ["a.py:4"], "human_checks": []})
        for run_id, epoch in ((3, 1), (2, 2)):
            e = self.ending(payload, run_id=run_id, epoch=epoch)
            no_change.finish(e)
            self.assertEqual(self.read()["phase"], "reviewing")
        e = self.ending(payload)
        no_change.finish(e)
        no_change.finish(e)
        self.assertEqual(self.read()["phase"], "verdict")
        self.assertEqual(self.read()["inconclusive"], 0)

    def test_base_drift_discards_verdict_and_launches_new_review(self):
        self.verdict()
        with mock.patch.object(no_change, "fetched_base", return_value="new-base"), \
                mock.patch.object(no_change.router, "capacity_recovery", return_value=(False, None, None)):
            self.advance()
        self.assertEqual(self.read()["phase"], "waiting")
        self.assertEqual(self.read()["base_sha"], "new-base")
        self.assertNotIn("verdict", self.read())
        self.gh.comment.assert_not_called()
        self.gh.close_issue.assert_not_called()

    def test_capacity_waits_and_launch_reuses_independent_route(self):
        with mock.patch.object(ship, "_review_route", return_value=(None, "m", {"builder"})), \
                mock.patch.object(no_change.router, "capacity_recovery",
                                  return_value=(["reviewer"], None, self.led.now() + timedelta(hours=1))), \
                mock.patch.object(ship, "start") as start:
            self.advance()
            self.advance()
            start.assert_not_called()
        self.assertEqual(self.read()["inconclusive"], 0)
        with mock.patch.object(ship, "_review_route", return_value=(None, "m", {"builder"})), \
                mock.patch.object(no_change.router, "capacity_recovery", return_value=(True, None, None)), \
                mock.patch.object(no_change.router, "pick_for_project", return_value=("reviewer", [])) as pick, \
                mock.patch.object(ship, "start") as start:
            self.advance()
        self.assertEqual(pick.call_args.kwargs["exclude"], {"builder"})
        self.assertEqual(start.call_args.args[2]["claim_base_sha"], "base")
        self.assertEqual(start.call_args.args[3:5], ("review", "reviewer"))
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)

    def test_capacity_backoff_is_visible_and_cleared_on_launch(self):
        retry = self.led.now() + timedelta(hours=1)
        reasons = ["reviewer: hard (backing off)", "builder: excluded"]
        with mock.patch.object(ship, "_review_route", return_value=(None, "m", {"builder"})), \
                mock.patch.object(router, "capacity_recovery", return_value=(["reviewer"], retry, retry)), \
                mock.patch.object(router, "pick_for_project", return_value=(None, reasons)), \
                mock.patch.object(self.ctx, "say") as say, \
                mock.patch.object(ship, "start") as start:
            self.advance()
        start.assert_not_called()
        self.assertIn("no-change claim — review waiting: " + "; ".join(reasons),
                      "\n".join(call.args[0] for call in say.call_args_list))
        wait = json.loads(self.led.get_kv("review-wait:x#5"))
        self.assertEqual(wait["state"], "capacity_wait")
        self.assertEqual(wait["retry_at"], iso(retry))
        item = self.led.item("x", 5)
        self.assertIn("conductor (no-change claim)", router.lease_label(self.led, self.led.lease("x", 5)))
        text = state.capacity_wait_text(self.led, "x", item, self.led.now())
        self.assertIn("no-change claim: review waiting for capacity", text)
        self.assertIn(retry.astimezone().strftime("%H:%M"), text)
        self.assertIn(text, state._verification_wait(self.led, "x", item, self.led.now())[0])
        self.led.set_kv("review-pinged:x#5", "previous")
        with mock.patch.object(ship, "_review_route", return_value=(None, "m", {"builder"})), \
                mock.patch.object(router, "capacity_recovery", return_value=(["reviewer"], None, None)), \
                mock.patch.object(router, "pick_for_project", return_value=("reviewer", [])), \
                mock.patch.object(ship, "start", return_value=True):
            self.advance()
        self.assertFalse(self.led.get_kv("review-wait:x#5"))
        self.assertFalse(self.led.get_kv("review-pinged:x#5"))

    def test_missing_reviewer_wait_wakes_using_claim_route(self):
        with mock.patch.object(ship, "_review_route", return_value=(None, "m", {"builder"})), \
                mock.patch.object(router, "capacity_recovery", return_value=([], None, None)), \
                mock.patch.object(router, "pick_for_project",
                                  return_value=(None, ["builder: excluded"])) as pick, \
                mock.patch.object(self.ctx, "say") as say:
            self.advance()
        self.assertIn("no-change claim — review waiting: builder: excluded",
                      "\n".join(call.args[0] for call in say.call_args_list))
        self.assertEqual(json.loads(self.led.get_kv("review-wait:x#5"))["state"], "missing_tier")
        self.assertEqual(self.led.item("x", 5)["state"], "waiting")
        wait = waits.load(self.led, "x", 5)
        self.led.set_kv("reviewescalate:x#5:base", "1")
        with mock.patch.object(ship, "_review_route", return_value=(None, "m", {"builder"})) as route, \
                mock.patch.object(router, "pick_for_project", return_value=("reviewer", [])) as pick:
            ready, _ = waits._wake_capacity(self.ctx, "x", self.led.item("x", 5), wait)
        self.assertTrue(ready)
        route.assert_called_once()
        self.assertEqual(route.call_args.args[3], "base")
        self.assertEqual(pick.call_args.kwargs["exclude"], {"builder"})
        self.assertEqual(pick.call_args.kwargs["min_tier"], 2)
        self.gh.pr_view.assert_not_called()
        self.assertFalse(self.led.get_kv("review-wait:x#5"))

    def test_full_slots_record_claim_wait(self):
        self.cfg["concurrency"]["total"] = 0
        with mock.patch.object(router, "capacity_recovery", return_value=(["reviewer"], None, None)), \
                mock.patch.object(self.ctx, "say") as say:
            self.advance()
        self.assertIn("no-change claim — review waiting: every run slot is busy",
                      "\n".join(call.args[0] for call in say.call_args_list))
        self.assertEqual(json.loads(self.led.get_kv("review-wait:x#5"))["state"], "capacity_wait")

    def test_inline_status_is_counted_against_reviewer(self):
        verb, rest = finalize._log_status_line({"final": "Reviewed it and STATUS: REVIEW-PASS.", "last_text": ""})
        e = self.ending(rest, verb=verb)
        no_change.finish(e)
        self.assertEqual(self.read()["inconclusive"], 1)
        seen = json.loads(self.led.get_kv("reviewinconclusive:x#5:base"))
        self.assertEqual(seen, [{"run_id": 2, "platform": "claude"}])
        _, _, exclude = ship._review_route(self.ctx, "x", self.led.item("x", 5), "base")
        self.assertIn("claude", exclude)

    def test_restart_after_comment_or_close_failure_is_retryable(self):
        for operation in ("comment", "close_issue"):
            with self.subTest(operation=operation):
                self.closed = False
                self.comments.clear()
                self.led.set_state("x", 5, "verifying", "test")
                self.verdict()
                action = getattr(self.gh, operation).side_effect

                def submitted_then_failed(*args):
                    action(*args)
                    raise GHError("response lost")

                with mock.patch.object(self.gh, operation, side_effect=submitted_then_failed):
                    with self.assertRaises(GHError):
                        self.advance()
                self.assertEqual(self.read()["phase"], "verdict")
                self.assertEqual(self.led.item("x", 5)["state"], "verifying")
                # No process-local receipt: a fresh context uses ledger + GitHub markers.
                with mock.patch.object(self.ctx, "gh", return_value=self.gh):
                    self.advance()
                self.assertEqual(len(self.comments), 1)
                self.assertEqual(self.led.item("x", 5)["state"], "done")

    def test_unconfirmed_closure_stays_retryable(self):
        self.verdict()
        self.gh.close_issue.side_effect = None
        self.advance()
        self.assertEqual(self.read()["phase"], "verdict")
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")

    def test_lease_change_during_github_read_prevents_closure(self):
        self.verdict()

        def preempt(n):
            self.led.claim("x", 5, "human", "interactive", 10)
            return []

        self.gh.issue_comments.side_effect = preempt
        self.advance()
        self.gh.comment.assert_not_called()
        self.gh.close_issue.assert_not_called()

    def test_base_drift_during_comment_prevents_closure(self):
        self.verdict()
        with mock.patch.object(no_change, "fetched_base", side_effect=["base", "new"]):
            self.advance()
        self.gh.close_issue.assert_not_called()

    def test_interrupted_launch_is_bounded_and_active_run_is_not_relaunched(self):
        rid = self.led.create_run(project="x", number=5, role="review", platform="claude", epoch=1)
        self.record.update(phase="reviewing", run_id=rid, epoch=1)
        self.save()
        with mock.patch.object(ship, "start") as start:
            self.advance()
            start.assert_not_called()
        self.assertEqual(self.read()["inconclusive"], 0)
        self.led.update_run(rid, status="ended")
        with mock.patch.object(no_change.router, "capacity_recovery", return_value=(False, None, None)):
            self.advance()
            self.advance()
        self.assertEqual(self.read()["inconclusive"], 1)

    def practices(self, state="pass", question=None):
        from mahler import practices_audit as audit
        self.verdict()
        self.record.update(pending_practices_checks=["ci-tests"], owner_question=question)
        self.save()
        self.gh.issue_body.return_value = audit.proposal_marker("x", "ci-tests")
        patch = mock.patch.object(audit, "verify_proposal", return_value=
                                 audit.Finding("ci-tests", state, "scanner evidence", ()))
        scanner = patch.start()
        self.addCleanup(patch.stop)
        return scanner

    def test_mechanical_pass_and_mixed_owner_question(self):
        for question in (None, "[credentials] Which account should own this integration?"):
            with self.subTest(question=question):
                self.closed = False
                self.comments.clear()
                self.led.set_state("x", 5, "verifying", "test")
                scanner = self.practices(question=question)
                self.advance()
                self.advance()
                scanner.assert_called_once()
                self.assertEqual(self.led.item("x", 5)["state"],
                                 "needs_you" if question else "done")
                self.assertIn("Practices ci-tests: pass at base", self.comments[0])
                if question:
                    self.assertEqual(self.led.item("x", 5)["question"], question.split("] ", 1)[1])
                    self.assertFalse(self.closed)
                    self.ctx.ping.assert_called_once()

    def test_owner_question_without_mechanical_check(self):
        self.verdict()
        self.record["owner_question"] = "[credentials] Which account should own this integration?"
        self.save()
        self.advance()
        self.advance()
        self.assertEqual(self.led.item("x", 5)["state"], "needs_you")
        self.assertEqual(self.led.item("x", 5)["question"],
                         "Which account should own this integration?")
        self.ctx.ping.assert_called_once()
        self.gh.close_issue.assert_not_called()

    def test_non_owner_question_becomes_a_human_check_not_a_park(self):
        self.verdict()
        self.record["owner_question"] = "Should I file a follow-up?"
        self.save()
        self.advance()
        self.assertNotEqual(self.led.item("x", 5)["state"], "needs_you")
        self.assertIn("Needs a human to check:\n- Should I file a follow-up?", self.comments[0])
        self.assertTrue(self.closed)

    def test_mechanical_gap_rejects_once(self):
        self.practices("gap")
        self.advance()
        self.advance()
        self.assertEqual(self.led.item("x", 5)["attempts"], 1)
        self.assertEqual(self.read()["phase"], "rejected")
        self.assertIn("ci-tests: gap", self.comments[0])
        self.gh.close_issue.assert_not_called()

    def test_mechanical_unknown_and_exception_are_inconclusive(self):
        for error in (None, GHError("API unavailable")):
            with self.subTest(error=error):
                scanner = self.practices("unknown")
                scanner.side_effect = error
                self.advance()
                self.assertEqual(self.read()["phase"], "waiting")
                self.assertTrue(self.read()["practices_error"])
                self.gh.close_issue.assert_not_called()
        self.record = self.read()
        self.record["inconclusive"] = finalize.REVIEW_INCONCLUSIVE_CAP + 1
        self.save()
        self.advance()
        self.assertEqual(self.read()["phase"], "exhausted")

    def test_scan_lease_loss_and_base_drift_never_close(self):
        scanner = self.practices()
        with mock.patch.object(no_change, "fetched_base", side_effect=["base", "new"]):
            self.advance()
        self.gh.close_issue.assert_not_called()
        result = scanner.return_value
        def preempt(*args):
            self.led.claim("x", 5, "human", "interactive", 10)
            return result
        scanner.side_effect = preempt
        self.advance()
        self.gh.close_issue.assert_not_called()

    def test_legacy_scheduler_recovery_and_confirmed_closure(self):
        scanner = self.practices()
        self.record.update(phase="manual", human_checks=["Run unavailable Mahler command"])
        self.save()
        self.led.set_state("x", 5, "parked", "legacy manual")
        with mock.patch.object(no_change.router, "capacity_recovery", return_value=(True, None, None)), \
                mock.patch.object(no_change.router, "pick_for_project", return_value=("reviewer", [])), \
                mock.patch.object(ship, "start") as start, \
                mock.patch.object(ship, "_open_pr") as pr:
            ship._ship_project(self.ctx, "x")
            start.assert_called_once()
            self.assertNotIn("verdict", self.read())
            self.assertEqual(self.read()["legacy_evidence"]["human_checks"],
                             ["Run unavailable Mahler command"])
            payload = json.dumps({"mode": "claim", "evidence": ["All other criteria satisfied"],
                                  "human_checks": [], "pending_practices_checks": ["ci-tests"]})
            no_change.finish(self.ending(payload))
            action = self.gh.close_issue.side_effect
            def lost_response(n):
                action(n)
                raise GHError("response lost")
            self.gh.close_issue.side_effect = lost_response
            ship._ship_project(self.ctx, "x")
            self.assertEqual(self.read()["phase"], "verdict")
            self.gh.close_issue.side_effect = action
            ship._ship_project(self.ctx, "x")
            ship._ship_project(self.ctx, "x")
            pr.assert_not_called()
        self.assertEqual(self.read()["phase"], "done")
        self.gh.close_issue.assert_called_once()
        self.assertEqual(len(self.comments), 1)
        self.assertEqual(self.led.con.execute("SELECT count(*) FROM release_items").fetchone()[0], 0)

    def test_recovery_skips_dry_run_active_human_and_unrelated(self):
        for skip in ("dry", "active", "human", "unrelated", "pr"):
            with self.subTest(skip=skip):
                self.verdict()
                self.record["phase"] = "other" if skip == "unrelated" else "manual"
                self.save()
                self.led.set_state("x", 5, "parked", "test")
                self.ctx.dry_run = skip == "dry"
                if skip == "active":
                    rid = self.led.create_run(project="x", number=5, role="review", platform="claude", epoch=1)
                if skip == "human":
                    self.led.claim("x", 5, "human", "interactive", 10)
                if skip == "pr":
                    self.led.upsert_item("x", 5, pr=10)
                ship._ship_project(self.ctx, "x")
                self.assertEqual(self.led.item("x", 5)["state"], "parked")
                if skip == "active":
                    self.led.update_run(rid, status="ended")
                if skip == "human":
                    self.led.release("x", 5, holder="human")

    def test_optional_fields_are_validated_and_unmatched_checks_do_not_close(self):
        base = {"mode": "claim", "evidence": ["source"], "human_checks": []}
        for extra in ({"pending_practices_checks": ["unknown"]},
                      {"pending_practices_checks": "ci-tests"}, {"owner_question": ""},
                      {"owner_question": []}):
            with self.assertRaises(ValueError):
                no_change.parse_payload(json.dumps({**base, **extra}))
        self.practices()
        self.gh.issue_body.return_value = "unmatched"
        self.advance()
        self.assertEqual(self.read()["phase"], "waiting")
        self.gh.close_issue.assert_not_called()

    def test_inconclusive_rotates_and_escalates_before_parking(self):
        for index in range(4):
            e = self.ending('')
            e.run['id'] = index + 20
            e.run['platform'] = f'reviewer-{index}'
            self.record.update(run_id=e.run['id'])
            self.save()
            no_change.finish(e)
            no_change.finish(e)  # replay is not another attempt
            self.record = self.read()
            seen = json.loads(self.led.get_kv('reviewinconclusive:x#5:base') or '[]')
            self.assertEqual(len(seen), index + 1)
            with mock.patch.object(no_change.router, 'capacity_recovery', return_value=(True, None, None)) as capacity, \
                    mock.patch.object(no_change.router, 'pick_for_project', return_value=('next-reviewer', [])) as pick, \
                    mock.patch.object(ship, 'start') as start:
                self.advance()
            if index < 3:
                self.assertEqual(pick.call_args.kwargs['exclude'], {f'reviewer-{i}' for i in range(index + 1)})
                self.assertEqual(pick.call_args.kwargs['min_tier'], 2 if index == 2 else 0)
                self.assertEqual(capacity.call_args.kwargs['min_tier'], 2 if index == 2 else 0)
                self.assertEqual(capacity.call_args.kwargs['item']['number'], 5)
                start.assert_called_once()
            else:
                start.assert_not_called()
                self.assertEqual(self.led.item('x', 5)['state'], 'waiting')
            if index == 2:
                self.assertEqual(self.led.get_kv('reviewescalate:x#5:base'), '1')

    def test_begin_preserves_full_final_evidence(self):
        e = self.ending('done', verb='DONE')
        e.no_work_base = 'base'
        evidence = 'https://github.com/x/y/issues/653#issuecomment-1\n' + 'output\n' * 400
        e.log.update(final=evidence, last_text=evidence[-1500:])
        no_change.begin(e)
        self.assertEqual(self.read()['build_evidence'], evidence)

    def test_parent_verify_github_only_claim_closes_without_historical_diff(self):
        from mahler import prompt
        self.led.upsert_item('x', 653, issue_body='- [x] Six completion criteria')
        self.led.upsert_item('x', 5, issue_body='<!-- mahler:parent-verify:653:abc -->')
        self.gh.authenticated_login.return_value = 'owner'
        self.gh.issue_body.return_value = '- [x] Six completion criteria'
        url = 'https://github.com/x/y/issues/653#issuecomment-1'
        self.gh.issue_comments.side_effect = lambda n: [
            {'body': 'Evidence: all six checks passed', 'author': {'login': 'owner'}, 'url': url}]
        context = prompt.issue_context(self.ctx, 'x', self.led.item('x', 5), 'x/y')
        self.assertIn('- [x] Six completion criteria', context)
        self.assertIn(url, context)
        payload = json.dumps({'mode': 'claim', 'evidence': [
            f'Parent #653 checklist complete; evidence comment verified at {url}; '
            'GitHub-only task exempt from historical diff sensitivity'], 'human_checks': []})
        no_change.finish(self.ending(payload))
        self.advance()
        self.assertEqual(self.led.item('x', 5)['state'], 'done')
        self.assertIn(url, self.comments[0])

    def parent_verify_done(self, final, run_id=7):
        from mahler import sync
        final = final.replace('STATUS:', '## Manual steps for the owner\nNone\n\nSTATUS:', 1)
        self.led.upsert_item('x', 5, state='working',
                             issue_body='<!-- mahler:parent-verify:653:abc -->\nplan')
        e = finalize.Ending(self.ctx, {"id": run_id, "epoch": 1, "project": "x", "number": 5,
                                       "platform": "claude", "role": "build"},
                            self.led.item('x', 5), self.ctx.policy('x'),
                            {"final": final, "last_text": final}, "claude", "DONE",
                            "evidence collected", None, "DONE")
        e.no_work_base = 'base'
        self.assertTrue(finalize._ended_done(e))
        return sync.evidence_key('x', 5, run_id)

    def test_parent_verify_done_records_evidence_for_the_conductor(self):
        final = ("PARENT-EVIDENCE:\n- met | Docs updated | README.md:12\n"
                 "- unmet | Smoke passes | fails at step 3\nEND-PARENT-EVIDENCE\n"
                 "STATUS: DONE evidence collected")
        key = self.parent_verify_done(final)
        record = json.loads(self.led.get_kv(key))
        self.assertEqual((record['parent'], record['verify'], record['run'], record['done']),
                         (653, 5, 7, False))
        self.assertEqual([e['met'] for e in record['entries']], [True, False])
        self.gh.comment.assert_not_called()           # the run-side path writes nothing
        self.gh.create_issue.assert_not_called()
        self.assertEqual(self.led.item('x', 5)['state'], 'verifying')
        # Re-finalizing the same run keeps the first record (and its done flag).
        record['done'] = True
        self.led.set_kv(key, json.dumps(record))
        self.parent_verify_done(final)
        self.assertTrue(json.loads(self.led.get_kv(key))['done'])

    def test_parent_verify_rejected_claim_can_be_reviewed_on_a_new_base_and_tick_parent(self):
        from mahler import sync

        parent_body = "## Done when\n- [ ] Phone page has no Fail buttons\n"
        self.gh.issue_body.side_effect = lambda n: parent_body if n == 653 else ""
        self.gh.edit_issue_body.side_effect = lambda n, body: (
            self.led.upsert_item("x", n, issue_body=body) if n == 653 else None)
        self.led.upsert_item("x", 653, issue_body=parent_body)
        self.led.upsert_item("x", 5, state="working",
                             issue_body="<!-- mahler:parent-verify:653:abc -->")
        no_change.save(self.led, "x", 5, {
            "mode": "claim", "claim_run": 29, "base_sha": "base-a", "phase": "rejected",
            "refusals": [{"run": 28, "platform": "claude"}],
            "review_evidence": ["The phone page still showed Fail buttons"]})
        old_key = sync.evidence_key("x", 5, 29)
        self.led.set_kv(old_key, json.dumps({
            "parent": 653, "verify": 5, "run": 29, "done": False,
            "entries": [{"met": True, "criterion": "Phone page has no Fail buttons",
                         "evidence": "earlier rejected run"}]}))
        sync.post_parent_evidence(self.ctx, [{"name": "x"}])
        self.assertIn("[ ] Phone page has no Fail buttons", parent_body)

        final = ("## Manual steps for the owner\nNone\n\n"
                 "PARENT-EVIDENCE:\n"
                 "- met | Phone page has no Fail buttons | six-view journey passes at base-b\n"
                 "END-PARENT-EVIDENCE\nSTATUS: DONE verification complete")
        ending = finalize.Ending(
            self.ctx, {"id": 31, "epoch": 1, "project": "x", "number": 5,
                       "platform": "claude", "role": "build"},
            self.led.item("x", 5), self.ctx.policy("x"),
            {"final": final, "last_text": final}, "claude", "DONE",
            "verification complete", None, "DONE")
        ending.no_work_base = "base-b"
        self.assertTrue(finalize._ended_done(ending))
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        claim = no_change.read(self.led, "x", 5)
        self.assertEqual((claim["phase"], claim["base_sha"], claim["claim_run"]),
                         ("waiting", "base-b", 31))
        new_key = sync.evidence_key("x", 5, 31)
        self.assertEqual(json.loads(self.led.get_kv(new_key))["entries"][0]["met"], True)
        sync.post_parent_evidence(self.ctx, [{"name": "x"}])
        self.assertIn("[ ] Phone page has no Fail buttons", self.led.item("x", 653)["issue_body"])

        payload = json.dumps({"mode": "claim", "evidence": ["Phone page verified at base-b"],
                              "human_checks": []})
        claim.update(phase="reviewing", run_id=31, epoch=1)
        no_change.save(self.led, "x", 5, claim)
        review_ending = finalize.Ending(
            self.ctx, {"id": 31, "epoch": 1, "project": "x", "number": 5,
                       "platform": "claude"},
            self.led.item("x", 5), self.ctx.policy("x"), {}, "claude", "REVIEW-PASS",
            payload, None, "REVIEW-PASS")
        no_change.finish(review_ending)
        with mock.patch.object(no_change, "fetched_base", return_value="base-b"):
            self.advance()
        self.assertEqual(no_change.read(self.led, "x", 5)["phase"], "done")
        sync.post_parent_evidence(self.ctx, [{"name": "x"}])
        self.assertIn("[x] Phone page has no Fail buttons", self.led.item("x", 653)["issue_body"])

    def test_rejected_claim_remains_refused_for_regular_builds(self):
        from mahler import sync

        for parent_verify, new_base in ((False, "base"), (False, "new-base")):
            with self.subTest(parent_verify=parent_verify):
                body = "<!-- mahler:parent-verify:653:abc -->" if parent_verify else ""
                self.led.upsert_item("x", 5, state="working", issue_body=body, pr=None)
                no_change.save(self.led, "x", 5, {
                    "mode": "claim", "claim_run": 40, "base_sha": "base", "phase": "rejected",
                    "refusals": []})
                final = ("## Manual steps for the owner\nNone\n\n"
                         "PARENT-EVIDENCE:\n- met | Criterion | checked\nEND-PARENT-EVIDENCE\n"
                         "STATUS: DONE verified") if parent_verify else (
                             "## Manual steps for the owner\nNone\n\nSTATUS: DONE verified")
                ending = finalize.Ending(
                    self.ctx, {"id": 41, "epoch": 1, "project": "x", "number": 5,
                               "platform": "claude", "role": "build"},
                    self.led.item("x", 5), self.ctx.policy("x"),
                    {"final": final, "last_text": final}, "claude", "DONE",
                    "verified", None, "DONE")
                ending.no_work_base = new_base
                self.assertTrue(finalize._ended_done(ending))
                self.assertEqual(self.led.item("x", 5)["state"], "ready")
                self.assertEqual(no_change.read(self.led, "x", 5)["phase"], "rejected")

    def test_rejected_parent_report_can_be_corrected_on_same_base_and_applied_once(self):
        from mahler import sync

        bodies = {653: ("## Done when\n- [ ] Docs updated\n- [ ] Smoke passes\n"
                        "- [ ] Owner approves\n"), 5: ""}
        self.gh.issue_body.side_effect = lambda n: bodies[n]
        self.gh.edit_issue_body.side_effect = lambda n, body: bodies.__setitem__(n, body)
        remote = {}
        self.gh.issue_by_marker.side_effect = lambda marker: remote.get(marker)
        def create(title, body, labels):
            marker = body.splitlines()[0]
            remote[marker] = f"https://github.com/x/y/issues/{100 + len(remote)}"
            return remote[marker]
        self.gh.create_issue.side_effect = create
        self.led.upsert_item("x", 653, issue_body=bodies[653])
        first = ("PARENT-EVIDENCE:\n- met | Docs updated | README.md:12\n"
                 "- met | Smoke passes | incorrectly claimed\n"
                 "- unmet | Owner approves | awaiting decision\nEND-PARENT-EVIDENCE\n"
                 "STATUS: DONE report")
        old_key = self.parent_verify_done(first, 70)
        payload = json.dumps({"mode": "claim", "evidence": [
            "Smoke passes: the smoke test fails at step 3"], "human_checks": []})
        claim = self.read()
        claim.update(phase="reviewing", run_id=71, epoch=1)
        self.save_claim(claim)
        no_change.finish(self.ending_for_claim(payload, "REVIEW-FAIL", 71))
        self.advance()
        self.assertEqual(self.read()["phase"], "rejected")
        self.assertEqual(self.led.item("x", 5)["attempts"], 1)
        sync.post_parent_evidence(self.ctx, [{"name": "x"}])
        self.assertNotIn("[x]", bodies[653])
        self.gh.create_issue.assert_not_called()

        corrected = ("PARENT-EVIDENCE:\n- met | Docs updated | README.md:12\n"
                     "- unmet | Smoke passes | fails at step 3\n"
                     "- unmet | Owner approves | awaiting decision\nEND-PARENT-EVIDENCE\n"
                     "STATUS: DONE report")
        new_key = self.parent_verify_done(corrected, 72)
        claim = self.read()
        self.assertEqual((claim["phase"], claim["base_sha"], claim["claim_run"]),
                         ("waiting", "base", 72))
        sync.post_parent_evidence(self.ctx, [{"name": "x"}])
        self.assertNotIn("[x]", bodies[653])
        with mock.patch.object(ship, "_review_route", return_value=(None, "m", set())), \
                mock.patch.object(no_change.router, "capacity_recovery", return_value=(True, None, None)), \
                mock.patch.object(no_change.router, "pick_for_project", return_value=("reviewer", [])), \
                mock.patch.object(ship, "start", return_value=True) as start:
            self.advance()
        self.assertEqual(start.call_args.args[3], "review")
        self.assertEqual(start.call_args.args[2]["claim_base_sha"], "base")
        claim = self.read()
        claim.update(phase="reviewing", run_id=73, epoch=1)
        self.save_claim(claim)
        payload = json.dumps({"mode": "claim", "evidence": [
            "Docs updated at README.md:12; smoke fails; owner approval pending"],
            "human_checks": []})
        no_change.finish(self.ending_for_claim(payload, "REVIEW-PASS", 73))
        self.advance()
        self.assertEqual(self.read()["phase"], "done")
        sync.post_parent_evidence(self.ctx, [{"name": "x"}])
        sync.post_parent_evidence(self.ctx, [{"name": "x"}])
        self.assertIn("- [x] Docs updated", bodies[653])
        self.assertIn("- [ ] Smoke passes", bodies[653])
        self.assertIn("- [ ] Owner approves", bodies[653])
        self.assertEqual(self.gh.create_issue.call_count, 2)
        self.assertFalse(json.loads(self.led.get_kv(old_key))["done"])
        self.assertTrue(json.loads(self.led.get_kv(new_key))["done"])
        self.assertEqual(self.led.item("x", 5)["attempts"], 1)

    def save_claim(self, claim):
        no_change.save(self.led, "x", 5, claim)

    def ending_for_claim(self, payload, verb, run_id):
        return finalize.Ending(
            self.ctx, {"id": run_id, "epoch": 1, "project": "x", "number": 5,
                       "platform": "claude"}, self.led.item("x", 5),
            self.ctx.policy("x"), {}, "claude", verb, payload, None, verb)

    def test_claim_followup_is_durable_and_retries_before_closure(self):
        finding = {"severity": "follow-up", "category": "testing", "location": "test_old.py:4",
                   "scenario": "Historical test misses a case", "consequence": "Coverage is incomplete"}
        self.led.upsert_item("x", 5, issue_body="<!-- mahler:parent-verify:653:abc -->")
        self.record.update(phase="reviewing", run_id=2, epoch=1)
        self.save()
        payload = json.dumps({"mode": "claim", "evidence": ["Report accurately identifies unmet work"],
                              "human_checks": [], "findings": [finding]})
        no_change.finish(self.ending_for_claim(payload, "REVIEW-PASS", 2))
        self.assertEqual(self.read()["findings"], [finding])
        self.gh.issue_by_marker.return_value = None
        self.gh.create_issue.side_effect = [GHError("temporary"), "https://github.com/x/y/issues/99"]
        self.advance()
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        self.assertEqual(self.read()["phase"], "verdict")
        self.gh.close_issue.assert_not_called()
        self.advance()
        self.advance()
        self.assertEqual(self.read()["phase"], "done")
        self.assertEqual(self.gh.create_issue.call_count, 2)
        self.assertNotIn("/pull/", self.gh.create_issue.call_args.args[1])

    def test_followup_already_represented_by_unmet_criterion_is_not_filed_twice(self):
        final = ("PARENT-EVIDENCE:\n- unmet | Smoke passes | fails at step 3\n"
                 "END-PARENT-EVIDENCE\nSTATUS: DONE report")
        self.parent_verify_done(final, 80)
        claim = self.read()
        claim.update(phase="reviewing", run_id=81, epoch=1)
        self.save_claim(claim)
        finding = {"severity": "follow-up", "category": "testing", "location": "smoke.py:4",
                   "scenario": "Smoke fails", "consequence": "Criterion is unmet",
                   "criterion": "Smoke passes"}
        payload = json.dumps({"mode": "claim", "evidence": ["Smoke fails at step 3"],
                              "human_checks": [], "findings": [finding]})
        no_change.finish(self.ending_for_claim(payload, "REVIEW-PASS", 81))
        self.advance()
        self.assertEqual(self.read()["phase"], "done")
        self.gh.create_issue.assert_not_called()
        archived = json.loads(self.led.get_kv("reviewresults:x#5"))
        self.assertEqual(archived["81"]["findings"], [])

    def test_claim_findings_reject_blockers_and_invalid_fields_as_inconclusive(self):
        base = {"mode": "claim", "evidence": ["report verified"], "human_checks": []}
        finding = {"severity": "follow-up", "category": "testing", "location": "test.py:1",
                   "scenario": "A test misses a case", "consequence": "Coverage is incomplete"}
        for findings in ("invalid", [{**finding, "severity": "blocking"}],
                         [{**finding, "criterion": 5}], [{**finding, "category": "unknown"}]):
            with self.subTest(findings=findings):
                with self.assertRaises(ValueError):
                    no_change.parse_payload(json.dumps({**base, "findings": findings}))

    def test_new_same_base_rejection_consumes_another_attempt(self):
        report = ("PARENT-EVIDENCE:\n- met | Docs updated | README.md:12\n"
                  "END-PARENT-EVIDENCE\nSTATUS: DONE report")
        for build_id, review_id in ((90, 91), (92, 93)):
            self.parent_verify_done(report, build_id)
            claim = self.read()
            self.assertEqual(claim["claim_run"], build_id)
            claim.update(phase="reviewing", run_id=review_id, epoch=1)
            self.save_claim(claim)
            payload = json.dumps({"mode": "claim", "evidence": [
                "Docs updated: README.md does not contain the claimed update"], "human_checks": []})
            no_change.finish(self.ending_for_claim(payload, "REVIEW-FAIL", review_id))
            self.advance()
        self.assertEqual(self.read()["phase"], "rejected")
        self.assertEqual(self.led.item("x", 5)["attempts"], 2)

    def test_go_clears_only_a_rejected_no_change_claim(self):
        from mahler import sync

        parent_body = "## Done when\n- [ ] Rejected evidence stays unapplied\n"
        self.gh.issue_body.return_value = parent_body
        self.gh.edit_issue_body.side_effect = lambda n, body: self.led.upsert_item(
            "x", n, issue_body=body)
        self.led.upsert_item("x", 653, issue_body=parent_body)
        self.led.upsert_item("x", 5, state="parked",
                             issue_body="<!-- mahler:parent-verify:653:abc -->")
        no_change.save(self.led, "x", 5, {
            "phase": "rejected", "base_sha": "base", "claim_run": 60})
        self.led.set_kv(sync.evidence_key("x", 5, 60), json.dumps({
            "parent": 653, "verify": 5, "run": 60, "done": False,
            "entries": [{"met": True, "criterion": "Rejected evidence stays unapplied",
                         "evidence": "rejected run"}]}))
        sync._apply_instruction(self.ctx, "x", self.led.item("x", 5), "go", None)
        self.assertEqual(no_change.read(self.led, "x", 5), {})
        sync.post_parent_evidence(self.ctx, [{"name": "x"}])
        self.assertIn("[ ] Rejected evidence stays unapplied",
                      self.led.item("x", 653)["issue_body"])

        no_change.save(self.led, "x", 5, {"phase": "waiting", "base_sha": "base"})
        sync._apply_instruction(self.ctx, "x", self.led.item("x", 5), "go", None)
        self.assertEqual(no_change.read(self.led, "x", 5)["phase"], "waiting")

    def test_parked_rejected_parent_verify_recovers_once_after_base_moves(self):
        from mahler import sync

        parent_body = "## Done when\n- [ ] Rejected evidence stays unapplied\n"
        self.gh.issue_body.return_value = parent_body
        self.gh.edit_issue_body.side_effect = lambda n, body: self.led.upsert_item(
            "x", n, issue_body=body)
        self.led.upsert_item("x", 653, issue_body=parent_body)
        self.led.upsert_item("x", 5, state="parked",
                             issue_body="<!-- mahler:parent-verify:653:abc -->")
        no_change.save(self.led, "x", 5, {
            "mode": "claim", "claim_run": 50, "base_sha": "base-a", "phase": "rejected",
            "refusals": [{"run": 48}, {"run": 49}]})
        self.led.set_kv(sync.evidence_key("x", 5, 50), json.dumps({
            "parent": 653, "verify": 5, "run": 50, "done": False,
            "entries": [{"met": True, "criterion": "Rejected evidence stays unapplied",
                         "evidence": "rejected run"}]}))
        recovery_key = "no_change_recovered:x#5"

        self.ctx.dry_run = True
        with mock.patch.object(no_change, "fetched_base", return_value="base-b"):
            no_change.recover_legacy(self.ctx, "x")
        self.assertEqual(self.led.item("x", 5)["state"], "parked")
        self.assertTrue(no_change.read(self.led, "x", 5))

        self.ctx.dry_run = False
        self.led.claim("x", 5, "human", "interactive", 10, capacity=False)
        with mock.patch.object(no_change, "fetched_base", return_value="base-b"):
            no_change.recover_legacy(self.ctx, "x")
        self.assertEqual(self.led.item("x", 5)["state"], "parked")
        self.led.release("x", 5, holder="human")

        with mock.patch.object(no_change, "fetched_base", return_value="base-b"):
            no_change.recover_legacy(self.ctx, "x")
        self.assertEqual(self.led.item("x", 5)["state"], "ready")
        self.assertEqual(no_change.read(self.led, "x", 5), {})
        self.assertEqual(self.led.get_kv(recovery_key), "1")
        sync.post_parent_evidence(self.ctx, [{"name": "x"}])
        self.assertIn("[ ] Rejected evidence stays unapplied",
                      self.led.item("x", 653)["issue_body"])

        self.led.set_state("x", 5, "parked", "parked again")
        no_change.save(self.led, "x", 5, {
            "mode": "claim", "claim_run": 51, "base_sha": "base-b", "phase": "rejected",
            "refusals": [{"run": 48}, {"run": 49}]})
        with mock.patch.object(no_change, "fetched_base", return_value="base-c"):
            no_change.recover_legacy(self.ctx, "x")
        self.assertEqual(self.led.item("x", 5)["state"], "parked")
        self.assertEqual(no_change.read(self.led, "x", 5)["base_sha"], "base-b")

    def test_rejected_parent_verify_prompt_names_base_and_new_base_is_eligible(self):
        from mahler import prompt

        self.led.upsert_item("x", 5, issue_body="<!-- mahler:parent-verify:653:abc -->")
        no_change.save(self.led, "x", 5, {
            "phase": "rejected", "base_sha": "base-a", "review_evidence": ["Missing fix"]})
        rendered = prompt.build(
            self.ctx, "x", self.led.item("x", 5), "build", "claude",
            {"replayed": False, "kept": None, "worktree": "/tmp/work", "branch": "mahler/5"})
        self.assertIn("base-a", rendered)

        ending = finalize.Ending(
            self.ctx, {"id": 52, "epoch": 1, "project": "x", "number": 5,
                       "platform": "claude", "role": "build"},
            self.led.item("x", 5), self.ctx.policy("x"), {}, "claude", "DONE",
            "verified", None, "DONE")
        ending.no_work_base = "base-b"
        self.assertFalse(finalize._refuse_repeat_no_change(ending))

    def test_parent_verify_missing_or_malformed_evidence_retries_not_closes(self):
        for run_id, final in ((8, 'STATUS: DONE all good'),
                              (9, 'PARENT-EVIDENCE:\n- met Docs\nEND-PARENT-EVIDENCE\nSTATUS: DONE')):
            with self.subTest(final=final):
                before = self.led.item('x', 5)['attempts']
                key = self.parent_verify_done(final, run_id)
                self.assertIsNone(self.led.get_kv(key))
                item = self.led.item('x', 5)
                self.assertEqual(item['attempts'], before + 1)
                self.assertIn(item['state'], ('ready', 'failed'))
                self.assertFalse(no_change.read(self.led, 'x', 5).get('claim_run') == run_id)
        self.gh.close_issue.assert_not_called()
