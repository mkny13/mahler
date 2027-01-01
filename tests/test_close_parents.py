"""Tests for closing parent issues when all sub-issues are done."""

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import tests
from mahler import config, scheduler, sync, tick
from mahler.ledger import Ledger, iso
from mahler.gh import GHError

NOW = datetime(2026, 9, 13, 12, 0, tzinfo=timezone.utc)


def proj(**over):
    pol = {"name": "mahler", "enabled": True, "repo": "mkny13/mahler", "path": "/tmp"}
    pol.update(over)
    return pol


class CloseFinishedParentsTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.cfg = {"defaults": {}, "projects": {"mahler": proj()}}
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.ctx.ping = mock.Mock()
        self.gh = mock.Mock()
        self.ctx._gh["mkny13/mahler"] = self.gh
        self.bodies = {10: "## Done when\n- [x] Works"}
        self.states = {10: "OPEN", 11: "CLOSED", 12: "CLOSED"}
        self.comments = {}
        self.gh.issue_body.side_effect = lambda n: self.bodies[n]
        self.remote = []
        self.next_issue = 30
        self.gh.create_issue.side_effect = self.fake_create
        self.gh.edit_issue_body.side_effect = self.fake_edit
        self.gh.issue_state.side_effect = lambda n: self.states[n]
        self.gh.issue_comments.side_effect = lambda n: self.comments.get(n, [])
        self.gh.comment.side_effect = lambda n, body: self.comments.setdefault(n, []).append({"body": body})
        self.gh.close_issue.side_effect = lambda n: self.states.update({n: "CLOSED"})
        self.gh.parent_issue_inventory.return_value = self.remote
        self.gh.issue_by_marker.side_effect = lambda marker: next(
            (r['html_url'] for r in self.remote if marker in r.get('body', '')), None)
        self.gh.issue_closed_by.return_value = {}
        self.gh.sub_issues.return_value = []
        self.gh._parent_pages.return_value = []
        self.gh.closing_prs.return_value = [{"number": 99, "state": "MERGED"}]
        self.gh.pr_merge_info.return_value = {"state": "MERGED"}
        self.led.upsert_item("mahler", 10, state="parent")
        self.led.upsert_item("mahler", 11, parent=10, state="shipped", pr=99)

    def fake_create(self, title, body, labels=()):
        n = self.next_issue
        self.next_issue += 1
        self.remote.append({"number": n, "state": "open", "title": title, "body": body,
                            "labels": [{"name": l} for l in labels],
                            "html_url": f"https://github.com/mkny13/mahler/issues/{n}"})
        return f"https://github.com/mkny13/mahler/issues/{n}"

    def fake_edit(self, n, body):
        self.bodies[n] = body
        for row in self.remote:
            if row["number"] == n:
                row["body"] = body

    def add_remote(self, n, state="open", body="sorted plan", parent=10, title=None, label=True):
        row = {"number": n, "state": state, "body": body,
               "title": title or f"Verify remaining completion criteria for #{parent}",
               "labels": [{"name": "pass:verify"}] if label else [],
               "html_url": f"https://github.com/mkny13/mahler/issues/{n}"}
        self.remote.append(row)
        return row

    def run_pass(self):
        sync.close_finished_parents(self.ctx, [proj()])

    def test_merged_shipped_child_completes_checked_parent(self):
        before = dict(self.led.item("mahler", 11))
        self.run_pass()
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")
        self.assertEqual(dict(self.led.item("mahler", 11)), before)
        self.assertIn("#11: merged PR #99", self.comments[10][0]["body"])
        self.run_pass()
        self.gh.comment.assert_called_once()
        self.assertEqual(len(self.led.q("SELECT * FROM events WHERE number=10 AND kind='state'")), 1)

    def test_child_criteria_tick_and_close_in_one_pass(self):
        for criterion in ("#11 closed", "#11 is merged", "#11 merged"):
            with self.subTest(criterion=criterion):
                self.setUp()
                self.bodies[10] = f"## Done when\n- [ ] {criterion}\n"
                self.run_pass()
                self.assertEqual(self.bodies[10], f"## Done when\n- [x] {criterion}\n")
                self.assertEqual(self.led.get_kv("parent_tick:mahler:10#11"), "1")
                self.assertEqual(self.led.item("mahler", 10)["state"], "done")
                self.ctx.ping.assert_not_called()
                self.gh.create_issue.assert_not_called()
                self.run_pass()
                self.gh.edit_issue_body.assert_called_once()
                self.gh.comment.assert_called_once()

    def test_child_list_criteria_tick_when_all_children_merged(self):
        for criterion in ("#11, #12 and #13 are merged", "#11 and #12 merged",
                          "#11, #12 closed",
                          "#11, #12, and #13 are closed",
                          "#11, #12,\n  and #13 are merged"):
            with self.subTest(criterion=criterion):
                self.setUp()
                self.led.upsert_item("mahler", 12, parent=10, state="shipped")
                self.led.upsert_item("mahler", 13, parent=10, state="shipped")
                self.states[13] = "CLOSED"
                self.bodies[10] = f"## Done when\n- [ ] {criterion}\n"
                self.run_pass()
                self.assertEqual(self.bodies[10], f"## Done when\n- [x] {criterion}\n")
                for child in (11, 12, 13) if "#13" in criterion else (11, 12):
                    self.assertEqual(self.led.get_kv(f"parent_tick:mahler:10#{child}"), "1")
                self.assertEqual(self.led.item("mahler", 10)["state"], "done")
                self.gh.close_issue.assert_called_once_with(10)

    def test_child_list_waits_for_each_closed_merged_child(self):
        for condition in ("open", "unmerged", "unrelated"):
            with self.subTest(condition=condition):
                self.setUp()
                self.led.upsert_item("mahler", 12, parent=10, state="shipped")
                self.led.upsert_item("mahler", 13, parent=10, state="shipped")
                self.states[13] = "CLOSED"
                if condition == "open":
                    self.states[12] = "OPEN"
                elif condition == "unmerged":
                    self.gh.closing_prs.side_effect = lambda n: (
                        [] if n == 12 else [{"number": 99, "state": "MERGED"}])
                else:
                    self.led.upsert_item("mahler", 12, parent=None)
                self.bodies[10] = "## Done when\n- [ ] #11, #12 and #13 are merged\n"
                self.run_pass()
                self.gh.edit_issue_body.assert_not_called()
                self.gh.close_issue.assert_not_called()
                self.assertEqual(self.led.item("mahler", 10)["state"], "parent")
                if condition == "open":
                    self.run_pass()
                    self.gh.comment.assert_not_called()
                    self.gh.create_issue.assert_not_called()

    def assert_evidence_contract(self, body):
        self.assertIn(sync.EVIDENCE_CONTRACT, body)
        self.assertIn("- met | <criterion> |", body)
        self.assertIn("- unmet | <criterion> |", body)
        self.assertIn("the conductor posts", body)
        for forbidden in ("record evidence for each criterion on the parent",
                          "Record evidence on the parent", "tick supported criteria",
                          "Tick only criteria", "question on the parent"):
            self.assertNotIn(forbidden, body)

    def test_mixed_criteria_tick_and_file_one_verify_issue(self):
        self.bodies[10] = "## Done when\n- [ ] #11 closed\n- [ ] approve security review"
        self.run_pass()
        self.assertIn("- [x] #11 closed", self.bodies[10])
        self.assertIn("- [ ] approve security review", self.bodies[10])
        self.gh.close_issue.assert_not_called()
        self.run_pass()
        self.gh.edit_issue_body.assert_called_once()
        self.gh.comment.assert_called_once()
        self.ctx.ping.assert_called_once()
        self.gh.create_issue.assert_called_once()
        _, body, labels = self.gh.create_issue.call_args.args
        self.assertIn("approve security review", body)
        self.assertIn("pass:verify", labels)
        self.assert_evidence_contract(body)
        # A different merged PR must not change the free-text dedupe identity.
        self.led.upsert_item("mahler", 11, pr=100)
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        self.ctx.ping.assert_called_once()
        self.gh.comment.assert_called_once()

    def test_child_criterion_requires_closed_merged_relationship(self):
        for condition in ("open", "unmerged", "unrelated", "unknown"):
            with self.subTest(condition=condition):
                self.setUp()
                self.bodies[10] = "## Done when\n- [ ] #11 closed"
                if condition == "open":
                    self.states[11] = "OPEN"
                elif condition == "unknown":
                    self.states[11] = "UNKNOWN"
                elif condition == "unrelated":
                    self.led.upsert_item("mahler", 11, parent=None)
                else:
                    self.gh.pr_merge_info.return_value = {"state": "CLOSED"}
                    self.gh.closing_prs.return_value = []
                self.run_pass()
                self.gh.edit_issue_body.assert_not_called()
                self.gh.close_issue.assert_not_called()
                if condition == "unmerged":
                    self.gh.create_issue.assert_called_once()
                else:
                    self.gh.create_issue.assert_not_called()

    def test_ticks_preserve_other_sections_quotes_and_fences(self):
        self.bodies[10] = ("## Context\n- [ ] #11 closed\n## Done when\n"
                           "> - [ ] #11 closed\n```\n- [ ] #11 closed\n```\n"
                           "  * [ ] #11 closed\n")
        expected = self.bodies[10].replace("  * [ ]", "  * [x]")
        self.run_pass()
        self.assertEqual(self.bodies[10], expected)
        self.gh.close_issue.assert_called_once()

    def test_qualified_or_extended_criteria_are_not_ticked(self):
        for criterion in ("other/repo#11 closed", "#11 closed and deployed",
                          "#11, #12 and #13 are merged and deployed"):
            with self.subTest(criterion=criterion):
                self.setUp()
                if criterion.startswith("#11,"):
                    self.led.upsert_item("mahler", 12, parent=10, state="shipped")
                    self.led.upsert_item("mahler", 13, parent=10, state="shipped")
                    self.states[13] = "CLOSED"
                self.bodies[10] = f"## Done when\n- [ ] {criterion}"
                self.run_pass()
                self.gh.edit_issue_body.assert_not_called()
                self.gh.close_issue.assert_not_called()

    def test_body_edit_failure_and_readback_fail_closed(self):
        self.bodies[10] = "## Done when\n- [ ] #11 closed"
        with mock.patch.object(self.gh, "edit_issue_body", side_effect=GHError("offline")):
            self.run_pass()
        self.gh.close_issue.assert_not_called()
        self.assertIsNone(self.led.get_kv("parent_tick:mahler:10#11"))
        # An edit that is not reflected in the readback cannot prove completion.
        with mock.patch.object(self.gh, "edit_issue_body"):
            self.run_pass()
        self.gh.close_issue.assert_not_called()
        self.run_pass()
        self.gh.close_issue.assert_called_once()

    FREE = "## Done when\n- [ ] approve security review"

    def test_ambiguous_verify_creation_reuses_open_item(self):
        self.bodies[10] = self.FREE
        real = self.fake_create
        def created_but_response_lost(*args):
            real(*args)
            raise GHError("response lost")
        self.gh.create_issue.side_effect = created_but_response_lost
        self.run_pass()
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        self.assertEqual(len(self.remote), 1)

    def test_verify_lookup_failure_does_not_create(self):
        self.bodies[10] = self.FREE
        self.gh.parent_issue_inventory.side_effect = GHError("offline")
        self.run_pass()
        self.gh.create_issue.assert_not_called()
        self.gh.close_issue.assert_not_called()

    def test_markerless_reusable_item_reused_across_fingerprint_change(self):
        for state, labels in (("open", ()), ("closed", ("mahler:needs-you",))):
            with self.subTest(state=state, labels=labels):
                self.setUp()
                self.bodies[10] = self.FREE
                row = self.add_remote(
                    40, state=state,
                    body="> **Original request:** x\n\n## Plan\nsorted")
                row["labels"] += [{"name": l} for l in labels]
                before_labels = list(row["labels"])
                self.run_pass()
                self.gh.create_issue.assert_not_called()
                self.assertIn("approve security review", row["body"])
                self.assertIn("## Plan\nsorted", row["body"])
                self.assertEqual(row["labels"], before_labels)
                edits = self.gh.edit_issue_body.call_count
                self.run_pass()
                self.assertEqual(self.gh.edit_issue_body.call_count, edits)
                # Blockers change: same item updated, still no new issue.
                self.bodies[10] = self.FREE + "\n- [ ] confirm rollout"
                self.run_pass()
                self.gh.create_issue.assert_not_called()
                self.assertIn("confirm rollout", row["body"])
                self.assertEqual(row["body"].count("mahler:verify-blockers:start"), 1)
                self.assertIn("## Plan\nsorted", row["body"])

    def test_two_legacy_open_items_create_no_third(self):
        self.bodies[10] = self.FREE
        a = self.add_remote(41)
        b = self.add_remote(42)
        self.run_pass()
        self.run_pass()
        self.gh.create_issue.assert_not_called()
        self.assertIn("approve security review", a["body"])
        self.assertEqual(b["body"], "sorted plan")
        self.assertEqual(self.led.get_kv("parent_verify_dups:mahler:10"), "41,42")

    def test_closed_original_with_stale_kv_gets_one_followup(self):
        self.bodies[10] = self.FREE
        self.add_remote(43, state="closed")
        self.led.set_kv("parent_verify:mahler:10:stale", "x")
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        body = self.gh.create_issue.call_args.args[1]
        self.assertIn("#43", body)
        self.assert_evidence_contract(body)
        self.assertIn("approve security review", body)
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        # Restart: a fresh ledger sees the open follow-up in the inventory.
        self.ctx.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.ctx.led.close)
        self.ctx.led.upsert_item("mahler", 10, state="parent")
        self.ctx.led.upsert_item("mahler", 11, parent=10, state="shipped", pr=99)
        self.run_pass()
        self.gh.create_issue.assert_called_once()

    def test_closed_followup_same_blockers_diagnoses_once(self):
        self.bodies[10] = self.FREE
        self.add_remote(43, state="closed")
        self.run_pass()
        self.remote[-1]["state"] = "closed"
        for _ in range(3):
            self.run_pass()
        self.gh.create_issue.assert_called_once()
        diag = [c for c in self.comments[10] if "parent-verify-diagnostic" in c["body"]]
        self.assertEqual(len(diag), 1)
        self.assertIn("#43", diag[0]["body"])
        self.assertIn("#30", diag[0]["body"])
        self.assertEqual(sum("verification closed" in c.args[0]
                             for c in self.ctx.ping.call_args_list), 1)

    def test_checked_parent_closes_without_followup(self):
        self.add_remote(43, state="closed")
        self.run_pass()
        self.gh.create_issue.assert_not_called()
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")

    def test_update_failure_retries_and_dry_run_writes_nothing(self):
        self.bodies[10] = self.FREE
        row = self.add_remote(44)
        with mock.patch.object(self.gh, "edit_issue_body", side_effect=GHError("offline")):
            self.run_pass()
        self.gh.create_issue.assert_not_called()
        self.assertEqual(row["body"], "sorted plan")
        self.run_pass()
        self.assertIn("approve security review", row["body"])
        self.setUp()
        self.bodies[10] = self.FREE
        self.add_remote(43, state="closed")
        self.ctx.dry_run = True
        self.run_pass()
        self.gh.create_issue.assert_not_called()
        self.gh.edit_issue_body.assert_not_called()

    def test_verify_identity_is_exact_parent_number(self):
        self.bodies[10] = self.FREE
        self.add_remote(45, parent=100)
        self.add_remote(46, parent=1, body="<!-- mahler:parent-verify:1:abc -->")
        self.add_remote(47, label=False)
        self.add_remote(48, title="Verify remaining completion criteria for #10 extra")
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        self.assertEqual(self.remote[0]["body"], "sorted plan")

    def test_done_child_also_requires_merge(self):
        self.led.upsert_item("mahler", 11, state="done", pr=None)
        self.gh.closing_prs.return_value = []
        self.run_pass()
        self.gh.close_issue.assert_not_called()
        self.ctx.ping.assert_called_once()

    def test_all_done_children_with_merge_evidence(self):
        self.led.upsert_item("mahler", 11, state="done")
        self.led.upsert_item("mahler", 12, parent=10, state="done")
        self.run_pass()
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")

    def test_closed_unmerged_recorded_pr_is_not_shipment(self):
        self.gh.pr_merge_info.return_value = {"state": "CLOSED"}
        self.gh.closing_prs.return_value = [{"number": 99, "state": "CLOSED"}]
        self.run_pass()
        self.gh.close_issue.assert_not_called()
        self.assertIn("closed without confirmed merged PR", self.comments[10][0]["body"])

    def _unmerged_with_reason(self, reason, body="## Done when\n- [x] Works"):
        self.bodies[10] = body
        self.gh.pr_merge_info.return_value = {"state": "CLOSED"}
        self.gh.closing_prs.return_value = []
        self.led.upsert_item("mahler", 11, parent=10, state="done", pr=None)
        self.remote.append({"number": 11, "state": "closed", "state_reason": reason,
                            "title": "child", "body": "Part of #10"})

    def test_owner_closed_completed_child_resolves(self):
        self._unmerged_with_reason("completed")
        self.remote[-1]["closed_by"] = {"login": "mkny13"}
        self.comments[11] = [{"author": {"login": "mkny13"}, "body": "Enabled as requested"}]
        self.run_pass()
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")
        self.gh.close_issue.assert_called_once_with(10)
        self.assertIn("#11: closed by owner with comment", self.comments[10][-1]["body"])

    def test_owner_closure_reads_missing_attribution_without_ticking_merge(self):
        self._unmerged_with_reason("completed", "## Done when\n- [ ] #11 merged")
        self.gh.issue_closed_by.return_value = {"login": "mkny13"}
        self.comments[11] = [{"author": {"login": "mkny13"}, "body": "Enabled"}]
        self.run_pass()
        self.gh.issue_closed_by.assert_called_once_with(11)
        self.gh.close_issue.assert_not_called()
        self.assertIn("- [ ] #11 merged", self.bodies[10])

    def test_owner_closure_requires_owner_actor_and_nonempty_owner_comment(self):
        for closer, author, body in (("outsider", "mkny13", "done"),
                                     ("mkny13", "outsider", "done"),
                                     ("mkny13", "mkny13", " ")):
            with self.subTest(closer=closer, author=author, body=body):
                self.setUp()
                self._unmerged_with_reason("completed")
                self.remote[-1].update(closed_by={"login": closer}, author_association="OWNER")
                self.comments[11] = [{"author": {"login": author}, "body": body}]
                self.run_pass()
                self.gh.close_issue.assert_not_called()

    def test_prless_housekeeping_child_with_applied_direct_evidence_closes_parent(self):
        self._unmerged_with_reason("completed", "## Done when\n- [ ] #11 closed\n")
        self.gh.pr_merge_info.side_effect = lambda n: {
            "state": "CLOSED" if n == 57 else "MERGED"
        }
        key = sync.evidence_key("mahler", 249, 16060)
        self.led.set_kv(key, json.dumps({
            "parent": 10, "verify": 249, "run": 16060, "done": True,
            "entries": [{"met": True,
                         "criterion": "#11: closed without confirmed merged PR evidence",
                         "evidence": "PR #57 is closed unmerged; PR #191 and PR #198 supersede it and merged"}]}))
        self.led.set_kv(f"parent_evidence_replay:v1:{key}", "1")
        self.comments[10] = [{"body": "<!-- mahler:parent-evidence:10:16060 -->\n"
                                      "met: #11 — PR #57 closed; PR #191 and #198 merged"}]
        self.run_pass()
        self.assertEqual(self.bodies[10], "## Done when\n- [x] #11 closed\n")
        self.assertEqual(self.led.get_kv("parent_tick:mahler:10#11"), "1")
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")
        self.gh.close_issue.assert_called_once_with(10)
        self.gh.create_issue.assert_not_called()

    def test_verified_prless_child_requires_applied_scoped_nonempty_evidence(self):
        for case in ("accepted", "unmerged", "unmet", "other-child", "other-parent",
                     "unreviewed", "foreign-pr", "empty", "linked-unmerged"):
            with self.subTest(case=case):
                self.setUp()
                self._unmerged_with_reason("completed")
                self.gh.pr_merge_info.return_value = {
                    "state": "CLOSED" if case in ("unmerged", "linked-unmerged") else "MERGED"}
                if case == "linked-unmerged":
                    self.gh.closing_prs.return_value = [{"number": 57, "state": "CLOSED"}]
                record = {"parent": 100 if case == "other-parent" else 10,
                          "verify": 1640, "run": 15123, "done": case != "unreviewed",
                          "entries": [{"met": case != "unmet",
                                       "criterion": "#110: superseded" if case == "other-child" else
                                       "#11: closed without confirmed merged PR evidence",
                                       "evidence": "Covered by PR #1599 and https://github.com/mkny13/mahler/pull/1629"}]}
                if case == "foreign-pr":
                    record["entries"][0]["evidence"] = "https://github.com/other/repo/pull/1599"
                if case == "empty":
                    record["entries"][0]["evidence"] = "  "
                self.led.set_kv(sync.evidence_key("mahler", 1640, 15123), json.dumps(record))
                if case == "unreviewed":
                    from mahler import no_change
                    no_change.save(self.led, "mahler", 1640, {"phase": "reviewing", "claim_run": 15123})
                self.run_pass()
                accepted = case in ("accepted", "unmerged", "foreign-pr")
                self.assertEqual(self.led.item("mahler", 10)["state"],
                                 "done" if accepted else "parent")
                if accepted:
                    self.gh.close_issue.assert_called_once_with(10)
                    self.assertIn("verified by #1640", self.comments[10][-1]["body"])

    def test_verified_prless_child_does_not_tick_merge_criterion(self):
        self._unmerged_with_reason("completed", "## Done when\n- [ ] #11 closed\n- [ ] #11 merged\n")
        key = sync.evidence_key("mahler", 249, 16060)
        self.led.set_kv(key, json.dumps({
            "parent": 10, "verify": 249, "run": 16060, "done": True,
            "entries": [{"met": True, "criterion": "#11: closed",
                         "evidence": "Closed as completed without a PR"}]}))
        self.led.set_kv(f"parent_evidence_replay:v1:{key}", "1")
        self.run_pass()
        self.assertIn("- [x] #11 closed", self.bodies[10])
        self.assertIn("- [ ] #11 merged", self.bodies[10])
        self.gh.close_issue.assert_not_called()

    def test_verified_prless_child_does_not_tick_list_criterion(self):
        self._unmerged_with_reason("completed", "## Done when\n- [ ] #11 and #12 are closed\n")
        self.led.upsert_item("mahler", 12, parent=10, state="shipped", pr=100)
        key = sync.evidence_key("mahler", 249, 16060)
        self.led.set_kv(key, json.dumps({
            "parent": 10, "verify": 249, "run": 16060, "done": True,
            "entries": [{"met": True, "criterion": "#11: closed",
                         "evidence": "Closed as completed without a PR"}]}))
        self.led.set_kv(f"parent_evidence_replay:v1:{key}", "1")
        self.gh.pr_merge_info.side_effect = lambda n: {
            "state": "MERGED" if n == 100 else "CLOSED"}
        self.run_pass()
        self.assertIn("- [ ] #11 and #12 are closed", self.bodies[10])
        self.gh.close_issue.assert_not_called()

    def _followup_record(self, run, entries, *, parent=10, verify=None, done=True,
                         receipt=True):
        verify = verify if verify is not None else (1000 + run if isinstance(run, int) else 2000)
        key = sync.evidence_key("mahler", verify, run)
        self.led.set_kv(key, json.dumps({"parent": parent, "verify": verify, "run": run,
                                         "entries": entries, "done": done}))
        if receipt:
            self.led.set_kv(f"parent_evidence_replay:v1:{key}", "1")
        return key

    def _followup_fixture(self, source_run=100, criterion="Documentation is accurate"):
        self.bodies[10] = ("## Done when\n- [x] Documentation is accurate\n"
                           "- [x] Onboarding is complete\n")
        self.gh.closing_prs.return_value = []
        entry = {"criterion": criterion, "met": False, "evidence": "not established"}
        self._followup_record(source_run, [entry])
        sync._apply_parent_evidence(self.ctx, "mahler",
                                    {"parent": 10, "verify": 20, "run": source_run,
                                     "entries": [entry]})
        child = self.remote[-1]
        child.update(state="closed", state_reason="completed", body="Part of #10\nRewritten")
        self.states[child["number"]] = "CLOSED"
        return child

    def test_followup_replay_closes_parent_without_another_verifier(self):
        criteria = ["Documentation is accurate", "Onboarding is complete", "Examples work"]
        self.bodies[10] = "## Done when\n" + "".join(f"- [ ] {c}\n" for c in criteria)
        self.gh.closing_prs.return_value = []
        self._followup_record(100, [{"criterion": c, "met": False, "evidence": "missing"}
                                    for c in criteria], done=False, receipt=False)
        self.run_pass()
        children = list(self.remote)
        self.assertEqual(len(children), 3)
        for child in children:
            child.update(state="closed", state_reason="completed", body="Part of #10\nRewritten")
            self.states[child["number"]] = "CLOSED"
        self._followup_record(101, [{"criterion": c, "met": True, "evidence": "verified on main"}
                                    for c in criteria], done=False, receipt=False)
        self.run_pass()
        self.run_pass()
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")
        self.gh.close_issue.assert_called_once_with(10)
        self.assertEqual(self.gh.create_issue.call_count, 3)

    def test_followup_requires_later_accepted_matching_met_evidence(self):
        cases = ("accepted", "receipt", "unmet", "later-unmet", "same-run", "pending",
                 "failed-review", "other-item", "empty", "ambiguous", "unmatched",
                 "missing", "malformed", "prefix-child", "not-completed", "linked-pr",
                 "session-source", "session-met-only", "duplicate-provenance",
                 "later-other-item", "merge-criterion", "missing-source", "bad-source",
                 "bad-index", "contradictory", "unique-prefix")
        for case in cases:
            with self.subTest(case=case):
                self.setUp()
                criterion = ("Documentation is" if case in ("ambiguous", "unique-prefix") else
                             "Not on checklist" if case == "unmatched" else
                             "Documentation is accurate")
                child = self._followup_fixture("session-1" if case == "session-source" else 100,
                                               criterion)
                if case == "ambiguous":
                    self.bodies[10] += "- [x] Documentation is current\n"
                if case == "merge-criterion":
                    self.bodies[10] += f"- [ ] #{child['number']} merged\n"
                provenance = "parent_evidence_followup:mahler:10:100:0"
                if case == "missing":
                    self.led.set_kv(provenance, None)
                elif case == "malformed":
                    self.led.set_kv(provenance, "not a URL")
                elif case == "prefix-child":
                    self.led.set_kv(provenance, child["html_url"] + "0")
                elif case == "duplicate-provenance":
                    self.led.set_kv("parent_evidence_followup:mahler:10:99:0", child["html_url"])
                elif case == "missing-source":
                    self.led.set_kv(sync.evidence_key("mahler", 1100, 100), None)
                elif case == "bad-source":
                    self.led.set_kv(sync.evidence_key("mahler", 1100, 100), "{")
                elif case == "bad-index":
                    self.led.set_kv(provenance, None)
                    self.led.set_kv("parent_evidence_followup:mahler:10:100:9", child["html_url"])
                elif case == "not-completed":
                    child["state_reason"] = None
                elif case == "linked-pr":
                    self.gh.closing_prs.side_effect = lambda n: (
                        [{"number": 57, "state": "CLOSED"}] if n == child["number"] else [])
                entry = {"criterion": "Onboarding is complete" if case == "other-item"
                         else "Documentation is accurate",
                         "met": case != "unmet", "evidence": " " if case == "empty" else "verified"}
                run = 100 if case == "same-run" else "session-2" if case == "session-met-only" else 101
                done = case not in ("pending", "failed-review", "receipt")
                self._followup_record(run, [entry], done=done,
                                      receipt=case not in ("pending", "failed-review"))
                if case == "contradictory":
                    self._followup_record(101, [entry, {**entry, "met": False}])
                if case in ("pending", "failed-review"):
                    from mahler import no_change
                    no_change.save(self.led, "mahler", 1101,
                                   {"phase": "reviewing" if case == "pending" else "rejected",
                                    "claim_run": 101})
                if case in ("later-unmet", "later-other-item"):
                    self._followup_record(102, [{"criterion": "Documentation is accurate"
                                                if case == "later-unmet" else "Onboarding is complete",
                                                "met": False, "evidence": "missing"}])
                self.run_pass()
                accepted = case in ("accepted", "receipt", "later-other-item", "unique-prefix")
                self.assertEqual(self.led.item("mahler", 10)["state"],
                                 "done" if accepted else "parent")
                if case == "merge-criterion":
                    self.assertIn(f"- [ ] #{child['number']} merged", self.bodies[10])
                    self.assertFalse(any(f"#{child['number']}: closed without confirmed" in c["body"]
                                         for c in self.comments[10]))
                if accepted:
                    self.gh.close_issue.assert_called_once_with(10)
                else:
                    self.gh.close_issue.assert_not_called()

    def test_followup_session_unmet_veto_is_scoped_and_order_independent(self):
        for case in ("before", "after", "pending", "other-parent", "other-item", "met"):
            with self.subTest(case=case):
                self.setUp()
                self._followup_fixture()
                session = {"criterion": "Onboarding is complete" if case == "other-item"
                           else "Documentation is accurate", "met": case == "met",
                           "evidence": "checked"}
                def add_session():
                    self._followup_record("session-3", [session],
                                          parent=99 if case == "other-parent" else 10,
                                          done=case != "pending", receipt=case != "pending")
                if case == "before":
                    add_session()
                self._followup_record(101, [{"criterion": "Documentation is accurate",
                                             "met": True, "evidence": "verified"}])
                if case != "before":
                    add_session()
                if case == "pending":
                    from mahler import no_change
                    no_change.save(self.led, "mahler", 2000,
                                   {"phase": "reviewing", "claim_run": "session-3"})
                self.run_pass()
                self.assertEqual(self.led.item("mahler", 10)["state"],
                                 "parent" if case in ("before", "after") else "done")

    def test_740_owner_closed_child_with_verify_evidence_completes(self):
        self.led.set_state("mahler", 10, "done", "fixture")
        self.led.upsert_item("mahler", 740, state="parent")
        self.led.upsert_item("mahler", 1038, parent=740, state="done")
        self.bodies[740] = "## Done when\n- [x] Enablement proven"
        self.states.update({740: "OPEN", 1038: "CLOSED"})
        self.gh.closing_prs.return_value = []
        self.remote.append({"number": 1038, "state_reason": "completed",
                            "closed_by": {"login": "mkny13"}})
        self.comments[1038] = [{"author": {"login": "mkny13"}, "body": "Enabled"}]
        self.gh.pr_merge_info.return_value = {"state": "MERGED"}
        self.led.set_kv(sync.evidence_key("mahler", 1640, 15123), json.dumps({
            "parent": 740, "verify": 1640, "run": 15123, "done": False,
            "entries": [{"met": True, "criterion": "#1038: closed without confirmed merged PR evidence",
                         "evidence": "PR #1599 and PR #1629 cover enablement"}]}))
        self.run_pass()
        self.run_pass()
        self.assertEqual(self.led.item("mahler", 740)["state"], "done")
        self.gh.close_issue.assert_called_once_with(740)

    def test_disposition_matrix(self):
        for reason, resolves in (("not_planned", True), ("duplicate", True),
                                 ("completed", False), (None, False), ("weird", False)):
            with self.subTest(reason=reason):
                self.setUp()
                self._unmerged_with_reason(reason)
                self.run_pass()
                self.assertEqual(self.gh.close_issue.called, resolves)
                if not resolves:
                    self.assertIn("closed without confirmed merged PR evidence",
                                  self.comments[10][0]["body"])

    def test_not_planned_child_705_shape_closes_once_idempotent(self):
        self._unmerged_with_reason("not_planned")
        self.run_pass()
        self.run_pass()
        self.gh.close_issue.assert_called_once_with(10)
        self.gh.create_issue.assert_not_called()
        text = "\n".join(c["body"] for c in self.comments[10])
        self.assertIn("#11: closed not planned without a PR", text)
        self.assertNotIn("#11: merged", text)

    def test_not_planned_child_cannot_tick_merge_criterion(self):
        self._unmerged_with_reason("not_planned", "## Done when\n- [ ] #11 merged")
        self.run_pass()
        self.assertNotIn("[x]", self.bodies[10])
        self.gh.close_issue.assert_not_called()

    def test_closed_unmerged_child_feeds_parent_verify(self):
        self.bodies[10] = self.FREE
        self.gh.pr_merge_info.return_value = {"state": "CLOSED"}
        self.gh.closing_prs.return_value = []
        self.run_pass()
        self.run_pass()
        self.gh.create_issue.assert_called_once()
        body = self.gh.create_issue.call_args.args[1]
        self.assertIn("#11: closed without confirmed merged PR evidence", body)
        self.assertIn("supersession", body)
        self.gh.close_issue.assert_not_called()

    def test_verify_item_with_part_of_does_not_block_parent(self):
        for state in ("open", "closed"):
            for marked in (False, True):
                with self.subTest(state=state, marked=marked):
                    self.setUp()
                    body = "Part of #10"
                    if marked:
                        body += "\n<!-- mahler:parent-verify:10:abc -->"
                    self.add_remote(31, state=state, body=body, label=not marked,
                                    title="changed title" if marked else None)
                    self.led.upsert_item("mahler", 31, parent=10, state="done")
                    self.run_pass()
                    self.gh.close_issue.assert_called_once_with(10)
                    self.assertNotIn(mock.call(31), self.gh.closing_prs.call_args_list)

    def test_newly_merged_pr_reopens_diagnostic_parent_verify(self):
        for target in (10, 76):
            with self.subTest(target=target):
                self.setUp()
                self.bodies[10] = self.FREE
                self.add_remote(43, state="closed")
                self.run_pass()
                self.remote[-1]["state"] = "closed"
                self.comments[30] = [{"body": "Follow-up fix #76, prior PR #77"}]
                self.remote.append({"number": 76, "body": "Fix", "state": "closed"})
                self.run_pass()  # diagnostic
                # Exercise migration of the old permanent diagnostic flag.
                diag_key = self.led.q("SELECT key FROM kv WHERE key LIKE 'parent_verify_diag:%'")[0]["key"]
                self.led.set_kv(diag_key, "1")
                for comment in self.comments[10]:
                    if "parent-verify-diagnostic" in comment["body"]:
                        comment["created_at"] = iso(NOW)
                self.run_pass()  # no new evidence
                self.assertEqual(self.gh.create_issue.call_count, 1)
                event = {"event": "cross-referenced", "source": {"issue": {
                    "number": 78, "pull_request": {},
                    "repository_url": "https://api.github.com/repos/mkny13/mahler"}}}
                event["source"]["issue"]["pull_request"] = {"url": "pr"}
                self.gh._parent_pages.side_effect = lambda endpoint: (
                    [event] if endpoint == f"repos/mkny13/mahler/issues/{target}/timeline?" else [])
                self.gh.pr_merge_info.return_value = {
                    "state": "MERGED", "mergedAt": iso(NOW + timedelta(hours=1))}
                self.run_pass()
                self.assertEqual(self.gh.create_issue.call_count, 2)
                self.assertIn("PR #78", self.gh.create_issue.call_args.args[1])
                self.assert_evidence_contract(self.gh.create_issue.call_args.args[1])
                self.run_pass()  # reuse open verification
                self.remote[-1]["state"] = "closed"
                self.run_pass()  # the same merge cannot create a chain
                self.assertEqual(self.gh.create_issue.call_count, 2)

    def _diagnosed_with_followup(self, body):
        self.bodies[10] = self.FREE
        self.add_remote(43, state="closed")
        self.run_pass()
        self.remote[-1]["state"] = "closed"
        self.remote[-1]["closed_at"] = "2026-10-14T09:00:00Z"
        self.run_pass()  # diagnostic
        self.assertTrue(any("parent-verify-diagnostic" in c["body"] for c in self.comments[10]))
        self.remote.append({"number": 80, "body": body, "state": "closed"})
        self.remote.append({"number": 81, "body": "unrelated", "state": "closed"})
        self.states.update({80: "CLOSED", 81: "CLOSED"})
        self.created = self.gh.create_issue.call_count

    def _merge_at(self, merged):
        self.gh.closing_prs.side_effect = lambda n: (
            [{"number": 90 + n, "state": "MERGED", "mergedAt": merged}]
            if n in (80, 81) else [{"number": 99, "state": "MERGED"}])

    def test_evidence_followup_merge_after_watermark_creates_reverify(self):
        for body in ("<!-- mahler:parent-evidence-followup:10:5:0 -->\nfix",
                     "Part of #10\nfix"):
            with self.subTest(body=body):
                self.setUp()
                self._diagnosed_with_followup(body)
                self._merge_at("2026-10-14T09:30:00Z")
                self.run_pass()
                self.assertEqual(self.gh.create_issue.call_count, self.created + 1)
                self.assertIn("PR #170", self.gh.create_issue.call_args.args[1])
                self.assertNotIn("PR #171", self.gh.create_issue.call_args.args[1])

    def test_followup_merged_before_watermark_or_unrelated_does_not_reverify(self):
        self._diagnosed_with_followup("<!-- mahler:parent-evidence-followup:10:5:0 -->\nfix")
        self.remote[-2]["body"] = "<!-- mahler:parent-evidence-followup:99:5:0 -->\nother"
        self._merge_at("2026-10-14T09:30:00Z")
        self.run_pass()  # unrelated issues only
        self.assertEqual(self.gh.create_issue.call_count, self.created)
        self.remote[-2]["body"] = "<!-- mahler:parent-evidence-followup:10:5:0 -->\nfix"
        self._merge_at("2026-10-14T08:00:00Z")
        self.run_pass()
        self.assertEqual(self.gh.create_issue.call_count, self.created)

    def _checkless(self, evidence):
        self.bodies[10] = "## Plan\nJust do it\n"
        self.comments[10] = [{"body": b} for b in evidence]

    @staticmethod
    def _ev(run, *lines):
        return f"<!-- mahler:parent-evidence:10:{run} -->\n" + "\n".join(lines)

    def test_checklistless_parent_closes_on_latest_all_met_evidence(self):
        self._checkless([self._ev(5, "- met: a — x", "- met: b — y")])
        self.run_pass()
        self.gh.close_issue.assert_called_once_with(10)
        self.assertIn("latest verify evidence", self.comments[10][-1]["body"])

    def test_latest_evidence_orders_numeric_and_session_runs(self):
        for runs, expected in (
            ([(9, True), (5, False)], 9),
            ([(9, False), (5, True)], None),
            ([(9, False), ("session-1", True)], "session-1"),
            ([("session-1", False), (5, True)], 5),
            ([("session-2", True), ("session-1", False)], None),
            ([(9, True), ("session-1", False)], None),
        ):
            with self.subTest(runs=runs):
                comments = [{"body": self._ev(run, "- met: a" if met else "- unmet: a")}
                            for run, met in runs]
                self.assertEqual(sync._latest_evidence_all_met(comments, 10), expected)

    def test_checklistless_parent_stays_blocked_without_all_met_evidence(self):
        cases = {
            "unmet": lambda: self._checkless([self._ev(5, "- met: a", "- unmet: b")]),
            "none": lambda: self._checkless([]),
            "open child": lambda: (self._checkless([self._ev(5, "- met: a")]),
                                   self.states.update({11: "OPEN"})),
            "superseded": lambda: self._checkless([self._ev(9, "- met: a", "- unmet: b"),
                                                   self._ev(5, "- met: a", "- met: b")]),
            "superseded-order": lambda: self._checkless([self._ev(5, "- met: a"),
                                                         self._ev(9, "- unmet: b")]),
        }
        for name, setup in cases.items():
            with self.subTest(name):
                self.setUp()
                setup()
                self.run_pass()
                self.gh.close_issue.assert_not_called()

    def test_legacy_diagnostic_migration_accepts_merge_before_comment(self):
        self.bodies[10] = self.FREE
        self.add_remote(43, state="closed")
        self.run_pass()
        self.remote[-1]["state"] = "closed"
        self.comments[30] = [{"body": "Follow-up fix #76"}]
        self.remote.append({"number": 76, "body": "Fix", "state": "closed"})
        self.run_pass()  # diagnostic
        diag_key = self.led.q(
            "SELECT key FROM kv WHERE key LIKE 'parent_verify_diag:%'")[0]["key"]
        self.led.set_kv(diag_key, "1")
        for comment in self.comments[10]:
            if "parent-verify-diagnostic" in comment["body"]:
                comment["created_at"] = "2026-10-14T09:36:34Z"
        event = {"event": "cross-referenced", "source": {"issue": {
            "number": 78, "pull_request": {"url": "pr"},
            "repository_url": "https://api.github.com/repos/mkny13/mahler"}}}
        self.gh._parent_pages.side_effect = lambda endpoint: (
            [event] if endpoint == "repos/mkny13/mahler/issues/76/timeline?" else [])
        # PR #1078 merged four minutes before #1054's diagnostic comment.
        self.gh.pr_merge_info.return_value = {
            "state": "MERGED", "mergedAt": "2026-10-14T09:32:05Z"}
        self.run_pass()
        self.assertEqual(self.gh.create_issue.call_count, 2)
        self.assertIn("PR #78", self.gh.create_issue.call_args.args[1])
        self.run_pass()
        self.assertEqual(self.gh.create_issue.call_count, 2)

    def test_newly_created_diagnostic_accepts_merge_after_closure_before_recording(self):
        self.bodies[10] = self.FREE
        self.add_remote(43, state="closed")
        self.run_pass()
        self.remote[-1]["state"] = "closed"
        self.remote[-1]["closed_at"] = "2026-10-14T09:00:00Z"
        self.comments[30] = [{"body": "Follow-up fix #76"}]
        self.remote.append({"number": 76, "body": "Fix", "state": "closed"})
        event = {"event": "cross-referenced", "source": {"issue": {
            "number": 78, "pull_request": {"url": "pr"},
            "repository_url": "https://api.github.com/repos/mkny13/mahler"}}}
        self.gh._parent_pages.side_effect = lambda endpoint: (
            [event] if endpoint == "repos/mkny13/mahler/issues/76/timeline?" else [])
        # Merged after the final attempt closed, before any diagnostic exists.
        self.gh.pr_merge_info.return_value = {
            "state": "MERGED", "mergedAt": "2026-10-14T09:30:00Z"}
        self.run_pass()
        self.assertEqual(self.gh.create_issue.call_count, 2)
        self.assertIn("PR #78", self.gh.create_issue.call_args.args[1])
        self.assertFalse(any("parent-verify-diagnostic" in c["body"]
                             for c in self.comments.get(10, [])))
        # The merge-triggered retry closes unresolved with no further merge:
        # the diagnostic must still be posted once.
        self.remote[-1]["state"] = "closed"
        self.remote[-1]["closed_at"] = "2026-10-14T10:00:00Z"
        for _ in range(3):
            self.run_pass()
        diag = [c for c in self.comments.get(10, []) if "parent-verify-diagnostic" in c["body"]]
        self.assertEqual(len(diag), 1)

    def test_supported_list_syntax_and_cross_repository_unknown(self):
        body = "## Children\n- #11: child\n1. #12 child\n- 2. #13: child\n- [x] #14 child\n"
        body += "- mkny13/mahler#15 child\n- https://github.com/mkny13/mahler/issues/16 child"
        self.assertEqual(sync._parent_children(body, "mkny13/mahler"), set(range(11, 17)))
        with self.assertRaises(GHError):
            sync._parent_children(body + "\n- other/repo#12", "mkny13/mahler")

    def test_open_or_reopened_child_waits_silently(self):
        self.states[11] = "OPEN"
        self.led.upsert_item("mahler", 12, parent=10, state="done")
        self.run_pass()
        self.gh.close_issue.assert_not_called()
        self.ctx.ping.assert_not_called()

    def test_relationship_union_and_exclusions(self):
        self.bodies[10] += "\n## Plan\nSteps:\n- 1. #12: native overlap\n- 2. #13: historical\n" + \
            "- #10: self\n> - #90: original\n## Context\n- #91 incidental\n## Dependencies\n- #92 dep"
        self.gh.sub_issues.return_value = [12]
        self.gh.parent_issue_inventory.return_value = [
            {"number": 13, "body": "Part of #10"},
            {"number": 90, "body": "> Part of #10"}]
        self.states[13] = "CLOSED"
        self.run_pass()
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")
        comment = self.comments[10][0]["body"]
        for n in (11, 12, 13):
            self.assertEqual(comment.count(f"#{n}:"), 1)
        self.assertNotIn("#90", comment)

    def test_part_of_only_historical_child(self):
        self.led.upsert_item("mahler", 11, parent=None)
        self.gh.parent_issue_inventory.return_value = [{"number": 12, "body": "Part of #10"}]
        self.run_pass()
        self.assertIn("#12: merged", self.comments[10][0]["body"])
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")

    def test_native_only_child(self):
        self.led.upsert_item("mahler", 11, parent=None)
        self.gh.sub_issues.return_value = [12]
        self.run_pass()
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")

    def test_goal_label_candidate(self):
        self.led.upsert_item("mahler", 10, state="ready", labels=json.dumps(["type:goal"]))
        self.run_pass()
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")

    def test_goal_directly_built_no_children_not_a_parent(self):
        self.led.upsert_item("mahler", 11, parent=None)
        for state in ("ready", "working", "verifying", "needs_you"):
            with self.subTest(state=state):
                self.led.upsert_item("mahler", 10, state=state,
                                     labels=json.dumps(["type:goal"]))
                before = dict(self.led.item("mahler", 10))
                self.run_pass()
                self.assertEqual(dict(self.led.item("mahler", 10)), before)
                self.gh.comment.assert_not_called()
                self.gh.close_issue.assert_not_called()
                self.gh.create_issue.assert_not_called()
                self.ctx.ping.assert_not_called()

    def test_explicit_goal_parent_without_children_is_processed(self):
        for marker in ("state", "label", "pending"):
            with self.subTest(marker=marker):
                self.setUp()
                self.led.upsert_item("mahler", 11, parent=None)
                labels = ["type:goal"]
                if marker == "label":
                    labels.append("mahler:parent")
                self.led.upsert_item("mahler", 10,
                                     state="parent" if marker == "state" else "ready",
                                     labels=json.dumps(labels))
                if marker == "pending":
                    self.led.set_kv("parent_pending:mahler:10", "pending")
                self.run_pass()
                self.gh.comment.assert_called_once()
                self.ctx.ping.assert_called_once()
                self.assertIn("No child relationships", self.comments[10][0]["body"])

    def test_goal_child_relationship_sources(self):
        for source in ("body", "native", "ledger", "part_of"):
            with self.subTest(source=source):
                self.setUp()
                self.led.upsert_item("mahler", 10, state="ready",
                                     labels=json.dumps(["type:goal"]))
                self.led.upsert_item("mahler", 11, parent=None)
                if source == "body":
                    self.bodies[10] += "\n## Children\n- #11: child"
                elif source == "native":
                    self.gh.sub_issues.return_value = [11]
                elif source == "ledger":
                    self.led.upsert_item("mahler", 11, parent=10)
                else:
                    self.gh.parent_issue_inventory.return_value = [
                        {"number": 11, "body": "Part of #10"}]
                self.run_pass()
                self.gh.close_issue.assert_called_once_with(10)
                self.assertEqual(self.led.item("mahler", 10)["state"], "done")

    def test_goal_with_children_blocked_pings_once(self):
        self.led.upsert_item("mahler", 10, state="ready",
                             labels=json.dumps(["type:goal"]))
        self.bodies[10] = "## Done when\n- [ ] exact criterion"
        # A second child without merge evidence exercises the non-free-text branch.
        self.led.upsert_item("mahler", 12, parent=10, state="done")
        self.gh.closing_prs.return_value = []
        self.run_pass()
        self.ctx.ping.assert_called_once()
        self.bodies[10] += "\n## Context\nReworded explanation"
        self.led.upsert_item("mahler", 11, pr=100)
        self.run_pass()
        self.ctx.ping.assert_called_once()
        self.gh.close_issue.assert_not_called()
        self.assertEqual(self.led.item("mahler", 10)["state"], "ready")

    def human_parent(self, extra=""):
        self.states[10] = "OPEN"
        self.bodies[10] = ("## Done when\n- [x] #11 closed\n"
                           "- [ ] macOS behaviour confirmed (manual check)\n"
                           "- [ ] Menu looks right (manual check)\n" + extra)

    def test_human_only_parent_is_owner_decision_then_completes_after_quiet(self):
        self.human_parent()
        self.run_pass()
        self.gh.close_issue.assert_not_called()
        self.assertEqual(self.led.item("mahler", 10)["state"], "parent")
        self.assertTrue(self.led.get_kv("parent_human:mahler:10"))
        self.assertIn("owner", str(self.ctx.ping.call_args.args).lower())
        self.run_pass()
        self.gh.close_issue.assert_not_called()
        self.led.clock = lambda: NOW + timedelta(days=sync.QUIET_DAYS, minutes=1)
        self.run_pass()
        self.gh.close_issue.assert_called_once_with(10)
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")
        self.assertIn("quiet", self.comments[10][-1]["body"])

    def test_human_only_parent_not_sent_to_verification(self):
        self.human_parent()
        self.run_pass()
        self.gh.create_issue.assert_not_called()

    def test_automated_unmet_criterion_never_quiet_completes(self):
        self.human_parent("- [ ] Unit tests pass\n")
        self.run_pass()
        self.led.clock = lambda: NOW + timedelta(days=sync.QUIET_DAYS + 5)
        self.run_pass()
        self.gh.close_issue.assert_not_called()
        self.assertFalse(self.led.get_kv("parent_human:mahler:10"))

    def test_human_only_parent_with_open_child_waits(self):
        self.human_parent()
        self.states[11] = "OPEN"
        self.run_pass()
        self.led.clock = lambda: NOW + timedelta(days=30)
        self.run_pass()
        self.gh.close_issue.assert_not_called()

    def test_checklist_and_empty_set_blockers(self):
        for body in ("", "## Done when\n- prose", "## Done when\n- [ ] Works"):
            with self.subTest(body=body):
                self.bodies[10] = body
                self.run_pass()
                self.gh.close_issue.assert_not_called()
        self.bodies[10] = "## Done when\n- [x] Works"
        self.led.upsert_item("mahler", 11, parent=None)
        self.run_pass()
        self.gh.close_issue.assert_not_called()
        self.assertIn("No child relationships", self.comments[10][-1]["body"])

    def test_wrapped_checklist_item_is_parsed(self):
        body = "## Done when\n- [ ] A long criterion that\n  wraps onto a second line"
        self.assertEqual(sync._parent_checklist(body),
                         ["Unchecked criterion: A long criterion that wraps onto a second line"])
        self.assertEqual(sync._parent_checklist("## Done when\n- [x] wrapped\n  more"), [])
        self.assertEqual(sync._parent_checklist("## Done when\n- prose\n- [ ] x"),
                         ["Done-when checklist absent or unparseable"])

    def test_357_shape_wrapped_items_nested_bullets_and_trailing_section(self):
        body = ("## Done when\n"
                "- [x] First criterion that is long and\n  wraps onto a second line\n"
                "- [x] Second criterion with lazy\ncontinuation\n"
                "  - nested detail bullet\n"
                "- [x] #11 closed\n\n"
                "## Needs a human to check\n- [ ] eyeball the console\n")
        self.assertEqual(len(sync._parent_checks(body)), 3)
        self.assertEqual(sync._parent_checklist(body), [])
        self.assertEqual(sync._parent_checklist(body.replace("[x]", "[ ]", 1)),
                         ["Unchecked criterion: First criterion that is long and wraps onto a second line"])

    def test_unparseable_done_when_files_one_verify_item(self):
        self.bodies[10] = "## Done when\n- just prose, no checkbox\n"
        self.run_pass()
        self.run_pass()
        self.gh.close_issue.assert_not_called()
        self.gh.create_issue.assert_called_once()

    def test_357_shape_completes_parent(self):
        self.bodies[10] = ("## Done when\n- [ ] #11 closed\n"
                           "- [x] Wrapped criterion that\n  continues here\n"
                           "  - nested detail\n\n"
                           "## Needs a human to check\n- [ ] eyeball it\n")
        self.run_pass()
        self.assertIn("- [x] #11 closed", self.bodies[10])
        self.gh.close_issue.assert_called_once()

    def test_blockers_deduplicate_after_restart_and_resolve(self):
        self.bodies[10] = "## Done when\n- [ ] exact criterion"
        self.run_pass()
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.ctx._gh["mkny13/mahler"] = self.gh
        self.ctx.ping = mock.Mock()
        self.run_pass()
        self.gh.comment.assert_called_once()
        self.ctx.ping.assert_not_called()
        self.bodies[10] += "\n## Context\nReworded explanation"
        self.run_pass()
        self.ctx.ping.assert_not_called()
        self.bodies[10] = "## Done when\n- [ ] different criterion"
        self.run_pass()
        self.ctx.ping.assert_called_once()
        self.bodies[10] = "## Done when\n- [x] different criterion"
        self.run_pass()
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")

    def test_deduplication_survives_ledger_reopen(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "ledger.db")
            self.led.con.backup((disk := Ledger(path)).con)
            disk.close()
            self.led = Ledger(path, clock=lambda: NOW)
            self.ctx.led = self.led
            self.bodies[10] = "## Done when\n- [ ] #11 closed\n- [ ] not yet"
            self.run_pass()
            self.led.close()
            self.led = Ledger(path, clock=lambda: NOW)
            self.ctx.led = self.led
            try:
                self.run_pass()
                self.gh.comment.assert_called_once()
                self.ctx.ping.assert_called_once()
                self.gh.edit_issue_body.assert_called_once()
                self.gh.create_issue.assert_called_once()
                self.assertEqual(self.led.get_kv("parent_tick:mahler:10#11"), "1")
            finally:
                self.led.close()

    def test_failure_before_local_state_write_reconciles(self):
        with mock.patch.object(self.led, "set_state", side_effect=RuntimeError("write failed")):
            self.run_pass()
        self.run_pass()
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")
        self.gh.comment.assert_called_once()
        self.gh.close_issue.assert_called_once()

    def test_failed_project_does_not_stop_next_project(self):
        second = proj(name="other", repo="other/repo")
        self.cfg["projects"]["other"] = second
        other = mock.Mock()
        other.parent_issue_inventory.side_effect = GHError("offline")
        self.ctx._gh["other/repo"] = other
        self.led.upsert_item("other", 1, state="parent")
        sync.close_finished_parents(self.ctx, [second, proj()])
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")

    def test_dry_run_has_no_writes(self):
        self.ctx.dry_run = True
        before = list(self.led.con.iterdump())
        self.run_pass()
        self.bodies[10] = "## Done when\n- [ ] #11 closed\n- [ ] review"
        self.run_pass()
        self.gh.edit_issue_body.assert_not_called()
        self.gh.create_issue.assert_not_called()
        self.assertEqual(list(self.led.con.iterdump()), before)
        self.gh.comment.assert_not_called()
        self.gh.close_issue.assert_not_called()
        self.ctx.ping.assert_not_called()

    def test_discovery_failures_are_not_success(self):
        for method in ("parent_issue_inventory", "sub_issues", "issue_body", "issue_state"):
            with self.subTest(method=method):
                with mock.patch.object(self.gh, method, side_effect=GHError("incomplete")):
                    self.run_pass()
                self.gh.close_issue.assert_not_called()

    def test_partial_writes_recover_once(self):
        for operation in ("comment", "close_issue", "set_state"):
            with self.subTest(operation=operation):
                self.setUp()
                obj = self.led if operation == "set_state" else self.gh
                original = getattr(obj, operation)
                def ambiguous(*args, **kwargs):
                    original(*args, **kwargs)
                    raise GHError("response lost")
                with mock.patch.object(obj, operation, side_effect=ambiguous):
                    self.run_pass()
                self.run_pass()
                self.run_pass()
                self.assertEqual(len(self.comments[10]), 1)
                self.assertEqual(self.led.item("mahler", 10)["state"], "done")
                self.assertEqual(len(self.led.q("SELECT * FROM events WHERE number=10 AND kind='state'")), 1)

    def test_failed_parent_does_not_stop_second_parent(self):
        self.led.upsert_item("mahler", 20, state="parent")
        self.led.upsert_item("mahler", 12, parent=20, state="done")
        self.bodies[20] = self.bodies.pop(10)
        self.states[20] = "OPEN"
        self.run_pass()
        self.assertEqual(self.led.item("mahler", 20)["state"], "done")
        self.assertEqual(self.led.item("mahler", 10)["state"], "parent")

    def test_nested_and_cyclic_trackers_are_bounded(self):
        self.led.upsert_item("mahler", 20, state="parent", parent=10)
        self.led.upsert_item("mahler", 11, parent=20)
        self.bodies[20] = self.bodies[10]
        self.states[20] = "OPEN"
        self.run_pass()
        self.run_pass()
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")
        self.assertIn("#20: recorded parent completion", self.comments[10][0]["body"])
        self.led.upsert_item("mahler", 10, state="parent", parent=20)
        self.led.upsert_item("mahler", 20, state="parent", parent=10)
        self.states.update({10: "OPEN", 20: "OPEN"})
        self.run_pass()
        self.assertEqual(self.led.item("mahler", 10)["state"], "parent")
        self.assertEqual(self.led.item("mahler", 20)["state"], "parent")


