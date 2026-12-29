"""One-time capacity-pause migration must also run on unchanged GitHub polls."""

import copy
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import tests
from mahler import config, scheduler, sync, tick
from mahler.gh import GHError, depends_of, parse_command
from mahler.ledger import Ledger, iso


class DependencyCycleTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"] = {
            "x": {"repo": "owner/x", "path": ".", "enabled": True},
            "y": {"repo": "owner/y", "path": ".", "enabled": True},
        }
        self.ctx = scheduler.Ctx(cfg, self.led)
        self.ctx.ping = mock.Mock(return_value=True)
        self.projects = config.enabled_projects(cfg)

    def item(self, project, number, deps=(), state="ready", **fields):
        self.led.upsert_item(project, number, state=state, depends=json.dumps(deps), **fields)

    def inspect(self):
        sync.inspect_dependency_cycles(self.ctx, self.projects)

    def test_components_and_satisfied_or_unresolved_targets(self):
        self.item("x", 1, [2])
        self.item("x", 2, [3], state="verifying")
        self.item("x", 3, [1])
        self.item("x", 4, [{"repo": "owner/y", "number": 5}])
        self.item("y", 5, [{"repo": "owner/x", "number": 4}])
        self.item("x", 6, [7])
        self.item("x", 7, [6], state="shipped")
        self.item("x", 8, [999, {"repo": "unknown", "number": 8}])
        self.item("x", 9, [10], state="parent")
        self.item("x", 10, [9], parent=9)
        self.inspect()
        self.assertEqual(self.ctx.ping.call_count, 3)
        messages = [str(c) for c in self.ctx.ping.call_args_list]
        for members in (("x#1", "x#2", "x#3"), ("x#4", "y#5"), ("x#9", "x#10")):
            self.assertTrue(any(all(member in msg for member in members) and "->" in msg
                                for msg in messages))
        self.assertEqual(json.loads(self.led.item("x", 1)["depends"]), [2])
        self.assertEqual(self.led.item("x", 2)["state"], "verifying")
        self.inspect()
        self.assertEqual(self.ctx.ping.call_count, 3)
        self.item("x", 3)
        self.inspect()
        self.item("x", 3, [1])
        self.inspect()
        self.assertEqual(self.ctx.ping.call_count, 4)

    def test_shared_graph_detector_includes_inbox_and_excludes_missing_targets(self):
        self.item("x", 1, [2], state="ready")
        self.item("x", 2, [1], state="inbox")
        self.item("x", 3, [999], state="inbox")
        self.item("x", 4, [5], state="ready")
        self.item("x", 5, [4], state="done")
        graph = sync._dependency_graph(self.led, self.projects)
        components = sync._dependency_cycle_components(graph)
        self.assertEqual(components, [{("x", 1), ("x", 2)}])
        self.assertNotIn(("x", 999), graph)
        self.assertNotIn(("x", 5), graph)

    def test_dry_run_and_failed_notification_retry(self):
        self.item("x", 1, [2])
        self.item("x", 2, [1])
        self.ctx.dry_run = True
        self.inspect()
        self.ctx.ping.assert_not_called()
        self.assertIsNone(self.led.get_kv("dependency-cycle-alerts"))
        self.ctx.dry_run = False
        self.ctx.ping.side_effect = [False, RuntimeError("notification unavailable"), True]
        self.inspect()
        self.inspect()
        self.inspect()
        self.inspect()
        self.assertEqual(self.ctx.ping.call_count, 3)

    def test_superseded_pr_dependency_is_reported(self):
        self.item("x", 198, [197], issue_body="<!-- mahler:dependency-pr:197 -->")
        self.inspect()
        self.assertEqual(self.ctx.ping.call_count, 1)
        self.assertIn("x#198", str(self.ctx.ping.call_args))
        self.assertIn("x#197", str(self.ctx.ping.call_args))

    def test_large_cycle_is_iterative(self):
        for n in range(1, 1201):
            self.item("x", n, [n + 1 if n < 1200 else 1])
        self.inspect()
        self.ctx.ping.assert_called_once()


class PlanBlockerTests(unittest.TestCase):
    def test_issue_filing_demands_and_exemptions(self):
        ctx, _, _ = self._verify_ctx()
        demands = (
            "File an issue for the failure.",
            "File one issue for each finding.",
            "Create GitHub issues for the findings.",
            "Create a single issue for each finding.",
            "One canonical issue link per finding.",
            "A filed issue for each item is required.",
            "An issue link for every finding is required.",
            "File multiple issues for each finding.",
            "Create separate issues for each finding.",
            "File all issues for each finding.",
            "Create several new tracking issues for the findings.",
            "File one or more issues for each finding.",
            "Create a set of follow-up issues for the findings.",
            "File all of the remaining issues.",
            "Create 5 child issues for the findings.",
            "File issues and link them here.",
            "File issues describing each finding.",
            "Create the issues needed for each finding.",
            "Create issues identified by the audit.",
            "Create an issue separately for each finding.",
            "File whichever issues the audit needs.",
            "Create high-priority issues for the findings.",
            "File outstanding issues.",
            "Create issues using the report.",
            "Create an issue summarizing the failure.",
            "Create an issue listing failing tests.",
            "**File** an issue.",
            "Create and link an issue for each finding.",
            "File an issue for each finding; do not fix it.",
            "File an issue in the Mahler repo for each finding.",
            "File an issue and link it to the parent.",
            "Each finding has a canonical issue link.",
            "Every audit finding links to a filed GitHub issue.",
            "An issue is filed for each finding.",
            "One issue link per confirmed finding.",
            "Every confirmed finding has a linked issue.",
        )
        allowed = (
            "The conductor files follow-ups.",
            "`mahler add` creates an issue.",
            "Do not file issues.",
            "Write issue drafts.",
            "Create the issue template.",
            "Create a separate issue template.",
            "Create all issue fixtures.",
            "Create multiple issue-label tests.",
            "Create a list of issues in the report.",
            "Create a page listing issues.",
            "Create a parser for multiple issues.",
            'Test that "one canonical issue link per finding" is rejected.',
            "Test that `File an issue` is rejected.",
            "Create a mocked issue.",
            "File issues later.",
            "Create an issue out of scope.",
            "The parent will create an issue.",
            "Mahler files an issue for each finding.",
            "Write issue drafts for each finding; the conductor files them.",
            "Create no issues.",
            "Create the issues page.",
            "Create an issue body parser.",
            "Create the issue comment cache.",
            "Create an issue filing helper.",
            "Create a helper for filing issues.",
            "Create an issue link for the footer.",
            "Create a report instead of an issue link per finding.",
            "Issue links per finding are out of scope.",
            "Issues are filed by the conductor for each finding.",
        )
        for section in ("Plan", "Done when"):
            for line in demands:
                with self.subTest(section=section, line=line):
                    criterion = "- [ ] " + line
                    body = f"## {section}\n{criterion}\n"
                    _, _, note = sync.prepare_plan(ctx, "x", 1, body)
                    self.assertTrue(note.startswith(sync.POLICY_NOTE_PREFIX))
                    self.assertIn(f'"{criterion}"', note)
                    self.assertIn("MAHLER_ISSUE_DRAFTS_FILE", note)
            for line in allowed:
                with self.subTest(section=section, line=line):
                    _, _, note = sync.prepare_plan(ctx, "x", 1, f"## {section}\n- [ ] {line}\n")
                    self.assertEqual(note, "")
        _, _, note = sync.prepare_plan(ctx, "x", 1, "## Context\n- File an issue.\n")
        self.assertEqual(note, "")
        for body in (
            "## Plan\n- met|unmet | Each finding is tracked in a filed issue | <evidence>\n",
            "## Plan\n<!-- mahler:verify-blockers:start -->\n- File an issue.\n"
            "<!-- mahler:verify-blockers:end -->\n",
        ):
            with self.subTest(body=body):
                _, _, note = sync.prepare_plan(ctx, "x", 1, body)
                self.assertEqual(note, "")

    def test_old_admission_format_rechecks_issue_filing_on_unchanged_poll(self):
        ctx, led, gh = self._verify_ctx()
        body = "## Done when\n- [ ] One canonical issue link per finding.\n"
        issue = {"number": 1, "title": "Example", "body": body,
                 "createdAt": iso(led.now()), "labels": ["mahler:ready"],
                 "authorAssociation": "OWNER", "comments": []}
        led.upsert_item("x", 1, state="ready", issue_body=body)
        for key, value in (("release_baseline_checked:x", "1"), ("depends_format:x", sync.DEPENDS_FORMAT),
                           ("unmerged_reconciled:x", "1"), ("intake_trust_format:x", "1"),
                           ("plan_admission_format:x", "1")):
            led.set_kv(key, value)
        gh.issues_changed.return_value = (False, "etag")
        gh.open_issues.return_value = [issue]
        gh.blocked_by_of.return_value = []
        sync.sync(ctx, "x")
        self.assertEqual(led.item("x", 1)["state"], "inbox")
        self.assertIn("- [ ] One canonical issue link per finding.", led.get_kv("plan-note:x#1"))
        self.assertEqual(led.get_kv("plan_admission_format:x"), "2")

    def test_downstream_outcomes_do_not_create_prerequisites(self):
        ctx, led, gh = self._verify_ctx()
        led.upsert_item("x", 609, state="ready")
        for section in ("Plan", "Done when"):
            for line in ("After merge, #607 can be retried with /mahler go.",
                         "This unblocks #607 after merge.",
                         "Then #607 can proceed.",
                         "After merge, then #607 can proceed."):
                with self.subTest(section=section, line=line):
                    body = f"## {section}\n- [ ] {line}\n"
                    self.assertEqual(sync.plan_blockers(body, "x", 609)["dependencies"], [])
                    self.assertEqual(sync.prepare_plan(ctx, "x", 609, body, {607, 609}),
                                     (body, [], ""))
        gh.edit_issue_body.assert_not_called()
        for section in ("Plan", "Done when"):
            body = f"## {section}\n- Wait until #606 is merged; after merge, #607 can be retried.\n"
            self.assertEqual(sync.plan_blockers(body, "x", 609)["dependencies"], ["#606"])
            out, deps, note = sync.prepare_plan(ctx, "x", 609, body, {606, 607, 609})
            self.assertEqual((deps, note), ([606], ""))
            self.assertEqual(depends_of(out), [606])

    def test_dependency_pr_target_is_never_an_inferred_or_declared_prerequisite(self):
        ctx, led, gh = self._verify_ctx()
        led.upsert_item("x", 198, state="ready")
        body = ("<!-- mahler:dependency-pr:197 -->\nDepends on: #197, #200\n"
                "## Plan\n- Close #197 after this ships.\n")
        out, deps, note = sync.prepare_plan(ctx, "x", 198, body, {197, 198, 200})
        self.assertEqual(deps, [200])
        self.assertEqual(note, "")
        self.assertEqual(depends_of(out), [200])
        gh.edit_issue_body.assert_called_once_with(198, out)

    def test_dependency_pr_body_repair_on_sync_keeps_other_dependencies(self):
        ctx, led, gh = self._verify_ctx()
        body = ("<!-- mahler:dependency-pr:197 -->\n> Depends on: #197, #200\n"
                "## Plan\n- Close #197 after this ships.\n")
        issue = {"number": 198, "title": "Fix bot update", "body": body,
                 "createdAt": iso(led.now()), "labels": ["mahler:ready"],
                 "authorAssociation": "OWNER", "comments": []}
        led.upsert_item("x", 198, state="ready", issue_body=body, depends="[197, 200]")
        led.set_kv("release_baseline_checked:x", "1")
        gh.issues_changed.return_value = (True, "etag")
        gh.open_issues.return_value = [issue]
        gh.blocked_by_of.return_value = [197]
        sync.sync(ctx, "x")
        item = led.item("x", 198)
        self.assertEqual(json.loads(item["depends"]), [200])
        self.assertEqual(depends_of(item["issue_body"]), [200])
        gh.edit_issue_body.assert_called_once_with(198, item["issue_body"])

    def test_quoted_original_request_dependency_remains_active(self):
        self.assertEqual(depends_of("> **Original request:**\n> Depends on: #607\n"), [607])

    def test_mocked_credential_clauses_allowed(self):
        for line in ("Keep external API/keychain calls mocked and use temporary ledgers.",
                     "Use a stub keychain.", "Use a fake token in tests.",
                     "Use mock credentials."):
            self.assertEqual(sync.plan_blockers("## Plan\n- " + line + "\n")["policy"], [], line)
        self.assertEqual(len(sync.plan_blockers("## Plan\n- Use the keychain token.\n")["policy"]), 1)

    def test_no_negated_clauses_allowed(self):
        for line in ("Use no ambient credentials.", "Fetch no issue comments.",
                     "Read no raw issue comments."):
            self.assertEqual(sync.plan_blockers("## Plan\n- " + line + "\n")["policy"], [], line)
        for line in ("Use the keychain token.", "Fetch the comments on all other issues."):
            self.assertEqual(len(sync.plan_blockers("## Plan\n- " + line + "\n")["policy"]), 1, line)

    def test_write_only_issue_comment_lines_allowed(self):
        for line in ("Add a script that will open or comment on rolling issue X --label mahler.",
                     "Use gh to post a comment on the issue.",
                     "Post a comment on the PR issue thread."):
            self.assertEqual(sync.plan_blockers("## Plan\n- " + line + "\n")["policy"], [], line)
        for line in ("Read comments on the issue and open a new issue.",
                     "Load raw issue comments, then post a summary comment on the issue.",
                     "Get the comments from issue 5."):
            self.assertEqual(len(sync.plan_blockers("## Plan\n- " + line + "\n")["policy"]), 1, line)

    def test_prepare_plan_quotes_offending_line(self):
        ctx = mock.MagicMock()
        ctx.cfg = {"projects": {}}
        ctx.led.items.return_value = []
        ctx.led.get_kv.return_value = None
        _, _, note = sync.prepare_plan(ctx, "x", 1, "## Plan\n- Use the keychain token.\n")
        self.assertIn("- Use the keychain token.", note)

    def test_findings_and_clean_plan(self):
        body = ("## Plan\n- Implement the change.\n## Done when\n"
                "- [ ] #233 closed with merged PR\n- [ ] #239 closed with merged PR\n"
                "- [ ] #240 closed with merged PR\n")
        self.assertEqual(sync.plan_blockers(body)["dependencies"], ["#233", "#239", "#240"])
        self.assertEqual(sync.plan_blockers(body + "\nDepends on: #233\n")["dependencies"],
                         ["#239", "#240"])
        forbidden = sync.plan_blockers(
            "## Plan\n- Read comments on 27 other issues.\n"
            "- Use ambient GitHub credentials to fetch evidence.\n")
        self.assertEqual(len(forbidden["policy"]), 2)
        self.assertEqual(sync.plan_blockers(
            "## Plan\n- Do not fetch raw issue comments or use ambient credentials.\n"
            "- Add credential validation tests.\n## Done when\n- [ ] Tests pass\n"),
            {"dependencies": [], "policy": []})

    def test_self_references_are_not_dependencies(self):
        """mahler#2055: groundwork#556 quoted its own number on a line with a
        dependency word and was bounced back to inbox 32 times."""
        body = ("## Plan\n- Write a report starting \"(issue #556)\"; it lands in docs.\n"
                "- groundwork#556 is closed by the merged PR.\n"
                "- mkny13/groundwork#556 lands with this PR.\n"
                "## Done when\n- [ ] #556 closed with merged PR\n"
                "- [ ] #233 closed with merged PR\n")
        projects = [{"name": "groundwork", "repo": "mkny13/groundwork", "enabled": True}]
        self.assertEqual(sync.plan_blockers(body, "groundwork", 556, projects)["dependencies"],
                         ["#233"])
        # without projects config, project#N and owner/repo#N still match by name
        self.assertEqual(sync.plan_blockers(body, "groundwork", 556)["dependencies"], ["#233"])
        # another project's #556 is still a dependency; 1-arg callers unchanged
        self.assertIn("other#556", sync.plan_blockers(
            body + "- [ ] other#556 merged\n", "groundwork", 556, projects)["dependencies"])
        self.assertEqual(sync.plan_blockers(body)["dependencies"],
                         ["#556", "groundwork#556", "mkny13/groundwork#556", "#233"])

    def test_prepare_plan_ignores_self_reference(self):
        ctx = mock.MagicMock()
        ctx.cfg = {"projects": {"groundwork": {"repo": "mkny13/groundwork"}}}
        ctx.dry_run = False
        ctx.led.items.return_value = []
        ctx.led.item.return_value = None
        ctx.led.get_kv.return_value = None
        body = ("## Plan\n- Report \"(issue #556)\" lands in docs.\n"
                "## Done when\n- [ ] groundwork#556 closed with merged PR\n")
        out, deps, note = sync.prepare_plan(ctx, "groundwork", 556, body, open_nums={556})
        self.assertEqual((out, deps, note), (body, [], ""))
        ctx.gh.return_value.edit_issue_body.assert_not_called()

    VERIFY95 = ("Part of #88\n<!-- mahler:parent-verify:88:abc -->\n"
                "## Plan\n- Check each remaining criterion of #88.\n"
                "## Done when\n"
                "- [ ] one line for each of these two criteria, worded exactly as in #88: "
                "\"#89, #90 and #91 are closed with their PRs merged.\" and "
                "“#89 is merged” and `#90 closed`.\n")

    def test_parent_verify_does_not_depend_on_parent_or_quoted_criteria(self):
        """mahler#2213: mental-jukebox#95 deadlocked on its own parent #88."""
        self.assertEqual(sync.plan_blockers(self.VERIFY95, "mental-jukebox", 95),
                         {"dependencies": [], "policy": []})
        ctx = mock.MagicMock()
        ctx.cfg = {"projects": {"mental-jukebox": {"repo": "mkny13/mental-jukebox"}}}
        ctx.dry_run = False
        ctx.led.items.return_value = []
        ctx.led.item.return_value = None
        ctx.led.get_kv.return_value = None
        out, deps, note = sync.prepare_plan(
            ctx, "mental-jukebox", 95, self.VERIFY95, open_nums={88, 89, 90, 91, 95})
        self.assertEqual((out, deps, note), (self.VERIFY95, [], ""))
        ctx.gh.return_value.edit_issue_body.assert_not_called()

    def test_child_part_of_parent_ref_is_not_dependency(self):
        body = "Part of #88\n## Done when\n- [ ] #88 closed with merged PR\n- [ ] #233 merged\n"
        self.assertEqual(sync.plan_blockers(body, "p", 95)["dependencies"], ["#233"])

    def test_parent_verify_unquoted_prerequisite_still_detected(self):
        body = self.VERIFY95 + "- [ ] #233 closed with merged PR\n"
        self.assertEqual(sync.plan_blockers(body, "mental-jukebox", 95)["dependencies"],
                         ["#233"])

    def test_non_actions_and_quoted_history_do_not_block(self):
        body = ("> Read issue comments.\n## Problem / goal\nFetch issue comments.\n"
                "## Plan\n- Implement fetching issue comments in the application.\n"
                "- Add a check for plans asking a run to read issue comments or use credentials.\n"
                "- Do not read issue comments.\n## Done when\n- [ ] #233 is referenced.\n")
        self.assertEqual(sync.plan_blockers(body), {"dependencies": [], "policy": []})

    def test_comment_read_and_credential_access_are_rejected(self):
        for line in ("Fetch the comments on all other issues.",
                     "Use credentials to access GitHub.",
                     "Read GH_TOKEN from the environment.",
                     "Do not use the API, but read issue comments."):
            with self.subTest(line=line):
                self.assertTrue(sync.plan_blockers("## Plan\n- " + line)["policy"])

    def test_pull_request_numbers_are_not_issue_dependencies(self):
        body = "## Done when\n- [ ] Issue #233 closed with merged PR #444.\n"
        self.assertEqual(sync.plan_blockers(body)["dependencies"], ["#233"])

    def test_plan_blockers_ignores_out_of_scope_uat_and_later_lines(self):
        body = (
            "## Plan\n"
            "- Restore first before caching audio bytes (#964) as out of scope.\n"
            "- Later: once #964 audio cache lands, reuse it here.\n"
            "- Future follow-up in #965 once closed.\n"
            "- Wait until #233 is closed.\n"
            "## Done when\n"
            "- [ ] UAT after #964 lands.\n"
            "- [ ] Out-of-scope: #966 merged.\n"
            "- [ ] One of #239 and #240 closed with merged PR.\n"
        )
        self.assertEqual(sync.plan_blockers(body)["dependencies"], ["#233", "#239", "#240"])

    def test_prepare_plan_refuses_reverse_and_transitive_cycle_edges(self):
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["x"] = {"repo": "x/y", "path": ".", "scope": "all", "enabled": True}
        ctx = scheduler.Ctx(cfg, led, dry_run=False)
        gh = mock.Mock()
        ctx._gh["x/y"] = gh

        led.upsert_item("x", 962, state="inbox", depends="[]")
        led.upsert_item("x", 964, state="ready", depends=json.dumps([962]))
        led.upsert_item("x", 963, state="ready", depends=json.dumps([962]))
        led.upsert_item("x", 965, state="ready", depends=json.dumps([963]))
        led.upsert_item("x", 966, state="inbox", depends=json.dumps([965]))

        # Direct 2-cycle: 964 already depends on 962.
        body, deps, note = sync.prepare_plan(
            ctx, "x", 962, "## Plan\n- Wait until #964 is merged.\n", open_nums={962, 964}
        )
        self.assertEqual(deps, [])
        self.assertIn("#964", note)
        gh.edit_issue_body.assert_not_called()

        # Transitive 3-cycle: 965 -> 963 -> 962.
        _, deps3, note3 = sync.prepare_plan(
            ctx, "x", 962, "## Plan\n- Wait until #965 is closed.\n", open_nums={962, 963, 965}
        )
        self.assertEqual(deps3, [])
        self.assertIn("#965", note3)
        gh.edit_issue_body.assert_not_called()

        # The repair caller follows the same graph through another inbox item.
        _, deps4, note4 = sync.prepare_plan(
            ctx, "x", 962, "## Plan\n- Wait until #966 is closed.\n",
            open_nums={962, 963, 965, 966}
        )
        self.assertEqual(deps4, [])
        self.assertIn("#966", note4)
        gh.edit_issue_body.assert_not_called()

    def _verify_ctx(self):
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["x"] = {"repo": "x/y", "path": ".", "scope": "all", "enabled": True}
        ctx = scheduler.Ctx(cfg, led, dry_run=False)
        gh = mock.Mock()
        ctx._gh["x/y"] = gh
        return ctx, led, gh

    VERIFY = ("## Plan\n- Wait until #210 is merged.\n%s\n"
              "<!-- mahler:parent-verify:210:abc123 -->\n")

    def test_prepare_plan_refuses_cycles_through_parent_wait_edges(self):
        for link in ("ledger", "marker", "followup", "part_of"):
            with self.subTest(link=link):
                ctx, led, gh = self._verify_ctx()
                led.upsert_item("x", 10, state="ready", depends="[]")
                led.upsert_item("x", 20, state="parent", depends="[]")
                bodies = {
                    "ledger": "",
                    "marker": "<!-- mahler:parent-verify:20:abc -->",
                    "followup": "<!-- mahler:parent-verify-followup:20:abc -->",
                    "part_of": "Part of #20",
                }
                led.upsert_item("x", 21, state="ready", depends="[10]",
                                parent=20 if link == "ledger" else None,
                                issue_body=bodies[link])
                body = "## Plan\n- Wait until #20 is merged.\n"
                out, deps, note = sync.prepare_plan(ctx, "x", 10, body, open_nums={10, 20, 21})
                self.assertEqual((out, deps), (body, []))
                self.assertIn("#20", note)
                gh.edit_issue_body.assert_not_called()

    def test_prepare_plan_allows_parent_without_reverse_wait_path(self):
        ctx, led, gh = self._verify_ctx()
        led.upsert_item("x", 10, state="ready", depends="[]")
        led.upsert_item("x", 20, state="parent", depends="[]")
        led.upsert_item("x", 21, state="ready", parent=20, depends="[30]")
        _, deps, note = sync.prepare_plan(
            ctx, "x", 10, "## Plan\n- Wait until #20 is merged.\n", open_nums={10, 20, 21})
        self.assertEqual((deps, note), ([20], ""))
        gh.edit_issue_body.assert_called_once()

    def test_verify_repair_notice_cannot_answer_owner_decision(self):
        ctx, led, gh = self._verify_ctx()
        body = self.VERIFY % "" + "\nDepends on: #210\n"
        led.upsert_item("x", 217, state="needs_you", issue_body=body,
                        parent=210, depends="[210]")
        sync.repair_verify_selfdep(ctx, "x", 217, body)
        notice = gh.comment.call_args.args[1]
        sync._process_comments(ctx, "x", led.item("x", 217), [{
            "body": notice, "createdAt": iso(led.now()),
            "authorAssociation": "MEMBER", "author": {"login": "mahler[bot]"},
        }])
        self.assertEqual(led.item("x", 217)["state"], "needs_you")
        self.assertTrue(notice.startswith("<!-- mahler:agent -->\n"))

    def test_verify_item_never_depends_on_its_parent(self):
        ctx, led, gh = self._verify_ctx()
        led.upsert_item("x", 210, state="ready", depends="[]")
        led.upsert_item("x", 217, state="ready", depends="[]")
        body = self.VERIFY % ""
        out, deps, _ = sync.prepare_plan(ctx, "x", 217, body, open_nums={210, 217})
        self.assertEqual((out, deps), (body, []))
        gh.edit_issue_body.assert_not_called()
        # ledger parent field alone also protects
        led.upsert_item("x", 218, state="ready", depends="[]", parent=210)
        _, deps, _ = sync.prepare_plan(ctx, "x", 218, "## Plan\n- Wait until #210 is merged.\n",
                                       open_nums={210, 218})
        self.assertEqual(deps, [])
        gh.edit_issue_body.assert_not_called()

    def test_verify_item_still_gets_unrelated_dependency(self):
        ctx, led, gh = self._verify_ctx()
        led.upsert_item("x", 217, state="ready", depends="[]")
        body = self.VERIFY % "- Also wait until #300 is merged."
        out, deps, _ = sync.prepare_plan(ctx, "x", 217, body, open_nums={210, 217, 300})
        self.assertEqual(deps, [300])
        self.assertIn("Depends on: #300", out)
        self.assertNotIn("Depends on: #210", out)

    def test_verify_selfdep_repair_is_generic_and_idempotent(self):
        ctx, led, gh = self._verify_ctx()
        body = self.VERIFY % "" + "\nDepends on: #300\nDepends on: #210\n"
        out = sync.repair_verify_selfdep(ctx, "x", 217, body)
        self.assertNotIn("Depends on: #210", out)
        self.assertIn("Depends on: #300", out)
        gh.edit_issue_body.assert_called_once_with(217, out)
        self.assertEqual(gh.comment.call_count, 1)
        self.assertEqual(sync.repair_verify_selfdep(ctx, "x", 217, body), body)
        gh.edit_issue_body.assert_called_once()
        # non-verify bodies are untouched
        plain = "Depends on: #210\n"
        self.assertEqual(sync.repair_verify_selfdep(ctx, "x", 5, plain), plain)

    def test_verify_repair_keeps_dependencies_with_parent_number_prefix(self):
        ctx, led, gh = self._verify_ctx()
        body = self.VERIFY % "" + "\nDepends on: #2100\nDepends on: #210\n"
        out = sync.repair_verify_selfdep(ctx, "x", 217, body)
        self.assertEqual(depends_of(out), [2100])
        gh.edit_issue_body.assert_called_once_with(217, out)

    def test_verify_repair_dry_run_does_not_write_or_mark_repaired(self):
        ctx, led, gh = self._verify_ctx()
        ctx.dry_run = True
        body = self.VERIFY % "" + "\nDepends on: #210\n"
        self.assertEqual(sync.repair_verify_selfdep(ctx, "x", 217, body), body)
        gh.edit_issue_body.assert_not_called()
        gh.comment.assert_not_called()
        self.assertIsNone(led.get_kv("verify_selfdep_repaired:x#217"))

    def test_sync_repairs_verify_on_unchanged_poll_and_updates_ledger(self):
        ctx, led, gh = self._verify_ctx()
        body = self.VERIFY % "" + "\nDepends on: #300\nDepends on: #210\n"
        led.upsert_item("x", 217, state="needs_you", issue_body=body,
                        parent=210, depends="[300, 210]")
        for key in ("release_baseline_checked:x", "unmerged_reconciled:x",
                    "intake_trust_format:x", "plan_admission_format:x"):
            led.set_kv(key, "1")
        led.set_kv("depends_format:x", sync.DEPENDS_FORMAT)
        gh.issues_changed.return_value = (False, "etag")
        issue = {"number": 217, "title": "Verify remaining completion criteria for #210",
                 "body": body, "createdAt": iso(led.now()), "labels": ["pass:verify"],
                 "authorAssociation": "OWNER", "comments": []}
        gh.open_issues.return_value = [issue]
        gh.blocked_by_of.return_value = []
        sync.sync(ctx, "x")
        repaired = led.item("x", 217)
        self.assertEqual(json.loads(repaired["depends"]), [300])
        self.assertEqual(depends_of(repaired["issue_body"]), [300])
        self.assertEqual(repaired["state"], "needs_you")
        gh.edit_issue_body.assert_called_once_with(217, repaired["issue_body"])
        self.assertEqual(gh.comment.call_count, 1)
        sync.sync(ctx, "x")
        gh.edit_issue_body.assert_called_once()
        self.assertEqual(gh.comment.call_count, 1)

    def test_sync_repairs_open_dependencies_and_holds_for_policy(self):
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["x"] = {"repo": "x/y", "path": ".", "scope": "all"}
        ctx = scheduler.Ctx(cfg, led, dry_run=False)
        gh = mock.Mock()
        ctx._gh["x/y"] = gh
        gh.issues_changed.return_value = (True, "etag")
        gh.blocked_by_of.return_value = []
        led.set_kv("release_baseline_checked:x", "1")
        body = ("## Plan\n- Read issue comments.\n## Done when\n"
                "- [ ] #233 closed with merged PR\n- [ ] #239 closed with merged PR\n")
        def issue(n, b="", labels=()):
            return {"number": n, "title": "Example", "body": b,
                    "createdAt": iso(led.now()), "labels": list(labels),
                    "authorAssociation": "OWNER", "comments": []}
        gh.open_issues.return_value = [issue(1, body, ["mahler:ready"]), issue(233)]
        sync.sync(ctx, "x")
        edited = gh.edit_issue_body.call_args.args[1]
        self.assertEqual(depends_of(edited), [233])
        self.assertEqual(json.loads(led.item("x", 1)["depends"]), [233])
        self.assertEqual(led.item("x", 1)["state"], "inbox")
        self.assertIn("rewrite", led.get_kv("plan-note:x#1").lower())
        self.assertTrue(gh.comment.called)

    def test_existing_ready_is_checked_on_unchanged_poll(self):
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["x"] = {"repo": "x/y", "path": ".", "scope": "all"}
        ctx = scheduler.Ctx(cfg, led, dry_run=False)
        gh = mock.Mock()
        ctx._gh["x/y"] = gh
        body = "## Plan\n- Fetch issue comments.\n"
        issue = {"number": 1, "title": "Example", "body": body,
                 "createdAt": iso(led.now()), "labels": ["mahler:ready"],
                 "authorAssociation": "OWNER", "comments": []}
        led.upsert_item("x", 1, state="ready", issue_body=body)
        for key, value in (("release_baseline_checked:x", "1"), ("depends_format:x", sync.DEPENDS_FORMAT),
                           ("unmerged_reconciled:x", "1"), ("intake_trust_format:x", "1")):
            led.set_kv(key, value)
        gh.issues_changed.return_value = (False, "etag")
        gh.open_issues.return_value = [issue]
        gh.blocked_by_of.return_value = []
        sync.sync(ctx, "x")
        self.assertEqual(led.item("x", 1)["state"], "inbox")


class CapacityMigrationTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(":memory:", clock=lambda: datetime(2026, 10, 2, tzinfo=timezone.utc))
        self.addCleanup(self.led.close)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["x"] = {"repo": "x/y", "path": "."}
        self.ctx = scheduler.Ctx(cfg, self.led, dry_run=False)
        self.gh = mock.Mock()
        self.gh.issue_labels.return_value = []
        self.gh.issues_changed.return_value = (False, "etag")
        self.ctx._gh["x/y"] = self.gh
        self.led.set_kv("depends_format:x", sync.DEPENDS_FORMAT)
        self.led.set_kv("unmerged_reconciled:x", "1")
        self.led.set_kv("release_baseline_checked:x", "1")

    def test_304_migrates_only_known_capacity_questions_once(self):
        questions = {
            1: "No fix run could start for PR #88 after 120 minutes: no platform",
            2: "Please provide credentials",
            3: "Review waiting for your decision about the product",
            4: "No fix run could start for PR #99 after 120 minutes: no platform",
            5: "PR #88: CI still running after 120 min",
        }
        for n, question in questions.items():
            self.led.set_state("x", n, "needs_you", pr=88, question=question)
        sync.sync(self.ctx, "x")
        self.gh.open_issues.assert_not_called()
        self.assertEqual(json.loads(self.led.get_kv("capacity-stranded:x#1"))["role"], "fix")
        for n in (2, 3, 4, 5):
            self.assertFalse(self.led.get_kv(f"capacity-stranded:x#{n}"))
            self.assertEqual(self.led.item("x", n)["question"], questions[n])
        self.led.set_kv("capacity-stranded:x#1", "")
        sync.sync(self.ctx, "x")
        self.assertFalse(self.led.get_kv("capacity-stranded:x#1"))
        self.assertEqual(self.led.item("x", 1)["state"], "needs_you")

    def test_dry_run_does_not_consume_migration(self):
        self.ctx.dry_run = True
        sync.sync(self.ctx, "x")
        self.assertFalse(self.led.get_kv("capacity-stranded-migrated:x"))