class ParentEvidenceTests(unittest.TestCase):
    """mahler#1267: the conductor applies a parent-verify run's evidence block."""

    fake_create = CloseFinishedParentsTests.fake_create
    fake_edit = CloseFinishedParentsTests.fake_edit
    run_pass = CloseFinishedParentsTests.run_pass

    def setUp(self):
        CloseFinishedParentsTests.setUp(self)
        self.bodies[10] = "## Done when\n- [ ] Docs updated\n- [ ] Smoke passes\n- [x] Old one"
        self.entries = sync.parse_parent_evidence(
            "Summary\nPARENT-EVIDENCE:\n- met | Docs updated | README.md:12 and PR #5\n"
            "- unmet | Smoke passes | smoke run fails at step 3\nEND-PARENT-EVIDENCE\n"
            "STATUS: DONE evidence collected")
        self.record(41)

    def record(self, run_id, entries=None):
        self.led.set_kv(sync.evidence_key("mahler", 20, run_id), json.dumps(
            {"parent": 10, "verify": 20, "run": run_id, "entries": entries or self.entries,
             "done": False}))

    def post(self):
        sync.post_parent_evidence(self.ctx, [proj()])

    def evidence_comments(self):
        return [c for c in self.comments.get(10, []) if "mahler:parent-evidence:" in c["body"]]

    def test_posts_ticks_met_and_files_follow_up_for_unmet(self):
        self.post()
        self.assertEqual(self.bodies[10],
                         "## Done when\n- [x] Docs updated\n- [ ] Smoke passes\n- [x] Old one")
        [comment] = self.evidence_comments()
        self.assertTrue(comment["body"].startswith("<!-- mahler:agent -->\n"))
        self.assertIn("<!-- mahler:parent-evidence:10:41 -->", comment["body"])
        self.assertIn("README.md:12", comment["body"])
        [follow] = [r for r in self.remote if "parent-evidence-followup:10:41:1" in r["body"]]
        self.assertIn("Smoke passes", follow["title"])
        self.assertIn("Part of #10", follow["body"])
        self.assertIn(follow["html_url"], comment["body"])
        self.assertEqual(self.gh.create_issue.call_count, 1)
        self.assertTrue(json.loads(self.led.get_kv(sync.evidence_key("mahler", 20, 41)))["done"])

    def test_session_evidence_ticks_parent_once(self):
        self.led.set_kv(sync.evidence_key("mahler", 20, 41), None)
        self.record("session-1", [{"met": True, "criterion": "Docs updated", "evidence": "checked"}])
        self.post()
        self.post()
        self.assertIn("- [x] Docs updated", self.bodies[10])
        [comment] = self.evidence_comments()
        self.assertIn("parent-evidence:10:session-1", comment["body"])
        self.assertTrue(json.loads(self.led.get_kv(
            sync.evidence_key("mahler", 20, "session-1")))["done"])

    def test_waits_for_no_change_review_before_applying(self):
        from mahler import no_change
        for phase in ("waiting", "reviewing", "verdict", "rejected"):
            no_change.save(self.led, "mahler", 20, {"phase": phase, "claim_run": 41})
            self.post()
            self.assertEqual(self.evidence_comments(), [], phase)
            self.assertEqual(self.gh.edit_issue_body.call_count, 0, phase)
            self.assertEqual(self.gh.create_issue.call_count, 0, phase)
        no_change.save(self.led, "mahler", 20, {"phase": "done", "claim_run": 41})
        self.post()
        self.assertEqual(len(self.evidence_comments()), 1)

    def test_rejected_run_evidence_stays_unapplied_after_retry_passes(self):
        from mahler import no_change
        self.record(42, [{"met": True, "criterion": "Smoke passes", "evidence": "fixed"}])
        no_change.save(self.led, "mahler", 20, {"phase": "done", "claim_run": 42})
        self.post()
        [comment] = self.evidence_comments()
        self.assertIn("parent-evidence:10:42", comment["body"])
        self.assertEqual(self.gh.create_issue.call_count, 0)
        self.assertFalse(json.loads(self.led.get_kv(sync.evidence_key("mahler", 20, 41)))["done"])
        self.assertIn("- [ ] Docs updated", self.bodies[10])

    def test_reprocessing_same_run_posts_ticks_and_files_nothing_twice(self):
        self.post()
        edits = self.gh.edit_issue_body.call_count
        # A crash after the writes but before `done` was recorded replays the run.
        self.record(41)
        self.led.set_kv("parent_evidence_followup:mahler:10:41:1", None)
        self.post()
        self.post()
        self.assertEqual(len(self.evidence_comments()), 1)
        self.assertEqual(self.gh.create_issue.call_count, 1)
        self.assertEqual(self.gh.edit_issue_body.call_count, edits)

    def test_failure_is_contained_and_retried_next_tick(self):
        self.gh.issue_comments.side_effect = GHError("boom")
        self.post()     # must not raise
        self.assertFalse(json.loads(self.led.get_kv(sync.evidence_key("mahler", 20, 41)))["done"])
        self.gh.issue_comments.side_effect = lambda n: self.comments.get(n, [])
        self.post()
        self.assertEqual(len(self.evidence_comments()), 1)
        self.assertEqual(self.gh.create_issue.call_count, 1)

    def test_all_met_lets_the_same_pass_close_the_parent(self):
        self.led.set_kv(sync.evidence_key("mahler", 20, 41), None)
        self.record(42, [{"met": True, "criterion": "Docs updated", "evidence": "a"},
                         {"met": True, "criterion": "Unchecked criterion: Smoke passes",
                          "evidence": "b"}])
        self.run_pass()
        self.assertIn("- [x] Smoke passes", self.bodies[10])
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")
        self.gh.create_issue.assert_not_called()

    def test_unmatched_met_evidence_retries_until_it_matches(self):
        self.record(41, [{"met": True, "criterion": "Docs updated", "evidence": "verified"}])
        self.bodies[10] = "## Done when\n- [ ] Docs updated for v2\n- [ ] Docs updated for v3\n"
        self.post()
        key = sync.evidence_key("mahler", 20, 41)
        self.assertFalse(json.loads(self.led.get_kv(key))["done"])
        self.post()
        self.assertNotIn("[x]", self.bodies[10])
        self.assertEqual(len(self.evidence_comments()), 1)
        self.bodies[10] = "## Done when\n- [ ] Docs updated for v2\n"
        self.run_pass()
        self.assertIn("[x] Docs updated for v2", self.bodies[10])
        self.assertTrue(json.loads(self.led.get_kv(key))["done"])
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")
        self.assertEqual(len(self.evidence_comments()), 1)

    def test_legacy_done_record_replays_and_closes_parent_once(self):
        criterion = "Evidence includes `met|unmet | criterion | evidence`"
        self.bodies[10] = f"## Done when\n- [ ] {criterion}\n"
        self.record(41, [{"met": True, "criterion": "Evidence includes `met",
                          "evidence": "unmet | criterion | evidence` | verified"}])
        key = sync.evidence_key("mahler", 20, 41)
        record = json.loads(self.led.get_kv(key))
        record["done"] = True  # old parser truncated the criterion at its first pipe
        self.led.set_kv(key, json.dumps(record))
        self.comments[10] = [{"body": "<!-- mahler:parent-evidence:10:41 -->\n"
                             "Met but not on the checklist (nothing ticked): Evidence includes `met"}]
        self.run_pass()
        self.assertIn(f"[x] {criterion}", self.bodies[10])
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")
        self.assertTrue(json.loads(self.led.get_kv(key))["done"])
        self.gh.issue_body.reset_mock()
        self.post()
        self.gh.issue_body.assert_not_called()
        self.assertEqual(len(self.evidence_comments()), 1)
        self.gh.create_issue.assert_not_called()

    def test_parse_rejects_missing_and_malformed_blocks(self):
        for text in ("STATUS: DONE no block",
                     "PARENT-EVIDENCE:\n- met | Docs updated | ok\nSTATUS: DONE",
                     "PARENT-EVIDENCE:\nEND-PARENT-EVIDENCE",
                     "PARENT-EVIDENCE:\n- maybe | Docs | ok\nEND-PARENT-EVIDENCE",
                     "PARENT-EVIDENCE:\n- met | Docs updated |\nEND-PARENT-EVIDENCE"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                sync.parse_parent_evidence(text)

    def test_contract_text_documents_the_parsed_format(self):
        example = "\n".join(line for line in sync.EVIDENCE_CONTRACT.splitlines()
                            if line.startswith(("PARENT", "- ", "END")))
        self.assertEqual([e["met"] for e in sync.parse_parent_evidence(example)], [True, False])

    def test_criterion_containing_pipes_parses_and_ticks(self):
        # mahler#1724: parent #1698 criterion contains pipe characters
        self.led.set_kv(sync.evidence_key("mahler", 20, 41), None)
        criterion_1698 = (
            "Verification evidence identifies commands, revision, outcomes and limitations; "
            "no live-compatibility claim is inferred from synthetic fixtures. "
            "Parent verification's final response ends with `PARENT-EVIDENCE:` followed by "
            "one `- met|unmet | criterion | evidence` line for each of these four criteria "
            "and `END-PARENT-EVIDENCE`."
        )
        self.bodies[10] = f"## Done when\n- [ ] {criterion_1698}\n"
        evidence_text = (
            "PARENT-EVIDENCE:\n"
            f"- met | {criterion_1698} | Verified at clean revision d76c7fad6cbd. Commands exit 0.\n"
            "END-PARENT-EVIDENCE"
        )
        entries = sync.parse_parent_evidence(evidence_text)
        self.assertEqual(entries[0]["criterion"], criterion_1698)
        self.record(43, entries)
        self.post()
        self.assertIn(f"- [x] {criterion_1698}", self.bodies[10])

    def test_criterion_with_rewritten_punctuation_normalises_and_ticks(self):
        self.led.set_kv(sync.evidence_key("mahler", 20, 41), None)
        criterion = (
            "Verification evidence identifies commands, revision, outcomes and limitations; "
            "no live-compatibility claim is inferred from synthetic fixtures. "
            "Parent verification's final response ends with `PARENT-EVIDENCE:` followed by "
            "one `- met|unmet | criterion | evidence` line for each of these four criteria "
            "and `END-PARENT-EVIDENCE`."
        )
        self.bodies[10] = f"## Done when\n- [ ] {criterion}\n"
        # Rewritten: swapped met|unmet for met — unmet to keep line parseable
        evidence_text = (
            "PARENT-EVIDENCE:\n"
            "- met | Verification evidence identifies commands, revision, outcomes and limitations; "
            "no live-compatibility claim is inferred from synthetic fixtures. "
            "Parent verification's final response ends with `PARENT-EVIDENCE:` followed by "
            "one `- met — unmet — criterion — evidence` line for each of these four criteria "
            "and `END-PARENT-EVIDENCE`. | Verified commands.\n"
            "END-PARENT-EVIDENCE"
        )
        entries = sync.parse_parent_evidence(evidence_text)
        self.record(44, entries)
        self.post()
        self.assertIn(f"- [x] {criterion}", self.bodies[10])

    def test_ambiguous_prefix_match_ticks_nothing(self):
        # mahler#1724: two candidates matching prefix/fuzzy must tick nothing
        self.led.set_kv(sync.evidence_key("mahler", 20, 41), None)
        self.bodies[10] = "## Done when\n- [ ] Docs updated for v2\n- [ ] Docs updated for v3\n"
        evidence_text = (
            "PARENT-EVIDENCE:\n"
            "- met | Docs updated | Verified in PR #1\n"
            "END-PARENT-EVIDENCE"
        )
        entries = sync.parse_parent_evidence(evidence_text)
        self.record(45, entries)
        self.post()
        self.assertIn("- [ ] Docs updated for v2", self.bodies[10])
        self.assertIn("- [ ] Docs updated for v3", self.bodies[10])
        self.assertNotIn("- [x]", self.bodies[10])
        [comment] = self.evidence_comments()
        self.assertIn("Met but not on the checklist (nothing ticked): Docs updated", comment["body"])

    def test_unique_prefix_match_ticks_unmatched_criterion(self):
        self.led.set_kv(sync.evidence_key("mahler", 20, 41), None)
        self.bodies[10] = "## Done when\n- [ ] Docs updated for v2\n- [ ] Smoke passes\n"
        evidence_text = (
            "PARENT-EVIDENCE:\n"
            "- met | Docs updated | Verified in PR #1\n"
            "END-PARENT-EVIDENCE"
        )
        entries = sync.parse_parent_evidence(evidence_text)
        self.record(46, entries)
        self.post()
        self.assertIn("- [x] Docs updated for v2", self.bodies[10])
        self.assertIn("- [ ] Smoke passes", self.bodies[10])

    def test_ambiguity_preserved_across_checked_criteria_and_unmet_never_ticked(self):
        # mahler#1724 review regression: with v2 already checked and v3 unchecked,
        # met evidence for v2 and unmet evidence for v3 must not tick v3.
        self.led.set_kv(sync.evidence_key("mahler", 20, 41), None)
        self.bodies[10] = "## Done when\n- [x] Docs updated for v2\n- [ ] Docs updated for v3\n"
        evidence_text = (
            "PARENT-EVIDENCE:\n"
            "- met | Docs updated for v2. | README verified\n"
            "- unmet | Docs updated for v3 | Still missing\n"
            "END-PARENT-EVIDENCE"
        )
        entries = sync.parse_parent_evidence(evidence_text)
        self.record(48, entries)
        self.post()
        self.assertIn("- [x] Docs updated for v2", self.bodies[10])
        self.assertIn("- [ ] Docs updated for v3", self.bodies[10])
        self.assertEqual(self.gh.create_issue.call_count, 1)

    def test_ambiguous_prefix_across_checked_and_unchecked_ticks_nothing(self):
        # mahler#1724: "Docs updated" matches both checked v2 and unchecked v3, so it is ambiguous
        self.led.set_kv(sync.evidence_key("mahler", 20, 41), None)
        self.bodies[10] = "## Done when\n- [x] Docs updated for v2\n- [ ] Docs updated for v3\n"
        evidence_text = (
            "PARENT-EVIDENCE:\n"
            "- met | Docs updated | README verified\n"
            "- unmet | Docs updated for v3 | Still missing\n"
            "END-PARENT-EVIDENCE"
        )
        entries = sync.parse_parent_evidence(evidence_text)
        self.record(49, entries)
        self.post()
        self.assertIn("- [x] Docs updated for v2", self.bodies[10])
        self.assertIn("- [ ] Docs updated for v3", self.bodies[10])
        self.assertEqual(self.gh.create_issue.call_count, 1)

    def test_parent_1698_full_resolution(self):
        self.led.set_kv(sync.evidence_key("mahler", 20, 41), None)
        criterion_1698 = (
            "Verification evidence identifies commands, revision, outcomes and limitations; "
            "no live-compatibility claim is inferred from synthetic fixtures. "
            "Parent verification's final response ends with `PARENT-EVIDENCE:` followed by "
            "one `- met|unmet | criterion | evidence` line for each of these four criteria "
            "and `END-PARENT-EVIDENCE`."
        )
        self.bodies[10] = (
            "## Done when\n"
            "- [x] #1699 is merged\n"
            "- [x] #1700 is merged\n"
            "- [x] #1701 is merged\n"
            f"- [ ] {criterion_1698}\n"
        )
        evidence_text = (
            "PARENT-EVIDENCE:\n"
            f"- met | {criterion_1698} | Verified at clean revision d76c7fad. Commands exit 0.\n"
            "END-PARENT-EVIDENCE"
        )
        entries = sync.parse_parent_evidence(evidence_text)
        self.record(47, entries)
        self.run_pass()
        self.assertIn(f"- [x] {criterion_1698}", self.bodies[10])
        self.assertEqual(self.led.item("mahler", 10)["state"], "done")
        self.gh.create_issue.assert_not_called()


class SyncStoresParentTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.cfg = {"defaults": {}, "projects": {"mahler": proj()}}
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh_mock = mock.Mock()
        self.gh_mock.issues_changed.return_value = (True, None)
        self.gh_mock.blocked_by_of.return_value = []
        self.ctx._gh["mkny13/mahler"] = self.gh_mock

    def test_sync_stores_parent_from_body(self):
        """sync stores parent from 'Part of #N' body line."""
        # Mock open_issues to return an issue with "Part of #10" in body
        self.gh_mock.open_issues.return_value = [
            {
                "number": 11,
                "title": "Child issue",
                "labels": [],
                "body": "Part of #10\n\n## Plan\n...\n## Done when\n...",
                "createdAt": "2026-09-13T10:00:00Z",
                "updatedAt": "2026-09-13T10:00:00Z",
                "comments": [], "authorAssociation": "OWNER",
            }
        ]

        sync.sync(self.ctx, "mahler")

        item = self.led.item("mahler", 11)
        self.assertEqual(item["parent"], 10)

    def test_sync_handles_bold_part_of(self):
        """sync handles '**Part of #N**' (bold) variant."""
        self.gh_mock.open_issues.return_value = [
            {
                "number": 11,
                "title": "Child issue",
                "labels": [],
                "body": "**Part of #10**\n\n## Plan\n...\n## Done when\n...",
                "createdAt": "2026-09-13T10:00:00Z",
                "updatedAt": "2026-09-13T10:00:00Z",
                "comments": [], "authorAssociation": "OWNER",
            }
        ]

        sync.sync(self.ctx, "mahler")

        item = self.led.item("mahler", 11)
        self.assertEqual(item["parent"], 10)

    def test_sync_handles_blockquoted_part_of(self):
        """sync handles a 'Part of #N' line quoted under an '> **Original
        request:**' preamble (mahler#14/#64/#83's actual shape — this is what
        silently broke close_finished_parents for them)."""
        self.gh_mock.open_issues.return_value = [
            {
                "number": 11,
                "title": "Child issue",
                "labels": [],
                "body": "> **Original request:**\n"
                        "> Part of #10 (Some Goal)\n\n## Plan\n...\n## Done when\n...",
                "createdAt": "2026-09-13T10:00:00Z",
                "updatedAt": "2026-09-13T10:00:00Z",
                "comments": [], "authorAssociation": "OWNER",
            }
        ]

        sync.sync(self.ctx, "mahler")

        item = self.led.item("mahler", 11)
        self.assertEqual(item["parent"], 10)

    def test_sync_no_parent_when_no_part_of(self):
        """sync stores None when no 'Part of' line present."""
        self.gh_mock.open_issues.return_value = [
            {
                "number": 11,
                "title": "Standalone issue",
                "labels": [],
                "body": "Just a regular issue",
                "createdAt": "2026-09-13T10:00:00Z",
                "updatedAt": "2026-09-13T10:00:00Z",
                "comments": [], "authorAssociation": "OWNER",
            }
        ]

        sync.sync(self.ctx, "mahler")

        item = self.led.item("mahler", 11)
        self.assertIsNone(item["parent"])


class ParentColumnMigrationTests(unittest.TestCase):
    def test_parent_column_added_to_legacy_database(self):
        """Migration adds parent column to existing DB without it."""
        import os
        import sqlite3
        import tempfile
        from mahler.ledger import SCHEMA

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.db")
            # Create DB without parent column
            con = sqlite3.connect(path)
            # Use SCHEMA but filter out parent column
            schema_without_parent = "\n".join(
                l for l in SCHEMA.splitlines() if "parent" not in l.lower()
            )
            con.executescript(schema_without_parent)
            con.execute("INSERT INTO items (project, number, state) VALUES ('p', 1, 'ready')")
            con.commit()
            con.close()

            # Opening with Ledger should add the column
            led = Ledger(path)
            item = led.item("p", 1)
            self.assertEqual(item["state"], "ready")
            # Column should exist and be nullable
            led.upsert_item("p", 1, parent=5)
            item = led.item("p", 1)
            self.assertEqual(item["parent"], 5)


class MaintenanceQueueAfterParentCloseTests(unittest.TestCase):
    """Test that queue_maintenance files a pass again after parent closes and cooldown passes."""

    def setUp(self):
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.cfg = {"defaults": {}, "projects": {"mahler": proj()}}
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh_mock = mock.Mock()
        self.ctx._gh["mkny13/mahler"] = self.gh_mock

        # Make all passes NOT due initially
        for pass_name in config.MAINTENANCE_PASSES:
            self.led.set_maintenance_checkpoint("mahler", pass_name, last_filed_at=NOW)
        # Make security due
        self.led.set_maintenance_checkpoint("mahler", "security",
                                            last_filed_at=NOW - timedelta(days=40))

    def test_queue_maintenance_after_parent_closes_and_cooldown(self):
        """After parent of a pass:security item closes and cooldown passes,
        queue_maintenance files that pass again."""
        # Create a pass:security item that's a child of a parent
        self.led.upsert_item("mahler", 10, title="Parent pass", state="parent")
        self.led.upsert_item("mahler", 11, title="Security pass", parent=10,
                            labels=json.dumps(["pass:security"]), state="done")
        self.led.upsert_item("mahler", 11, state_changed_at=iso(NOW - timedelta(days=20)))

        # Parent is still open - queue_maintenance should skip
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()

        # Now close the parent (simulate close_finished_parents)
        self.led.set_state("mahler", 10, "done", "all sub-issues done")

        # queue_maintenance should now file the pass
        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_called_once()
        args, kwargs = self.gh_mock.create_issue.call_args
        self.assertIn("pass:security", args[2])

    def test_queue_maintenance_skips_if_cooldown_not_passed(self):
        """If cooldown hasn't passed, queue_maintenance doesn't file."""
        self.led.upsert_item("mahler", 10, title="Parent pass", state="parent")
        self.led.upsert_item("mahler", 11, title="Security pass", parent=10,
                            labels=json.dumps(["pass:security"]), state="done")
        # Closed only 5 days ago (cooldown default 14)
        self.led.upsert_item("mahler", 11, state_changed_at=iso(NOW - timedelta(days=5)))

        # Close parent
        self.led.set_state("mahler", 10, "done", "all sub-issues done")

        tick.queue_maintenance(self.ctx, [proj()])
        self.gh_mock.create_issue.assert_not_called()


if __name__ == "__main__":
    unittest.main()