class MissingScopeTests(unittest.TestCase):
    def setUp(self):
        CapacityMigrationTests.setUp(self)
        self.ctx.cfg["projects"]["x"].update(scope="label", scope_label="custom")
        self.gh.issues_changed.return_value = (True, "new-etag")
        self.gh.blocked_by_of.return_value = []

    def issue(self, number, hours, labels=()):
        return {"number": number, "title": "Example", "body": "",
                "createdAt": iso(self.led.now() - timedelta(hours=hours)),
                "labels": [{"name": label} for label in labels], "comments": [],
                "authorAssociation": "OWNER"}

    def test_sync_preserves_run_reported_dependencies(self):
        self.led.upsert_item("x", 1, state="ready", depends="[2]")
        self.led.upsert_item("x", 2, state="ready")
        self.led.set_kv("blocked-deps:x#1", "[2]")
        self.gh.open_issues.return_value = [self.issue(1, 25, ["custom"]),
                                            self.issue(2, 25, ["custom"])]
        sync.sync(self.ctx, "x")
        self.assertEqual(json.loads(self.led.item("x", 1)["depends"]), [2])

    def test_counts_only_over_24_hours_without_configured_label(self):
        self.gh.open_issues.return_value = [
            self.issue(1, 25), self.issue(2, 23), self.issue(3, 24),
            self.issue(4, 25, ["custom"]), self.issue(5, 25, ["mahler"])]
        sync.sync(self.ctx, "x")
        self.assertEqual(self.led.get_kv("missing_scope:x"), "2")
        self.assertEqual([i["number"] for i in self.led.items("x")], [4])
        self.gh.add_label.assert_not_called()
        self.gh.open_issues.return_value = []
        self.gh.issue_state.return_value = "CLOSED"
        sync.sync(self.ctx, "x")
        self.assertEqual(self.led.get_kv("missing_scope:x"), "0")

    def test_all_scope_and_dry_run_do_not_record_counts(self):
        self.gh.open_issues.return_value = []
        self.ctx.dry_run = True
        sync.sync(self.ctx, "x")
        self.assertIsNone(self.led.get_kv("missing_scope:x"))
        self.ctx.dry_run = False
        self.ctx.cfg["projects"]["x"]["scope"] = "all"
        sync.sync(self.ctx, "x")
        self.assertIsNone(self.led.get_kv("missing_scope:x"))

    def test_failed_listing_preserves_latest_count(self):
        from mahler.gh import GHError
        self.led.set_kv("missing_scope:x", "7")
        self.gh.open_issues.side_effect = GHError("offline")
        with self.assertRaises(GHError):
            sync.sync(self.ctx, "x")
        self.assertEqual(self.led.get_kv("missing_scope:x"), "7")


class TrustGatedIntakeTests(unittest.TestCase):
    def setUp(self):
        CapacityMigrationTests.setUp(self)
        self.gh.issues_changed.return_value = (True, "new-etag")
        self.gh.blocked_by_of.return_value = []
        self.gh.authenticated_login.return_value = "configured-user"
        self.gh.app_login.return_value = None

    def issue(self, number, *, association="NONE", login="outsider", labels=(),
              body=""):
        return {"number": number, "title": f"Issue {number}", "body": body,
                "createdAt": iso(self.led.now()),
                "labels": [{"name": label} for label in labels], "comments": [],
                "authorLogin": login, "authorAssociation": association}

    def test_trusted_associations_repository_owner_and_configured_login_are_admitted(self):
        self.ctx.cfg["projects"]["x"]["scope"] = "all"
        self.gh.open_issues.return_value = [
            self.issue(1, association="OWNER"),
            self.issue(2, association="MEMBER"),
            self.issue(3, association="COLLABORATOR"),
            self.issue(4, login="x"),
            self.issue(5, login="configured-user"),
        ]
        sync.sync(self.ctx, "x")
        self.assertEqual({item["number"]: item["state"] for item in self.led.items("x")},
                         {n: "inbox" for n in range(1, 6)})
        self.gh.authenticated_login.assert_called_once_with()

    def test_untrusted_issue_is_held_before_forged_parent_and_state_labels(self):
        self.ctx.cfg["projects"]["x"].update(scope="label", scope_label="custom")
        parent = self.issue(10, association="OWNER", labels=["custom"])
        child = self.issue(11, body="Part of #10", labels=["mahler:ready"])
        self.gh.open_issues.return_value = [parent, child]
        sync.sync(self.ctx, "x")

        held = self.led.item("x", 11)
        self.assertEqual(held["state"], "parked")
        self.assertIsNone(held["parent"])
        self.assertNotIn(held["state"], {"inbox", "ready", "working"})
        state_events = [row["detail"] for row in self.led.q(
            "SELECT detail FROM events WHERE project='x' AND number=11 AND kind='state'")]
        self.assertTrue(any("untrusted issue author @outsider (NONE)" in detail
                            for detail in state_events))
        self.assertEqual(self.led.q("SELECT * FROM runs WHERE project='x' AND number=11"), [])

        child["labels"].append({"name": "custom"})
        sync.sync(self.ctx, "x")
        admitted = self.led.item("x", 11)
        self.assertEqual(admitted["state"], "ready")
        self.assertEqual(admitted["parent"], 10)
        self.assertEqual(self.led.get_kv("intake_hold:x#11"), "")

    def test_mahler_state_label_is_never_an_opt_in_even_if_configured(self):
        self.ctx.cfg["projects"]["x"].update(scope="all", scope_label="mahler:ready")
        self.gh.open_issues.return_value = [
            self.issue(12, labels=["mahler:ready"]),
        ]
        sync.sync(self.ctx, "x")
        self.assertEqual(self.led.item("x", 12)["state"], "parked")

    def test_configured_app_is_admitted_but_other_apps_and_bots_are_held(self):
        self.ctx.cfg["projects"]["x"]["scope"] = "all"
        self.gh.app_login.return_value = "app/project-conductor"
        self.gh.open_issues.return_value = [
            self.issue(20, login="app/project-conductor", association="CONTRIBUTOR"),
            self.issue(21, login="app/other-app", association="CONTRIBUTOR"),
            self.issue(22, login="github-actions[bot]", association="CONTRIBUTOR"),
        ]
        sync.sync(self.ctx, "x")

        self.assertEqual(self.led.item("x", 20)["state"], "inbox")
        for number in (21, 22):
            with self.subTest(number=number):
                self.assertEqual(self.led.item("x", number)["state"], "parked")
                self.assertEqual(self.led.get_kv(f"intake_hold:x#{number}"), "untrusted")

    def test_app_lookup_failure_holds_issue_without_breaking_sync(self):
        from mahler.gh import GHError
        self.ctx.cfg["projects"]["x"]["scope"] = "all"
        self.gh.app_login.side_effect = GHError("offline")
        self.gh.open_issues.return_value = [
            self.issue(23, login="app/project-conductor", association="CONTRIBUTOR"),
        ]
        sync.sync(self.ctx, "x")

        self.gh.app_login.assert_called_once_with()
        self.assertEqual(self.led.item("x", 23)["state"], "parked")
        self.assertEqual(self.led.get_kv("intake_hold:x#23"), "untrusted")

    def test_existing_app_hold_releases_and_restores_body_fields(self):
        self.ctx.cfg["projects"]["x"]["scope"] = "all"
        body = ("Part of #10\nDepends on: #20\n\n## Plan\n"
                "Files: mahler/sync.py, tests/test_sync.py\n\n## Done when\n- [ ] fixed")
        issue = self.issue(24, login="app/project-conductor",
                           association="CONTRIBUTOR", body=body)
        self.gh.open_issues.return_value = [issue]
        sync.sync(self.ctx, "x")
        held = self.led.item("x", 24)
        self.assertEqual(held["state"], "parked")
        self.assertIsNone(held["parent"])
        self.assertEqual(json.loads(held["depends"]), [])
        self.assertEqual(json.loads(held["files"]), [])

        self.gh.app_login.return_value = "app/project-conductor"
        sync.sync(self.ctx, "x")
        released = self.led.item("x", 24)
        self.assertEqual(released["state"], "inbox")
        self.assertEqual(released["parent"], 10)
        self.assertEqual(json.loads(released["depends"]), [20])
        self.assertEqual(json.loads(released["files"]),
                         ["mahler/sync.py", "tests/test_sync.py"])
        self.assertEqual(self.led.get_kv("intake_hold:x#24"), "")

    def test_app_hold_forces_post_upgrade_refresh_despite_unchanged_etag(self):
        self.ctx.cfg["projects"]["x"]["scope"] = "all"
        body = ("Part of #10\nDepends on: #20\n\n## Plan\n"
                "Files: mahler/sync.py, tests/test_sync.py\n\n## Done when\n- [ ] fixed")
        issue = self.issue(25, login="app/project-conductor",
                           association="CONTRIBUTOR", body=body)
        self.led.upsert_item(
            "x", 25, title=issue["title"], issue_body=body,
            created_at=issue["createdAt"], parent=None, depends="[]", files="[]")
        self.led.set_state("x", 25, "parked", "untrusted issue author")
        self.led.set_kv("intake_hold:x#25", "untrusted")
        # Simulate a ledger last synced by the pre-App-trust version: all older
        # migrations and the collection ETag are current, but this migration is absent.
        self.led.set_kv("intake_trust_format:x", "")
        self.led.set_kv("etag:x", "unchanged-etag")
        self.gh.issues_changed.return_value = (False, "unchanged-etag")
        self.gh.app_login.return_value = "app/project-conductor"
        self.gh.open_issues.return_value = [issue]

        sync.sync(self.ctx, "x")

        self.gh.open_issues.assert_called_once_with()
        released = self.led.item("x", 25)
        self.assertEqual(released["state"], "inbox")
        self.assertEqual(released["parent"], 10)
        self.assertEqual(json.loads(released["depends"]), [20])
        self.assertEqual(json.loads(released["files"]),
                         ["mahler/sync.py", "tests/test_sync.py"])
        self.assertEqual(self.led.get_kv("intake_hold:x#25"), "")
        self.assertEqual(self.led.get_kv("intake_trust_format:x"), "1")

        self.gh.open_issues.reset_mock()
        sync.sync(self.ctx, "x")
        self.gh.open_issues.assert_not_called()


class RepositoryAccessAlertTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from contextlib import ExitStack
        from pathlib import Path
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        tmp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.path = str(Path(tmp) / "ledger.db")
        self.led = Ledger(self.path)
        self.addCleanup(lambda: self.led.close())
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"] = {
            name: {"enabled": True, "repo": f"org/{name}", "path": tmp}
            for name in ("work", "home")}
        self.clients = {name: mock.Mock() for name in self.cfg["projects"]}
        for name, client in self.clients.items():
            client.issues_changed.return_value = (False, "etag")
            self.led.set_kv(f"depends_format:{name}", sync.DEPENDS_FORMAT)
            self.led.set_kv(f"unmerged_reconciled:{name}", "1")
            self.led.set_kv(f"release_baseline_checked:{name}", "1")
        # Exercise the real tick sync boundary and real sync (including 304),
        # isolating every unrelated pass from machine state and external services.
        for target in (
            "host_pressure.evaluate", "outbox.drain", "compute_burst", "watchdog", "failures.backfill",
            "expire", "close_finished_parents", "refresh_usage", "resets.spend_banked",
            "relearn", "warmup_pass", "queue_maintenance", "platform_audit.queue",
            "practices_audit.queue", "schedule", "record_holds", "ship",
            "capacity.Observer.observe_paused", "capacity.Observer.flush",
            "mirror_labels", "backup.run_ledger", "digest.maybe_send", "janitor.maybe_run",
        ):
            self.stack.enter_context(mock.patch("mahler.scheduler." + target))
        self.stack.enter_context(mock.patch("mahler.scheduler.relearn_due", return_value=False))
        self.stack.enter_context(mock.patch("mahler.scheduler._project_ok", return_value=True))
        # A busy machine sends its own host-pressure ping (mahler#2344).
        self.stack.enter_context(
            mock.patch("mahler.host_pressure.os.getloadavg", return_value=(0, 0, 0)))
        self.send = self.stack.enter_context(mock.patch("mahler.scheduler.notify.send"))

    def tick(self, work=None, home=None, dry_run=False):
        from mahler.gh import GHError
        for name, error in (("work", work), ("home", home)):
            self.clients[name].issues_changed.side_effect = GHError(error) if error else None
        ctx = scheduler.Ctx(self.cfg, self.led, dry_run=dry_run)
        ctx._gh = {f"org/{name}": client for name, client in self.clients.items()}
        scheduler.tick(ctx)
        return ctx

    def test_outage_restart_recovery_and_project_isolation(self):
        self.tick("HTTP 404: Not Found")
        self.send.assert_not_called()
        self.tick("GraphQL: Could not resolve to a Repository named work")
        self.assertEqual(self.send.call_count, 1)
        args, kwargs = self.send.call_args
        self.assertIn("work", args[1])
        self.assertIn("org/work", args[2])
        self.assertIsNone(kwargs["click"])
        self.assertNotIn("GraphQL", args[2])
        self.tick("http 404", "NOT FOUND")
        self.assertEqual(self.send.call_count, 1)
        self.led.close()
        self.led = Ledger(self.path)
        self.tick("HTTP 404", "not found")
        self.assertEqual(self.send.call_count, 2)  # home's independent second failure
        self.assertEqual(self.clients["home"].issues_changed.call_count, 4)
        self.tick("timeout")
        self.tick("HTTP 404")
        self.tick("HTTP 404")
        self.assertEqual(self.send.call_count, 2)  # unrelated error does not re-arm
        ctx = self.tick()
        self.assertTrue(any("work: GitHub unchanged (304)" in line for line in ctx.lines))
        self.assertFalse(self.led.get_kv("sync_access:work"))
        self.tick("HTTP 404")
        self.assertEqual(self.send.call_count, 2)
        self.tick("HTTP 404")
        self.assertEqual(self.send.call_count, 3)

    def test_nonmatching_breaks_streak_and_dry_run_is_read_only(self):
        for error in ("timeout", "issue 404 failed", "HTTP 4040", "HTTP 500"):
            self.tick("HTTP 404")
            self.tick(error)
            self.assertEqual(json.loads(self.led.get_kv("sync_access:work"))["failures"], 0)
        self.send.assert_not_called()
        previous = self.led.get_kv("sync_access:work")
        for _ in range(3):
            self.tick("HTTP 404", "HTTP 404", dry_run=True)
        self.assertEqual(self.led.get_kv("sync_access:work"), previous)
        self.assertIsNone(self.led.get_kv("sync_access:home"))
        self.send.assert_not_called()
        self.tick("HTTP 404")
        self.send.assert_not_called()
        self.tick("HTTP 404")
        self.send.assert_called_once()

    def test_notification_exception_does_not_stop_sync_or_repeat(self):
        self.send.side_effect = RuntimeError("delivery unavailable")
        self.tick("HTTP 404")
        self.tick("HTTP 404")
        self.tick("HTTP 404")
        self.send.assert_called_once()
        self.assertEqual(self.clients["home"].issues_changed.call_count, 3)


class OpenCompletionTests(unittest.TestCase):
    def setUp(self):
        CapacityMigrationTests.setUp(self)
        self.ctx.cfg['projects']['x']['scope'] = 'all'
        self.gh.issues_changed.return_value = (True, 'new-etag')
        self.gh.blocked_by_of.return_value = []
        self.gh.closing_prs.return_value = []
        self.gh.pr_view.return_value = {'state': 'CLOSED', 'mergedAt': None}
        self.issue = {'number': 1, 'title': 'Lost work', 'body': '',
                      'createdAt': iso(self.led.now()),
                      'labels': [{'name': 'mahler:working'}], 'comments': [],
                      'authorAssociation': 'OWNER'}
        self.gh.open_issues.return_value = [self.issue]

    def completed(self, state='done', pr=88):
        self.led.set_state('x', 1, state, pr=pr, branch='abandoned',
                           attempts=3, mirror='mahler:working')

    def test_closed_unmerged_recovers_both_states_once(self):
        for state in ('done', 'shipped'):
            with self.subTest(state=state):
                self.completed(state)
                self.gh.comment.reset_mock()
                sync.sync(self.ctx, 'x')
                item = self.led.item('x', 1)
                self.assertEqual(item['state'], 'ready')
                self.assertIsNone(item['pr'])
                self.assertIsNone(item['branch'])
                self.assertEqual(item['attempts'], 0)
                self.gh.comment.assert_called_once()
                self.assertIn('not shipped: PR #88 closed without merging',
                              self.gh.comment.call_args.args[1])
                count = len(self.led.q("SELECT * FROM events WHERE kind='completion_unmerged'"))
                sync.sync(self.ctx, 'x')
                self.gh.comment.assert_called_once()
                self.assertEqual(len(self.led.q("SELECT * FROM events WHERE kind='completion_unmerged'")), count)

    def test_merged_or_open_pr_is_not_requeued(self):
        for view in ({'state': 'MERGED'}, {'state': 'CLOSED', 'mergedAt': '2026-10-01T00:00:00Z'},
                     {'state': 'OPEN'}, {}):
            with self.subTest(view=view):
                self.completed()
                self.gh.pr_view.return_value = view
                sync.sync(self.ctx, 'x')
                self.assertEqual(self.led.item('x', 1)['state'], 'done')
        self.gh.comment.assert_not_called()

    def test_merged_replacement_is_not_requeued(self):
        self.completed()
        self.gh.closing_prs.return_value = [{'number': 99, 'state': 'MERGED'}]
        sync.sync(self.ctx, 'x')
        self.assertEqual(self.led.item('x', 1)['state'], 'done')
        self.gh.comment.assert_not_called()

    def test_missing_pr_reported_once_without_requeue(self):
        self.completed(pr=None)
        sync.sync(self.ctx, 'x')
        sync.sync(self.ctx, 'x')
        self.assertEqual(self.led.item('x', 1)['state'], 'done')
        self.assertEqual(len(self.led.q("SELECT * FROM events WHERE kind='completion_missing_pr'")), 1)
        self.gh.pr_view.assert_not_called()
        self.gh.comment.assert_not_called()

    def test_upgrade_forces_full_sync_on_304(self):
        self.completed()
        self.led.set_kv('unmerged_reconciled:x', '')
        self.gh.issues_changed.return_value = (False, 'etag')
        sync.sync(self.ctx, 'x')
        self.assertEqual(self.led.item('x', 1)['state'], 'ready')
        sync.sync(self.ctx, 'x')
        self.gh.open_issues.assert_called_once()

    def test_lookup_and_comment_errors_preserve_state_and_retry(self):
        from mahler.gh import GHError
        for method in (self.gh.pr_view, self.gh.closing_prs, self.gh.comment):
            with self.subTest(method=method):
                self.completed()
                method.side_effect = GHError('offline')
                with self.assertRaises(GHError):
                    sync.sync(self.ctx, 'x')
                self.assertEqual(self.led.item('x', 1)['state'], 'done')
                self.assertEqual(self.led.get_kv('etag:x'), '')
                method.side_effect = None
                sync.sync(self.ctx, 'x')
                self.assertEqual(self.led.item('x', 1)['state'], 'ready')

    def test_existing_comment_and_dry_run(self):
        self.completed()
        self.ctx.dry_run = True
        sync.sync(self.ctx, 'x')
        self.assertEqual(self.led.item('x', 1)['state'], 'done')
        self.gh.pr_view.assert_not_called()
        self.ctx.dry_run = False
        self.issue['comments'] = [{'body': '<!-- mahler:agent -->\n<!-- mahler:unmerged-completion:88 -->',
                                   'createdAt': iso(self.led.now())}]
        sync.sync(self.ctx, 'x')
        self.assertEqual(self.led.item('x', 1)['state'], 'ready')
        self.gh.comment.assert_not_called()


class UnbuiltCloseTests(unittest.TestCase):
    """Closing #1 as not planned or duplicate must not release #2 and #3 (mahler#2363)."""

    KEYS = ("closed_reason:x:1", "closed_open_pr:x:1", "dep_closed_ping:x:1")

    def setUp(self):
        CapacityMigrationTests.setUp(self)
        self.ctx.cfg["projects"]["x"].update(scope="all", enabled=True)
        self.ctx.ping = mock.Mock(return_value=True)
        self.closed = {}                 # number -> GitHub close reason
        self.listed = {1, 2, 3}          # what the open-issue listing returns
        self.body = {1: "", 2: "Depends on: #1", 3: "Depends on: #1"}
        self.comments = {}               # number -> comments in that listing
        gh = self.gh
        gh.issues_changed.return_value = (True, "new-etag")
        gh.open_issues.side_effect = lambda: [
            {"number": n, "title": f"Issue {n}", "body": self.body[n], "labels": [],
             "comments": self.comments.get(n, []),
             "createdAt": iso(self.led.now()), "authorAssociation": "OWNER"}
            for n in sorted(self.listed)]
        gh.issue_state.side_effect = lambda n: "CLOSED" if n in self.closed else "OPEN"
        gh.issue_close_reason.side_effect = lambda n: self.closed[n]
        gh.blocked_by_of.return_value = []
        gh.closing_prs.return_value = []
        gh.issue_comments.return_value = []
        for n in self.body:
            self.led.upsert_item("x", n, state="ready",
                                 sorted_at=iso(self.led.now() - timedelta(days=1)))

    def say_go(self, number, association="OWNER"):
        at = self.led.now() + timedelta(minutes=len(self.comments.get(number, [])))
        self.comments.setdefault(number, []).append(
            {"body": "/mahler go", "createdAt": iso(at), "authorAssociation": association})

    def report_wait(self, number, *on):
        """A run of `number` ended BLOCKED waiting for `on`; the issue doesn't say so."""
        self.body[number] = ""
        self.led.set_kv(f"blocked-deps:x#{number}", json.dumps(on))

    def later(self, **delta):
        now = self.led.now() + timedelta(**delta)
        self.led.now = lambda: now

    def unchanged(self):
        self.gh.issues_changed.return_value = (False, "new-etag")

    def close(self, reason):
        self.closed[1] = reason
        self.listed.discard(1)

    def reopen(self):
        del self.closed[1]
        self.listed.add(1)

    def tick(self):
        """One sync and blocker pass; returns the issues free to build."""
        self.ctx.holds = []
        sync.sync(self.ctx, "x")
        tick.notify_closed_blockers(self.ctx)
        return [it["number"] for _p, role, it in tick._candidates(
            self.ctx, config.enabled_projects(self.ctx.cfg)) if role == "build"]

    def state(self, n=1):
        return self.led.item("x", n)["state"]

    def last_change(self):
        return self.led.q("SELECT detail FROM events WHERE kind='state' AND number=1 "
                          "ORDER BY id DESC LIMIT 1")[0]["detail"]

    def held(self):
        return [(h["number"], h["on"]) for h in self.ctx.holds if h["kind"] == "deps"]

    def titles(self):
        return [c.args[0] for c in self.ctx.ping.call_args_list]

    def test_unbuilt_close_holds_dependents_and_pings_once(self):
        for reason, words in (("not_planned", "not planned"), ("duplicate", "duplicate")):
            with self.subTest(reason=reason):
                self.setUp()
                self.assertEqual(self.tick(), [1])
                self.close(reason)
                for _ in range(3):
                    self.assertEqual(self.tick(), [])
                    self.assertEqual(self.held(), [(2, [1]), (3, [1])])
                self.assertEqual(self.state(), "done")
                self.assertEqual(self.last_change(), f"ready -> done (closed on GitHub as {words})")
                self.assertEqual(self.led.get_kv("closed_reason:x:1"), reason)
                call, = self.ctx.ping.call_args_list
                self.assertIn(f"x#1 closed as {words}", call.args[0])
                self.assertIn("x#2, x#3", call.args[1])

    def test_completed_close_releases_dependents(self):
        for reason in ("completed", None):       # None: closed before GitHub kept a reason
            with self.subTest(reason=reason):
                self.setUp()
                self.close(reason)
                self.assertEqual(self.tick(), [2, 3])
                self.assertEqual(self.last_change(), "ready -> done (closed on GitHub)")
                self.assertFalse(self.led.get_kv("closed_reason:x:1"))
                self.gh.closing_prs.assert_not_called()
                self.ctx.ping.assert_not_called()

    def test_merged_linked_pr_counts_as_built_whatever_the_reason(self):
        self.gh.closing_prs.return_value = [{"number": 99, "state": "MERGED"},
                                            {"number": 98, "state": "OPEN"}]
        self.close("not_planned")
        self.assertEqual(self.tick(), [2, 3])
        self.assertFalse(self.led.get_kv("closed_reason:x:1"))
        self.ctx.ping.assert_not_called()

    def test_open_prs_are_reported_once(self):
        self.led.upsert_item("x", 1, state="verifying", pr=88)
        self.gh.pr_view.return_value = {"state": "OPEN"}
        self.gh.closing_prs.return_value = [
            {"number": 90, "state": "OPEN"}, {"number": 88, "state": "OPEN"},
            {"number": 91, "state": "CLOSED", "mergedAt": None}]
        self.close("not_planned")
        self.tick()
        self.tick()
        event, = self.led.q("SELECT number, detail FROM events WHERE kind='closed_open_pr'")
        self.assertEqual((event["number"], json.loads(event["detail"])),
                         (1, {"reason": "not_planned", "prs": [88, 90]}))
        title, = [t for t in self.titles() if "PR #" in t]
        self.assertEqual(title, "x #1 closed, but PR #88, PR #90 still open")
        self.gh.pr_close.assert_not_called()
        self.gh.closing_prs.assert_called_once_with(1, include_cross_repo=True)

    def test_cross_repository_open_pr_is_reported_once(self):
        from mahler.gh import GH

        for local in (False, True):
            with self.subTest(local=local):
                self.setUp()
                gh = GH("x/y")
                nodes = [{"number": 90, "state": "OPEN",
                          "repository": {"nameWithOwner": "other/repo"}}]
                if local:
                    nodes.insert(0, {"number": 90, "state": "OPEN",
                                     "repository": {"nameWithOwner": "x/y"}})
                gh._gh = mock.Mock(return_value=json.dumps({"data": {"repository": {"issue": {
                    "closedByPullRequestsReferences": {
                        "nodes": nodes,
                        "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}))
                self.gh.closing_prs.side_effect = gh.closing_prs
                self.close("not_planned")
                self.tick()
                self.tick()
                event, = self.led.q("SELECT detail FROM events WHERE kind='closed_open_pr'")
                expected = ([90] if local else []) + ["other/repo#90"]
                self.assertEqual(json.loads(event["detail"]),
                                 {"reason": "not_planned", "prs": expected})
                pr_pings = [c for c in self.ctx.ping.call_args_list
                            if "other/repo#90" in c.args[0]]
                self.assertEqual(len(pr_pings), 1)

    def test_failed_close_lookup_leaves_the_item_and_retries(self):
        for name in ("issue_close_reason", "closing_prs"):
            with self.subTest(method=name):
                self.setUp()
                failing = getattr(self.gh, name)
                works, failing.side_effect = failing.side_effect, GHError("offline")
                self.close("not_planned")
                self.assertEqual(self.tick(), [1])
                self.assertEqual(self.state(), "ready")
                self.assertEqual(self.led.get_kv("etag:x"), "")
                self.assertFalse(self.led.get_kv("closed_reason:x:1"))
                failing.side_effect = works
                self.assertEqual(self.tick(), [])
                self.assertEqual(self.state(), "done")
                self.assertEqual(self.led.get_kv("etag:x"), "new-etag")

    def test_reopened_blocker_goes_back_to_work_and_releases_on_completion(self):
        for sorted_at, back in ((iso(datetime(2026, 9, 1, tzinfo=timezone.utc)), "ready"),
                                (None, "inbox")):
            with self.subTest(back=back):
                self.setUp()
                self.led.upsert_item("x", 1, sorted_at=sorted_at, branch="abandoned", attempts=3)
                self.close("not_planned")
                self.tick()
                self.reopen()
                self.assertEqual(self.tick(), [1] if back == "ready" else [])
                self.assertEqual(self.held(), [(2, [1]), (3, [1])])
                item = self.led.item("x", 1)
                self.assertEqual((item["state"], item["branch"]), (back, None))
                self.assertEqual([self.led.get_kv(k) for k in self.KEYS], [None] * 3)
                self.close("completed")
                self.assertEqual(self.tick(), [2, 3])
                self.assertEqual(len(self.ctx.ping.call_args_list), 1)

    def test_closing_again_after_a_reopen_is_reported_again(self):
        self.close("not_planned")
        self.tick()
        self.reopen()
        self.tick()
        self.close("duplicate")
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.titles(), ["x#1 closed as not planned, but others depend on it",
                                         "x#1 closed as duplicate, but others depend on it"])

    def test_reopen_keeps_a_live_or_merged_pr_and_drops_an_abandoned_one(self):
        for view, state, pr in (({"state": "OPEN"}, "verifying", 88),
                                ({"state": "MERGED"}, "verifying", 88),
                                ({"state": "CLOSED", "mergedAt": None}, "ready", None)):
            with self.subTest(view=view):
                self.setUp()
                self.led.upsert_item("x", 1, state="verifying", pr=88, branch="work")
                self.gh.pr_view.return_value = {"state": "OPEN"}
                self.close("not_planned")
                self.tick()
                self.gh.pr_view.return_value = view
                self.reopen()
                self.tick()
                item = self.led.item("x", 1)
                self.assertEqual((item["state"], item["pr"], item["branch"]),
                                 (state, pr, "work" if pr else None))
                self.assertEqual(self.held(), [(2, [1]), (3, [1])])
                self.assertFalse(self.led.get_kv("closed_reason:x:1"))
                self.gh.comment.assert_not_called()

    def test_unconfirmed_reopen_changes_nothing_and_is_asked_again(self):
        self.led.upsert_item("x", 1, pr=88)
        self.gh.pr_view.return_value = {"state": "CLOSED", "mergedAt": None}
        self.close("not_planned")
        self.tick()
        self.listed.add(1)                       # a listing from before the close
        kept = [self.led.get_kv(k) for k in self.KEYS]
        self.assertEqual(self.tick(), [])
        self.assertEqual((self.state(), self.led.get_kv("etag:x")), ("done", ""))
        self.reopen()
        for method in (self.gh.issue_state, self.gh.pr_view):
            with self.subTest(method=method):
                works, method.side_effect = method.side_effect, GHError("offline")
                self.assertEqual(self.tick(), [])
                self.assertEqual((self.state(), self.led.get_kv("etag:x")), ("done", ""))
                method.side_effect = works
        self.ctx.dry_run = True
        self.tick()
        self.assertEqual(self.state(), "done")
        self.assertEqual([self.led.get_kv(k) for k in self.KEYS], kept)
        self.ctx.dry_run = False
        self.assertEqual(self.tick(), [1])
        self.assertEqual(self.led.get_kv("etag:x"), "new-etag")

    # ---------- the review findings in mahler#2446 ----------

    def test_owner_go_drops_a_wait_only_a_run_reported(self):
        self.report_wait(2, 1)
        self.close("duplicate")
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.held(), [(2, [1]), (3, [1])])
        self.say_go(2, "COLLABORATOR")
        self.assertEqual(self.tick(), [])
        self.say_go(2)
        self.assertEqual(self.tick(), [2])
        self.unchanged()
        self.assertEqual(self.tick(), [2])       # and it stays dropped
        self.assertEqual(self.held(), [(3, [1])])

    def test_owner_go_keeps_every_other_wait(self):
        for declared in ("body", "native"):
            with self.subTest(declared=declared):
                self.setUp()
                self.listed.add(4)
                self.body[4] = ""
                self.led.upsert_item("x", 4, state="working")
                self.report_wait(2, 1, 4)
                if declared == "body":
                    self.body[2] = "Depends on: #1"
                else:
                    self.gh.blocked_by_of.side_effect = lambda n: [1] if n == 2 else []
                self.close("not_planned")
                self.tick()
                self.say_go(2)
                self.tick()
                self.assertEqual(json.loads(self.led.get_kv("blocked-deps:x#2")), [4])
                self.assertEqual(sorted(dict(self.held())[2]), [1, 4])

    def test_native_dependency_is_not_described_as_a_run_only_wait(self):
        from mahler.console import state

        native = [1]
        self.gh.blocked_by_of.side_effect = lambda n: list(native) if n == 2 else []
        self.body[3] = ""
        self.report_wait(2, 1)
        self.close("duplicate")
        self.assertEqual(self.tick(), [3])
        message = self.ctx.ping.call_args.args[1]
        self.assertIn("remove the dependency", message)
        self.assertNotIn("/mahler go", message)
        hold, = state._dependency_hold_reasons(
            self.ctx.cfg, [{"project": "x", "number": 2, "on": [1]}], {}, self.led)
        self.assertIn("Remove the dependency", hold["text"])
        self.assertNotIn("/mahler go", hold["text"])

        self.say_go(2)
        self.assertEqual(self.tick(), [3])
        self.assertEqual(dict(self.held())[2], [1])

        native.clear()
        self.report_wait(2, 1)
        self.tick()
        hold, = state._dependency_hold_reasons(
            self.ctx.cfg, [{"project": "x", "number": 2, "on": [1]}], {}, self.led)
        self.assertIn("/mahler go", hold["text"])
        self.say_go(2)
        self.assertEqual(self.tick(), [2, 3])

    def test_native_dependency_snapshot_upgrades_on_unchanged_poll(self):
        from mahler import ci_blockers

        self.report_wait(2, 1)
        self.gh.blocked_by_of.side_effect = lambda n: [1] if n == 2 else []
        self.close("duplicate")
        self.tick()
        self.led.set_kv("depends_format:x", "5")
        self.unchanged()
        self.gh.open_issues.reset_mock()
        self.ctx.dry_run = True
        self.tick()
        self.assertEqual(self.led.get_kv("depends_format:x"), "5")
        self.ctx.dry_run = False
        self.tick()
        self.assertEqual(self.gh.open_issues.call_count, 2)
        self.assertFalse(ci_blockers.only_run_reported(self.ctx.cfg, self.led, "x", 2, ("x", 1)))

    def test_blocker_finished_after_its_close_releases_dependents(self):
        def merge_by_hand():
            self.gh.pr_view.return_value = {"state": "MERGED"}

        def correct_the_reason():
            self.closed[1] = "completed"

        for finish in (merge_by_hand, correct_the_reason):
            for quiet in (True, False):
                with self.subTest(finish=finish.__name__, unchanged_poll=quiet):
                    self.setUp()
                    self.led.upsert_item("x", 1, state="verifying", pr=88)
                    self.gh.pr_view.return_value = {"state": "OPEN"}
                    self.close("not_planned")
                    self.tick()
                    finish()
                    if quiet:
                        self.unchanged()
                    self.assertEqual(self.tick(), [])          # read a moment ago
                    self.assertEqual(self.gh.issue_close_reason.call_count, 1)
                    self.later(minutes=31)
                    self.assertEqual(self.tick(), [2, 3])
                    self.assertEqual((self.state(), self.led.closed_unbuilt()), ("done", {}))

    def test_recheck_ignores_a_reopened_blocker(self):
        """GitHub's reason for a reopened issue isn't an unbuilt one either."""
        self.close("not_planned")
        self.tick()
        self.unchanged()
        self.reopen()
        self.gh.issue_close_reason.side_effect = lambda n: None
        self.later(minutes=31)
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.led.get_kv("closed_reason:x:1"), "not_planned")

    def test_recheck_is_throttled_even_when_it_fails(self):
        self.close("not_planned")
        self.tick()
        self.unchanged()
        self.closed[1] = "completed"
        works = self.gh.issue_close_reason.side_effect
        self.gh.issue_close_reason.side_effect = GHError("offline")
        self.later(minutes=31)
        self.assertEqual([self.tick(), self.tick()], [[], []])
        self.assertEqual(self.gh.issue_close_reason.call_count, 2)
        self.gh.issue_close_reason.side_effect = works
        self.later(minutes=31)
        self.assertEqual(self.tick(), [2, 3])

    def test_recheck_reads_only_blockers_something_waits_for(self):
        self.body.update({2: "", 3: ""})
        self.close("not_planned")
        self.tick()
        self.later(hours=1)
        self.assertEqual(self.tick(), [2, 3])
        self.assertEqual(self.gh.issue_close_reason.call_count, 1)
        # A repo-wide CI hold waits for its tracker without a `depends` entry.
        self.led.set_kv("ci_blocker:x", json.dumps({"number": 1, "reason": "red"}))
        self.assertEqual(self.tick(), [])
        self.closed[1] = "completed"
        self.later(hours=1)
        self.assertEqual(self.tick(), [2, 3])

    def test_dry_run_leaves_a_close_for_the_next_real_tick(self):
        etag = ["open"]
        self.gh.issues_changed.side_effect = lambda seen: (seen != etag[0], etag[0])
        self.led.upsert_item("x", 1, state="verifying", pr=88)
        self.gh.pr_view.return_value = {"state": "OPEN"}
        self.tick()
        self.close("not_planned")
        etag[0] = "closed"
        self.ctx.dry_run = True
        self.tick()
        self.assertEqual(self.state(), "verifying")
        self.assertEqual([self.led.get_kv(k) for k in self.KEYS], [None] * 3)
        self.ctx.ping.assert_not_called()
        self.ctx.dry_run = False
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.state(), "done")
        self.assertEqual(self.titles(), ["x #1 closed, but PR #88 still open",
                                         "x#1 closed as not planned, but others depend on it"])
        # The same goes for a reopen: a dry run must not use up the poll that shows it.
        self.reopen()
        etag[0] = "reopened"
        self.ctx.dry_run = True
        self.tick()
        self.ctx.dry_run = False
        self.tick()
        self.assertEqual(self.state(), "verifying")


class SelfFiledRejectionSyncTests(unittest.TestCase):
    def setUp(self):
        MissingScopeTests.setUp(self)
        self.gh.open_issues.return_value = []

    def test_counts_only_named_families_on_full_and_unchanged_sync(self):
        def issue(title, body="", reason="COMPLETED"):
            return {"title": title, "body": body, "labels": [],
                    "closedAt": iso(self.led.now()), "stateReason": reason}
        self.gh.closed_issues_30d.return_value = [
            issue("Review follow-up: finding", reason="NOT_PLANNED"),
            issue("Practices: duplicate", reason="DUPLICATE"),
            issue("Practices: proposal"),
            issue("other", "<!-- mahler:practices-audit:abc -->"),
            issue("Repo-wide CI failure: checks"),
            issue("Post-merge deploy fail: x#1"),
            issue("renamed", "<!-- mahler:post-merge-failure project=x -->"),
            issue("Platform Tier/Capability Assumptions Audit"),
            issue("Unrelated", reason="NOT_PLANNED"),
        ]
        for changed in (True, False):
            self.gh.issues_changed.return_value = (changed, "etag")
            sync.sync(self.ctx, "x")
            metric = json.loads(self.led.get_kv("self_filed_rejection:x"))
            self.assertEqual((metric["closed"], metric["not_planned"], metric["percent"]),
                             (8, 1, round(100 / 8, 2)))
            self.assertEqual(metric["window_days"], 30)
            self.assertEqual(metric["sampled_at"], iso(self.led.now()))

    def test_empty_failure_and_dry_run(self):
        self.gh.closed_issues_30d.return_value = []
        sync.sync(self.ctx, "x")
        key = "self_filed_rejection:x"
        previous = self.led.get_kv(key)
        self.assertEqual(json.loads(previous)["percent"], None)
        for bad in (GHError("offline"), ValueError("malformed")):
            self.gh.closed_issues_30d.side_effect = bad
            sync.sync(self.ctx, "x")
            self.assertEqual(self.led.get_kv(key), previous)
        self.gh.closed_issues_30d.side_effect = None
        self.ctx.dry_run = True
        self.gh.closed_issues_30d.reset_mock()
        sync.sync(self.ctx, "x")
        self.gh.closed_issues_30d.assert_not_called()
        self.assertEqual(self.led.get_kv(key), previous)


class BacklogSnapshotSyncTests(unittest.TestCase):
    """sync records the net-backlog snapshot from data in hand (mahler#1104)."""

    def setUp(self):
        MissingScopeTests.setUp(self)

    issue = MissingScopeTests.issue

    def test_full_sync_records_in_scope_count_for_label_projects(self):
        self.gh.open_issues.return_value = [
            self.issue(1, 25, ["custom"]), self.issue(2, 25, ["custom"]),
            self.issue(3, 25), self.issue(4, 1)]
        sync.sync(self.ctx, "x")
        self.assertEqual(self.led.last_backlog("x")["open_count"], 2)

    def test_all_scope_counts_every_open_issue_once_per_hour(self):
        self.ctx.cfg["projects"]["x"]["scope"] = "all"
        self.gh.open_issues.return_value = [self.issue(1, 25), self.issue(2, 1)]
        sync.sync(self.ctx, "x")
        self.gh.open_issues.return_value = [self.issue(1, 25)]
        sync.sync(self.ctx, "x")                    # same hour: throttled
        rows = self.led.q("SELECT open_count FROM backlog_snapshots WHERE project='x'")
        self.assertEqual([r["open_count"] for r in rows], [2])

    def test_304_reuses_last_count_without_fetching(self):
        self.led.record_backlog("x", 7, at=self.led.now() - timedelta(hours=2))
        self.gh.issues_changed.return_value = (False, "etag")
        sync.sync(self.ctx, "x")
        self.gh.open_issues.assert_not_called()
        rows = self.led.q("SELECT at, open_count FROM backlog_snapshots WHERE project='x'"
                          " ORDER BY at")
        self.assertEqual([(r["at"], r["open_count"]) for r in rows][-1],
                         (iso(self.led.now()), 7))
        self.assertEqual(len(rows), 2)

    def test_304_without_history_records_nothing(self):
        self.gh.issues_changed.return_value = (False, "etag")
        sync.sync(self.ctx, "x")
        self.assertIsNone(self.led.last_backlog("x"))

    def test_dry_run_records_nothing(self):
        self.ctx.dry_run = True
        self.gh.open_issues.return_value = [self.issue(1, 25, ["custom"])]
        sync.sync(self.ctx, "x")
        self.assertIsNone(self.led.last_backlog("x"))

    def test_raising_record_backlog_does_not_break_sync(self):
        self.gh.open_issues.return_value = [self.issue(4, 25, ["custom"])]
        with mock.patch.object(self.led, "record_backlog", side_effect=RuntimeError("disk")):
            sync.sync(self.ctx, "x")
        self.assertEqual([i["number"] for i in self.led.items("x")], [4])
        self.assertTrue(any("backlog snapshot failed: disk" in line for line in self.ctx.lines))
        self.gh.issues_changed.return_value = (False, "etag")
        self.led.record_backlog("x", 1, at=self.led.now() - timedelta(hours=2))
        with mock.patch.object(self.led, "record_backlog", side_effect=RuntimeError("disk")):
            sync.sync(self.ctx, "x")                # the 304 path too


class DiscussionContextTests(unittest.TestCase):
    def test_caches_last_relevant_comment_even_when_already_seen(self):
        led = Ledger(':memory:')
        self.addCleanup(led.close)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg['projects']['x'] = {'repo': 'x/y', 'path': '.'}
        ctx = scheduler.Ctx(cfg, led, dry_run=False)
        led.upsert_item('x', 1, state='ready', last_comment_at='2026-10-20T00:00:00+00:00')
        sync._process_comments(ctx, 'x', led.item('x', 1), [
            {'createdAt': '2026-10-19T00:00:00Z', 'body': 'Relevant <text>', 'author': {'login': 'x'}},
            {'createdAt': '2026-10-20T00:00:00Z', 'body': '<!-- mahler:agent -->\nLatest blocker'}])
        self.assertEqual(led.get_kv('console-comment:x#1'), '<!-- mahler:agent -->\nLatest blocker')


class CommentCursorCollisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "ledger.db")
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["x"] = {"repo": "owner/repo", "path": "."}
        self.gh = mock.MagicMock()
        self.open_ledger()
        self.addCleanup(lambda: self.led.close())

    def open_ledger(self):
        self.led = Ledger(self.path)
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.ctx.gh = lambda project: self.gh

    def restart(self):
        self.led.close()
        self.open_ledger()

    def comment(self, body, ident=None):
        comment = {"createdAt": "2026-11-23T20:00:00Z", "body": body,
                   "author": {"login": "owner"}, "authorAssociation": "OWNER"}
        if ident is not None:
            comment["id"] = ident
        return comment

    def poll(self, stream, comments):
        item = self.led.item("x", 1)
        if stream == "issue":
            sync._process_comments(self.ctx, "x", item, comments)
        else:
            self.gh.issue_comments.return_value = comments
            self.assertTrue(sync._process_pr_comments(self.ctx, "x", item))

    def test_later_same_second_comment_is_applied_once_after_restart(self):
        for stream in ("issue", "pr"):
            for has_ids in (True, False):
                with self.subTest(stream=stream, has_ids=has_ids):
                    self.led.upsert_item("x", 1, state="working", pr=42 if stream == "pr" else None,
                                         last_comment_at=None)
                    self.led.set_kv("pr-last-comment:x#42", None)
                    old = self.comment("ordinary comment", 101 if has_ids else None)
                    new = self.comment("the answer" if stream == "issue" else "/mahler park",
                                       102 if has_ids else None)
                    self.poll(stream, [old])
                    self.restart()
                    self.led.set_state("x", 1, "needs_you" if stream == "issue" else "working")
                    self.poll(stream, [old, new])
                    self.assertEqual(self.led.item("x", 1)["state"],
                                     "inbox" if stream == "issue" else "parked")
                    self.restart()
                    self.led.set_state("x", 1, "needs_you" if stream == "issue" else "working")
                    self.poll(stream, [old, new])
                    self.assertEqual(self.led.item("x", 1)["state"],
                                     "needs_you" if stream == "issue" else "working")

    def test_legacy_cursor_baselines_existing_comments_then_accepts_collision(self):
        for stream in ("issue", "pr"):
            with self.subTest(stream=stream):
                self.led.upsert_item("x", 1, state="working", pr=42 if stream == "pr" else None,
                                     last_comment_at="2026-11-23T20:00:00+00:00")
                self.led.set_kv("pr-last-comment:x#42", "2026-11-23T20:00:00+00:00")
                old = self.comment("/mahler park", 201)
                new = self.comment("the answer" if stream == "issue" else "/mahler park", 202)
                self.poll(stream, [old])
                self.assertEqual(self.led.item("x", 1)["state"], "working")
                self.restart()
                self.led.set_state("x", 1, "needs_you" if stream == "issue" else "working")
                self.poll(stream, [old, new])
                self.assertEqual(self.led.item("x", 1)["state"],
                                 "inbox" if stream == "issue" else "parked")
                self.led.set_state("x", 1, "needs_you" if stream == "issue" else "working")
                self.poll(stream, [old, new])
                self.assertEqual(self.led.item("x", 1)["state"],
                                 "needs_you" if stream == "issue" else "working")

    def test_graphql_and_rest_identity_do_not_replay_same_comment(self):
        self.led.upsert_item("x", 1, state="working")
        old = self.comment("/mahler park", "IC_graphql")
        old["url"] = "https://github.com/owner/repo/issues/1#issuecomment-201"
        self.poll("issue", [old])
        self.assertEqual(self.led.item("x", 1)["state"], "parked")
        self.restart()
        self.led.set_state("x", 1, "working")
        rest_comment = dict(old, id=201)
        self.poll("issue", [rest_comment])
        self.assertEqual(self.led.item("x", 1)["state"], "working")


class CappedIssueCommentsTests(unittest.TestCase):
    def setUp(self):
        CapacityMigrationTests.setUp(self)
        self.ctx.cfg["projects"]["x"]["scope"] = "all"
        self.gh.issues_changed.return_value = (True, "new-etag")
        self.gh.blocked_by_of.return_value = []
        self.old = [self.comment(i, "<!-- mahler:agent -->\nOld note") for i in range(100)]
        self.led.upsert_item("x", 1, state="ready", last_comment_at=self.old[-1]["createdAt"])
        self.issue = self.make_issue(1, self.old)
        self.gh.open_issues.return_value = [self.issue]

    def comment(self, minute, body):
        return {"createdAt": iso(datetime(2026, 9, 1, tzinfo=timezone.utc)
                                 + timedelta(minutes=minute)),
                "body": body, "author": {"login": "x"}, "authorAssociation": "OWNER"}

    def make_issue(self, number, comments):
        return {"number": number, "title": "Issue", "body": "", "labels": [],
                "createdAt": iso(self.led.now()), "comments": comments,
                "authorAssociation": "OWNER"}

    def test_newest_command_processed_once_and_cached(self):
        newest = self.comment(100, "/mahler park")
        self.gh.issue_comments.return_value = self.old + [newest]
        sync.sync(self.ctx, "x")
        self.assertEqual(self.led.item("x", 1)["state"], "parked")
        self.assertEqual(self.led.item("x", 1)["last_comment_at"], newest["createdAt"])
        self.assertEqual(self.led.get_kv("console-comment:x#1"), newest["body"])
        sync.sync(self.ctx, "x")
        self.assertEqual(sum("instruction 'park'" in line for line in self.ctx.lines), 1)
        self.assertEqual(self.gh.issue_comments.call_count, 2)

    def test_commands_processed_in_timestamp_order(self):
        first = self.comment(100, "/mahler park")
        second = self.comment(101, "/mahler go")
        self.gh.issue_comments.return_value = self.old + [second, first]
        sync.sync(self.ctx, "x")
        self.assertEqual(self.led.item("x", 1)["state"], "ready")
        self.assertEqual(self.led.item("x", 1)["last_comment_at"], second["createdAt"])
        instructions = [line for line in self.ctx.lines if "instruction '" in line]
        self.assertEqual(len(instructions), 2)
        self.assertIn("instruction 'park'", instructions[0])
        self.assertIn("instruction 'go'", instructions[1])

    def test_short_list_does_not_fetch_comments(self):
        self.issue["comments"] = self.old[:99]
        sync.sync(self.ctx, "x")
        self.gh.issue_comments.assert_not_called()

    def test_newest_plain_answer_resumes_needs_you(self):
        self.led.set_state("x", 1, "needs_you")
        newest = self.comment(100, "Use the first option")
        self.gh.issue_comments.return_value = self.old + [newest]
        sync.sync(self.ctx, "x")
        self.assertEqual(self.led.item("x", 1)["state"], "inbox")
        self.assertEqual(self.led.item("x", 1)["last_comment_at"], newest["createdAt"])

    def test_failed_fetch_retries_without_losing_cursor_or_other_items(self):
        self.led.set_kv("etag:x", "old-etag")
        self.gh.open_issues.return_value.append(
            self.make_issue(2, [self.comment(100, "/mahler park")]))
        self.gh.issue_comments.side_effect = [GHError("offline"), self.old + [
            self.comment(100, "/mahler park")]]
        sync.sync(self.ctx, "x")
        self.assertEqual(self.led.item("x", 1)["last_comment_at"], self.old[-1]["createdAt"])
        self.assertEqual(self.led.item("x", 1)["state"], "ready")
        self.assertEqual(self.led.item("x", 2)["state"], "parked")
        self.assertFalse(self.led.get_kv("etag:x"))
        sync.sync(self.ctx, "x")
        self.assertEqual(self.led.item("x", 1)["state"], "parked")
        self.assertEqual(self.gh.issue_comments.call_count, 2)

    def test_reconciliation_sees_marker_beyond_list_cap(self):
        self.led.set_state("x", 1, "done", pr=88)
        self.gh.pr_view.return_value = {"state": "CLOSED", "mergedAt": None}
        self.gh.closing_prs.return_value = []
        marker = self.comment(100, "<!-- mahler:agent -->\n<!-- mahler:unmerged-completion:88 -->")
        self.gh.issue_comments.return_value = self.old + [marker]
        sync.sync(self.ctx, "x")
        self.assertEqual(self.led.item("x", 1)["state"], "ready")
        self.gh.comment.assert_not_called()

    def test_failed_fetch_does_not_reconcile_using_truncated_comments(self):
        self.led.set_state("x", 1, "done", pr=88)
        self.gh.issue_comments.side_effect = GHError("offline")
        sync.sync(self.ctx, "x")
        self.assertEqual(self.led.item("x", 1)["state"], "done")
        self.gh.comment.assert_not_called()
        self.gh.pr_view.assert_not_called()


class PRCommentTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(':memory:')
        self.addCleanup(self.led.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg['projects']['x'] = {'repo': 'owner/repo', 'path': '.'}
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh = mock.MagicMock()
        self.ctx.gh = lambda project: self.gh

    def test_parse_command_stop(self):
        self.assertEqual(parse_command("/mahler stop"), ("stop", None))
        self.assertEqual(parse_command("  /mahler stop  "), ("stop", None))
        self.assertEqual(parse_command("/mahler stop now"), ("stop", "now"))

    def test_apply_instruction_stop(self):
        self.led.upsert_item('x', 1, state='working')
        run_id = self.led.create_run(project='x', number=1, role='build', platform='claude', epoch=1, status='running')
        sync._apply_instruction(self.ctx, 'x', self.led.item('x', 1), 'stop', None, is_owner=True)
        self.assertEqual(self.led.item('x', 1)['state'], 'parked')
        self.assertEqual(self.led.run(run_id)['stop_reason'], 'parked')

    def test_pr_comment_stop_and_park_by_owner(self):
        self.led.upsert_item('x', 1, state='working', pr=42)
        run_id = self.led.create_run(project='x', number=1, role='fix', platform='claude', epoch=1, status='running')
        self.gh.issue_comments.return_value = [
            {'createdAt': '2026-11-23T20:00:00Z', 'body': '/mahler stop',
             'author': {'login': 'owner'}, 'authorAssociation': 'OWNER'}
        ]
        sync._process_pr_comments(self.ctx, 'x', self.led.item('x', 1))
        self.assertEqual(self.led.item('x', 1)['state'], 'parked')
        self.assertEqual(self.led.run(run_id)['stop_reason'], 'parked')
        self.assertEqual(self.led.get_kv('pr-last-comment:x#42'), '2026-11-23T20:00:00+00:00')

    def test_pr_comment_park_by_owner(self):
        self.led.upsert_item('x', 1, state='working', pr=42)
        run_id = self.led.create_run(project='x', number=1, role='fix', platform='claude', epoch=1, status='running')
        self.gh.issue_comments.return_value = [
            {'createdAt': '2026-11-23T20:00:00Z', 'body': '/mahler park',
             'author': {'login': 'owner'}, 'authorAssociation': 'OWNER'}
        ]
        sync._process_pr_comments(self.ctx, 'x', self.led.item('x', 1))
        self.assertEqual(self.led.item('x', 1)['state'], 'parked')
        self.assertEqual(self.led.run(run_id)['stop_reason'], 'parked')

    def test_pr_comment_by_non_owner_ignored(self):
        self.led.upsert_item('x', 1, state='working', pr=42)
        run_id = self.led.create_run(project='x', number=1, role='fix', platform='claude', epoch=1, status='running')
        self.gh.issue_comments.return_value = [
            {'createdAt': '2026-11-23T20:00:00Z', 'body': '/mahler stop',
             'author': {'login': 'attacker'}, 'authorAssociation': 'CONTRIBUTOR'}
        ]
        sync._process_pr_comments(self.ctx, 'x', self.led.item('x', 1))
        self.assertEqual(self.led.item('x', 1)['state'], 'working')
        self.assertIsNone(self.led.run(run_id)['stop_reason'])

    def test_pr_comment_plain_does_not_resume_failed(self):
        self.led.upsert_item('x', 1, state='failed', pr=42)
        self.gh.issue_comments.return_value = [
            {'createdAt': '2026-11-23T20:00:00Z', 'body': 'I fixed the issue on main',
             'author': {'login': 'owner'}, 'authorAssociation': 'OWNER'}
        ]
        sync._process_pr_comments(self.ctx, 'x', self.led.item('x', 1))
        self.assertEqual(self.led.item('x', 1)['state'], 'failed')

    def test_pr_comment_cursor_no_replay(self):
        self.led.upsert_item('x', 1, state='working', pr=42)
        self.led.set_kv('pr-last-comment:x#42', '2026-11-23T20:00:00+00:00')
        self.gh.issue_comments.return_value = [
            {'createdAt': '2026-11-23T19:59:00Z', 'body': '/mahler park',
             'author': {'login': 'owner'}, 'authorAssociation': 'OWNER'},
            {'createdAt': '2026-11-23T20:00:00Z', 'body': '/mahler park',
             'author': {'login': 'owner'}, 'authorAssociation': 'OWNER'},
        ]
        sync._process_pr_comments(self.ctx, 'x', self.led.item('x', 1))
        self.assertEqual(self.led.item('x', 1)['state'], 'working')

    def test_pr_comment_skips_agent_comments(self):
        self.led.upsert_item('x', 1, state='working', pr=42)
        self.gh.issue_comments.return_value = [
            {'createdAt': '2026-11-23T20:00:00Z', 'body': '<!-- mahler:agent -->\n/mahler park',
             'author': {'login': 'owner'}, 'authorAssociation': 'OWNER'}
        ]
        sync._process_pr_comments(self.ctx, 'x', self.led.item('x', 1))
        self.assertEqual(self.led.item('x', 1)['state'], 'working')

    def test_pr_comment_gh_error_is_exception_safe(self):
        self.led.upsert_item('x', 1, state='working', pr=42)
        self.gh.issue_comments.side_effect = GHError("api 500")
        sync._process_pr_comments(self.ctx, 'x', self.led.item('x', 1))
        self.assertEqual(self.led.item('x', 1)['state'], 'working')
        self.assertTrue(any("error reading PR #42 comments" in line for line in self.ctx.lines))

    def test_full_sync_retries_pr_comments_after_transient_read_failure(self):
        self.cfg["projects"]["x"]["scope"] = "all"
        self.gh.blocked_by_of.return_value = []
        self.led.set_kv("depends_format:x", sync.DEPENDS_FORMAT)
        self.led.set_kv("unmerged_reconciled:x", "1")
        self.led.set_kv("release_baseline_checked:x", "1")
        self.led.upsert_item("x", 1, state="working", pr=42)
        run_id = self.led.create_run(project="x", number=1, role="fix",
                                     platform="claude", epoch=1, status="running")
        issue = {
            "number": 1, "title": "Fix", "body": "",
            "createdAt": iso(self.led.now()), "labels": [], "comments": [],
            "authorAssociation": "OWNER", "authorLogin": "owner",
        }
        self.gh.issues_changed.side_effect = (
            lambda etag: (False, etag) if etag else (True, "collection-etag"))
        self.gh.open_issues.return_value = [issue]
        self.gh.issue_comments.side_effect = [
            GHError("api 500"),
            [{"createdAt": "2026-11-23T20:00:00Z", "body": "/mahler stop",
              "author": {"login": "owner"}, "authorAssociation": "OWNER"}],
        ]

        sync.sync(self.ctx, "x")
        self.assertEqual(self.led.get_kv("etag:x"), "")
        sync.sync(self.ctx, "x")

        self.assertEqual(self.gh.issue_comments.call_count, 2)
        self.assertEqual(self.led.item("x", 1)["state"], "parked")
        self.assertEqual(self.led.run(run_id)["stop_reason"], "parked")
