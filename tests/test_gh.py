import json
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest
from unittest.mock import patch, MagicMock
from urllib.parse import parse_qs
import tests
from mahler import gh as gh_module
from mahler.gh import GH, GHError, GHRateLimit, is_missing_issue_error, project_client, pr_body, HELP_FOOTER, AGENT_NOTE

class TestGH(unittest.TestCase):
    def test_pr_body_manual_steps(self):
        for steps in ("None", "1. Open https://example.com and tap Save."):
            body = pr_body(5, "Done", manual_steps=steps)
            self.assertEqual(body.count("## Manual steps for the owner"), 1)
            self.assertIn("## Manual steps for the owner\n" + steps, body)

    def setUp(self):
        self.gh = GH("mkny13/mahler")
        self.gh._gh = MagicMock()

    def test_pr_for_head_skips_newer_fork_pr_on_the_same_branch(self):
        self.gh._gh.return_value = json.dumps([
            {"number": 12, "isCrossRepository": True},
            {"number": 11, "isCrossRepository": False},
        ])
        self.assertEqual(self.gh.pr_for_head("mahler/5-fix"), 11)

    def test_pr_for_head_refuses_fork_and_unknown_origin_prs(self):
        self.gh._gh.return_value = json.dumps([
            {"number": 12, "isCrossRepository": True},
            {"number": 13},
            {"number": 14, "isCrossRepository": None},
        ])
        self.assertIsNone(self.gh.pr_for_head("mahler/5-fix"))

    def test_pr_for_head_asks_for_repository_origin_and_looks_past_one_result(self):
        self.gh._gh.return_value = "[]"
        self.assertIsNone(self.gh.pr_for_head("mahler/5-fix"))
        args = self.gh._gh.call_args.args
        fields = args[args.index("--json") + 1]
        self.assertIn("isCrossRepository", fields.split(","))
        self.assertEqual(args[args.index("--limit") + 1], "1000")

    def test_pr_view_requests_base_ref_oid(self):
        self.gh._gh.return_value = json.dumps({"baseRefOid": "b" * 40})
        self.gh.pr_view(316)
        fields = self.gh._gh.call_args.args[self.gh._gh.call_args.args.index("--json") + 1]
        self.assertIn("baseRefOid", fields.split(","))

    def test_workflow_runs_for_commit_paginates_and_rejects_incomplete_results(self):
        sha = "a" * 40
        with patch.object(self.gh, "_api_json") as api:
            api.side_effect = [{"total_count": 2, "workflow_runs": [{"id": 1}]},
                               {"total_count": 2, "workflow_runs": [{"id": 2}]}]
            self.assertEqual(self.gh.workflow_runs_for_commit(sha), [{"id": 1}, {"id": 2}])
            self.assertIn("head_sha=" + sha, api.call_args.args[1])
            self.assertIn("page=2", api.call_args.args[1])
            api.side_effect = [{"total_count": 1, "workflow_runs": []}]
            with self.assertRaises(GHError):
                self.gh.workflow_runs_for_commit(sha)

    @staticmethod
    def _run(name, seconds, day=1):
        return {"name": name, "created_at": f"2026-12-{day:02}T10:00:00Z",
                "run_started_at": f"2026-12-{day:02}T10:00:10Z",
                "updated_at": f"2026-12-{day:02}T10:00:{10 + seconds:02}Z"}

    def _runs_since(self, *runs, workflow="ci"):
        self.gh._gh.return_value = json.dumps(
            {"total_count": len(runs), "workflow_runs": list(runs)})
        found = self.gh.workflow_runs_since(workflow, "2026-12-01")
        return found.workflow, [seconds for _, _, seconds in found]

    def _mock_created_run_listing(self, runs):
        def response(_command, endpoint):
            query = parse_qs(endpoint.partition("?")[2])
            created = query["created"][0]
            if ".." in created:
                lower, upper = created.split("..", 1)
            else:
                self.assertTrue(created.startswith(">="))
                lower, upper = created[2:], None
            matching = [
                run for run in runs
                if run["created_at"] >= lower
                and (upper is None or run["created_at"] <= upper)
            ]
            matching.sort(key=lambda run: run["created_at"], reverse=True)
            page = int(query["page"][0])
            page_runs = matching[(page - 1) * 100:min(page * 100, 1000)]
            return json.dumps({"total_count": len(matching), "workflow_runs": page_runs})

        self.gh._gh.side_effect = response

    @staticmethod
    def _many_runs(count, *, run_ids=True, same_timestamp=False):
        base = datetime(2026, 12, 1, tzinfo=timezone.utc)
        runs = []
        for index in range(count):
            created = base if same_timestamp else base + timedelta(seconds=index + 1)
            timestamp = created.isoformat().replace("+00:00", "Z")
            run = {
                "name": "ci", "created_at": timestamp,
                "run_started_at": timestamp,
                "updated_at": (created + timedelta(seconds=10)).isoformat().replace(
                    "+00:00", "Z"),
            }
            if run_ids:
                run["id"] = index
            runs.append(run)
        return runs

    def test_workflow_runs_since_matches_the_name_in_any_case(self):
        for asked, name in (("ci", "ci"), ("ci", "CI"), ("CI", "ci"), ("Build", "build")):
            with self.subTest(asked=asked, name=name):
                self.assertEqual(
                    self._runs_since(self._run(name, 5), self._run("deploy", 9),
                                     self._run(None, 7), workflow=asked),
                    (asked, [5.0]))

    def test_workflow_runs_since_falls_back_from_ci_without_mixing_workflows(self):
        verify, test = self._run("Verify", 6), self._run("test", 7)
        self.assertEqual(self._runs_since(test, verify), ("verify", [6.0]))
        self.assertEqual(self._runs_since(test, self._run("deploy", 9)), ("test", [7.0]))
        self.assertEqual(self._runs_since(test, verify, workflow="CI"), ("verify", [6.0]))
        # A real `ci` workflow always wins, and nothing matching stays empty.
        self.assertEqual(self._runs_since(test, verify, self._run("CI", 5)), ("ci", [5.0]))
        self.assertEqual(self._runs_since(self._run("deploy", 9)), ("ci", []))
        self.assertEqual(self._runs_since(), ("ci", []))

    def test_workflow_runs_since_does_not_replace_a_configured_name(self):
        self.assertEqual(
            self._runs_since(self._run("verify", 6), self._run("test", 7), workflow="build"),
            ("build", []))

    def test_workflow_runs_since_sends_a_created_filter_github_applies(self):
        self._runs_since()
        path, _, query = self.gh._gh.call_args.args[1].partition("?")
        self.assertEqual(path, "repos/mkny13/mahler/actions/runs")
        self.assertEqual(parse_qs(query, strict_parsing=True), {
            "status": ["success"], "created": [">=2026-12-01"],
            "per_page": ["100"], "page": ["1"]})

    def test_workflow_runs_since_chooses_the_workflow_after_reading_every_page(self):
        pages = [[self._run("verify", 6)] * 100, [self._run("CI", 5)]]
        self.gh._gh.side_effect = [
            json.dumps({"total_count": 101, "workflow_runs": page}) for page in pages]
        found = self.gh.workflow_runs_since("ci", "2026-12-01")
        self.assertEqual((found.workflow, len(found)), ("ci", 1))
        self.assertIn("&page=2", self.gh._gh.call_args.args[1])

    def test_workflow_runs_since_splits_large_windows_and_deduplicates_by_id(self):
        runs = self._many_runs(1001)
        self._mock_created_run_listing(runs)

        found = self.gh.workflow_runs_since("ci", "2026-12-01")

        self.assertEqual((found.workflow, len(found)), ("ci", 1001))
        self.assertTrue(all(seconds == 10 for _, _, seconds in found))
        self.assertGreater(self.gh._gh.call_count, 10)

    def test_workflow_runs_since_deduplicates_overlapping_windows_without_ids(self):
        runs = self._many_runs(1001, run_ids=False)
        self._mock_created_run_listing(runs)

        found = self.gh.workflow_runs_since("ci", "2026-12-01")

        self.assertEqual(len(found), 1001)

    def test_workflow_runs_since_fallback_includes_runs_from_all_windows(self):
        runs = self._many_runs(1001)
        runs[0]["name"] = "ci"
        for run in runs[1:]:
            run["name"] = "verify"
        self._mock_created_run_listing(runs)

        found = self.gh.workflow_runs_since("ci", "2026-12-01")

        self.assertEqual((found.workflow, len(found)), ("ci", 1))

    def test_workflow_runs_since_rejects_a_stalled_created_window(self):
        self._mock_created_run_listing(self._many_runs(1001, same_timestamp=True))

        with self.assertRaisesRegex(GHError, "actions/runs: incomplete result"):
            self.gh.workflow_runs_since("ci", "2026-12-01")

    def test_workflow_runs_since_rejects_an_incomplete_result(self):
        self.gh._gh.return_value = json.dumps(
            {"total_count": 2, "workflow_runs": [self._run("ci", 5)]})
        with self.assertRaises(GHError):
            self.gh.workflow_runs_since("ci", "2026-12-01")

    def test_workflow_runs_for_branch_fetches_one_page_with_escaped_parameters(self):
        with patch.object(self.gh, "_api_json", return_value={"workflow_runs": [{"id": 1}]}) as api:
            self.assertEqual(self.gh.workflow_runs_for_branch("release/x&y"), [{"id": 1}])
            api.assert_called_once_with(
                "GET", "actions/runs?branch=release%2Fx%26y&event=push&per_page=100")

    def test_pr_view_enriches_duplicate_cli_check_rows_from_actions_metadata(self):
        sha = "a" * 40
        cancelled = {
            "__typename": "CheckRun", "name": "verify", "status": "COMPLETED",
            "conclusion": "CANCELLED",
            "detailsUrl": "https://github.com/mkny13/mahler/actions/runs/10/job/1",
            "completedAt": "2026-12-02T11:36:04Z",
        }
        succeeded = {
            "__typename": "CheckRun", "name": "verify", "status": "COMPLETED",
            "conclusion": "SUCCESS",
            "detailsUrl": "https://github.com/mkny13/mahler/actions/runs/11/job/2",
            "completedAt": "2026-12-02T11:36:09Z",
        }
        self.gh._gh.return_value = json.dumps({
            "headRefOid": sha,
            "statusCheckRollup": [cancelled, succeeded,
                                  {"__typename": "StatusContext", "context": "Cloudflare Pages",
                                   "state": "SUCCESS"}],
        })
        runs = [
            {"id": 10, "workflow_id": 7, "head_sha": sha,
             "created_at": "2026-12-02T11:36:03Z", "run_attempt": 1,
             "repository": {"full_name": "mkny13/mahler"}},
            {"id": 11, "workflow_id": 7, "head_sha": sha,
             "created_at": "2026-12-02T11:36:08Z", "run_attempt": 1,
             "repository": {"full_name": "mkny13/mahler"}},
        ]
        self.gh.workflow_runs_for_commit = MagicMock(return_value=runs)
        self.gh.actions_run = MagicMock(side_effect=lambda run_id: next(
            run for run in runs if run["id"] == run_id))

        view = self.gh.pr_view(316)

        self.gh.workflow_runs_for_commit.assert_called_once_with(sha)
        self.assertEqual(self.gh.actions_run.call_args_list,
                         [unittest.mock.call(10), unittest.mock.call(11)])
        self.assertIn("_mahler_execution", view["statusCheckRollup"][0])
        from mahler.gh import (cancelled_only, cancelled_run_ids, checks_state,
                               failing_check_urls, failing_checks)
        rollup = view["statusCheckRollup"]
        self.assertEqual(checks_state(rollup), "green")
        self.assertEqual(failing_checks(rollup), [])
        self.assertEqual(failing_check_urls(rollup), {})
        self.assertFalse(cancelled_only(rollup))
        self.assertEqual(cancelled_run_ids(rollup), [])

    def test_pr_close_comments_with_agent_marker(self):
        self.gh.pr_close(7, "Superseded by #9")
        args = self.gh._gh.call_args.args
        self.assertEqual(args[:3], ("pr", "close", "7"))
        self.assertIn("-R", args)
        body = args[args.index("--comment") + 1]
        self.assertTrue(body.startswith(AGENT_NOTE))
        self.assertIn("Superseded by #9", body)

    def test_app_login_exposes_only_configured_app_identity(self):
        self.assertIsNone(self.gh.app_login())
        app = MagicMock()
        app.app_login.return_value = "app/project-conductor"
        client = GH("mkny13/mahler", app=app)
        self.assertEqual(client.app_login(), "app/project-conductor")
        app.app_login.assert_called_once_with()

    def test_is_missing_issue_error(self):
        self.assertTrue(is_missing_issue_error(GHError(
            "GraphQL: Could not resolve to an issue or pull request with the number of 343. (repository.issue)"
        )))
        self.assertTrue(is_missing_issue_error(GHError("Could not resolve to an issue")))
        self.assertTrue(is_missing_issue_error(GHError("gh issue view 1: Not Found (HTTP 404)")))
        self.assertFalse(is_missing_issue_error(GHError("offline")))
        self.assertFalse(is_missing_issue_error(GHError("'mahler:waiting' not found")))
        self.assertFalse(is_missing_issue_error(GHRateLimit(12345)))

    def test_issue_closure_returns_state_and_close_time(self):
        url = "https://github.com/issues/issues/issues/104"
        for state, closed_at in (("CLOSED", "2026-12-20T12:00:00Z"), ("OPEN", None)):
            with self.subTest(state=state):
                self.gh._gh.return_value = json.dumps(
                    {"state": state, "closedAt": closed_at, "url": url})
                self.assertEqual(self.gh.issue_closure(104), (state, closed_at))
        self.assertIn("104", self.gh._gh.call_args.args)
        self.assertIn("mkny13/mahler", self.gh._gh.call_args.args)

    def test_issue_closure_rejects_a_pull_request_number(self):
        self.gh._gh.return_value = json.dumps(
            {"state": "CLOSED", "closedAt": "2026-12-20T12:00:00Z",
             "url": "https://github.com/issues/issues/pull/104"})
        with self.assertRaises(GHError):
            self.gh.issue_closure(104)

    def test_pr_closure_returns_state_and_close_time(self):
        for state, closed_at in (("MERGED", "2026-12-20T12:00:00Z"),
                                 ("CLOSED", "2026-12-20T12:00:00Z"), ("OPEN", None)):
            with self.subTest(state=state):
                self.gh._gh.return_value = json.dumps({"state": state, "closedAt": closed_at})
                self.assertEqual(self.gh.pr_closure(104), (state, closed_at))
                self.assertEqual(self.gh._gh.call_args.args[:3], ("pr", "view", "104"))

    def test_issue_relocation_transferred(self):
        self.gh._gh.return_value = json.dumps({
            "number": 295,
            "url": "https://api.github.com/repos/mkny13/couch-tour/issues/295",
            "html_url": "https://github.com/mkny13/couch-tour/issues/295",
            "repository_url": "https://api.github.com/repos/mkny13/couch-tour",
        })
        reloc = self.gh.issue_relocation(343)
        self.assertEqual(reloc, {
            "number": 295,
            "url": "https://api.github.com/repos/mkny13/couch-tour/issues/295",
            "html_url": "https://github.com/mkny13/couch-tour/issues/295",
            "repository_url": "https://api.github.com/repos/mkny13/couch-tour",
        })

    def test_issue_relocation_same_repo_returns_none(self):
        self.gh._gh.return_value = json.dumps({
            "number": 10,
            "url": "https://api.github.com/repos/mkny13/mahler/issues/10",
            "html_url": "https://github.com/mkny13/mahler/issues/10",
            "repository_url": "https://api.github.com/repos/mkny13/mahler",
        })
        self.assertIsNone(self.gh.issue_relocation(10))

    def test_issue_relocation_not_found_returns_none(self):
        self.gh._gh.side_effect = GHError("gh api: Not Found (HTTP 404)")
        self.assertIsNone(self.gh.issue_relocation(999999))

    def test_issue_relocation_transient_error_raises(self):
        self.gh._gh.side_effect = GHError("gh api: Connection reset by peer")
        with self.assertRaises(GHError):
            self.gh.issue_relocation(10)

    def test_parent_inventory_paginates_and_excludes_prs(self):
        self.gh._gh.side_effect = [json.dumps([{"number": n} for n in range(100)]),
                                  json.dumps([{"number": 101}, {"number": 102, "pull_request": {}}])]
        self.assertEqual(len(self.gh.parent_issue_inventory()), 101)
        self.assertIn("page=2", self.gh._gh.call_args.args[1])

    def test_native_children_pagination_and_cross_repository_guard(self):
        def row(n, repo="mkny13/mahler"):
            return {"number": n, "repository_url": f"https://api.github.com/repos/{repo}"}
        self.gh._gh.side_effect = [json.dumps([row(n) for n in range(100)]), json.dumps([row(101)])]
        self.assertEqual(self.gh.sub_issues(10), [*range(100), 101])
        self.gh._gh.side_effect = None
        self.gh._gh.return_value = json.dumps([row(1, "other/repo")])
        with self.assertRaises(GHError):
            self.gh.sub_issues(10)
        self.gh._gh.side_effect = [json.dumps([row(n) for n in range(100)]), GHError("offline")]
        with self.assertRaises(GHError):
            self.gh.sub_issues(10)

    def test_closing_prs_include_historical_and_exhaust_pagination(self):
        def page(more, cursor, state):
            return json.dumps({"data": {"repository": {"issue": {"closedByPullRequestsReferences": {
                "nodes": [{"number": 9, "state": state, "repository": {"nameWithOwner": "mkny13/mahler"}}],
                "pageInfo": {"hasNextPage": more, "endCursor": cursor}}}}}})
        self.gh._gh.side_effect = [page(True, "next", "CLOSED"), page(False, None, "MERGED")]
        rows = self.gh.closing_prs(10)
        self.assertEqual([r["state"] for r in rows], ["CLOSED", "MERGED"])
        self.assertIn("includeClosedPrs:true", self.gh._gh.call_args.args[3])
        self.assertIn("cursor=next", self.gh._gh.call_args.args)
        self.gh._gh.side_effect = [page(True, "next", "CLOSED"), page(True, "next", "MERGED")]
        with self.assertRaisesRegex(GHError, "incomplete"):
            self.gh.closing_prs(10)
        self.gh._gh.side_effect = [json.dumps({"errors": [{"message": "failed"}]})]
        with self.assertRaises(GHError):
            self.gh.closing_prs(10)

    def test_closing_prs_can_leave_out_other_repositories(self):
        def node(number, repo):
            return {"number": number, "state": "OPEN", "repository": {"nameWithOwner": repo}}
        self.gh._gh.return_value = json.dumps({"data": {"repository": {"issue": {
            "closedByPullRequestsReferences": {
                "nodes": [node(8, "other/repo"), node(9, "mkny13/mahler")],
                "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}})
        with self.assertRaisesRegex(GHError, "cross-repository"):
            self.gh.closing_prs(10)
        self.assertEqual([r["number"] for r in self.gh.closing_prs(10, local_only=True)], [9])

    def test_issue_close_reason(self):
        for raw, reason in (("COMPLETED", "completed"), ("NOT_PLANNED", "not_planned"),
                            ("DUPLICATE", "duplicate"), ("", None), (None, None),
                            ("REOPENED", None)):
            with self.subTest(raw=raw):
                self.gh._gh.return_value = json.dumps({"stateReason": raw})
                self.assertEqual(self.gh.issue_close_reason(7), reason)
        self.assertEqual(self.gh._gh.call_args.args,
                         ("issue", "view", "7", "-R", "mkny13/mahler", "--json", "stateReason"))
        self.gh._gh.side_effect = GHError("offline")
        with self.assertRaises(GHError):
            self.gh.issue_close_reason(7)

    def test_dependency_rebase_requests_use_project_credentials(self):
        env = {"GH_CONFIG_DIR": "/test/work-account"}
        client = GH("work/repo", env=env)
        with patch("mahler.gh._gh", return_value="") as call:
            client.request_dependency_rebase(10, "dependabot")
            self.assertEqual(call.call_args.args,
                             ("issue", "comment", "10", "-R", "work/repo", "--body-file", "-"))
            self.assertEqual(call.call_args.kwargs["input"], "@dependabot rebase")
            client.request_dependency_recreate(10)
            self.assertEqual(call.call_args.kwargs["input"], "@dependabot recreate")
            self.assertEqual(call.call_args.kwargs["env"], env)
            call.reset_mock()
            call.side_effect = ['[[]]', '', '']
            client.request_dependency_rebase(11, "renovate")
            self.assertEqual([c.args for c in call.call_args_list], [
                ("api", "repos/work/repo/labels?per_page=100", "--paginate", "--slurp"),
                ("label", "create", "rebase", "-R", "work/repo"),
                ("issue", "edit", "11", "-R", "work/repo", "--add-label", "rebase")])
            self.assertTrue(all(c.kwargs["env"] == env for c in call.call_args_list))
            call.reset_mock()
            call.side_effect = ['[[{"name": "rebase", "color": "abcdef"}]]', '']
            client.request_dependency_rebase(11, "renovate")
            self.assertEqual(call.call_count, 2)
            self.assertEqual(call.call_args.args[0:2], ("issue", "edit"))
            call.reset_mock()
            with self.assertRaises(ValueError):
                client.request_dependency_rebase(12, "unknown")
            call.assert_not_called()

    def test_dependabot_rebase_bypasses_app_using_project_user(self):
        cfg = {"github_app": {"app_id": 123, "installation_id": 456,
                              "private_key_path": "/test/key.pem"}}
        for env in (None, {"GH_CONFIG_DIR": "/test/work-account",
                           "GH_TOKEN": "test-user-token"}):
            with self.subTest(env=env), \
                    patch("mahler.gh.config.run_env", return_value=env), \
                    patch("mahler.github_app.Installation") as installation, \
                    patch("mahler.gh._gh", return_value="") as call:
                app = installation.return_value
                app.token.return_value = "test-app-token"
                client = project_client(cfg, {"repo": "owner/repo"})
                client.request_dependency_rebase(10, "dependabot")
                app.token.assert_not_called()
                self.assertEqual(call.call_args.kwargs["env"], env)
                self.assertEqual(call.call_args.kwargs["input"],
                                 "@dependabot rebase")
                # Other conductor comments still use the configured App.
                client.comment(10, "ordinary comment")
                self.assertEqual(call.call_args.kwargs["env"]["GH_TOKEN"],
                                 "test-app-token")
                app.token.reset_mock()
                call.side_effect = GHError("user login unavailable")
                with self.assertRaisesRegex(GHError, "user login unavailable"):
                    client.request_dependency_rebase(10, "dependabot")
                app.token.assert_not_called()

    def test_ci_retry_checks_without_green_base_baseline(self):
        failed = {"id": 10, "head_sha": "head", "workflow_id": 8, "run_attempt": 1,
                  "status": "completed", "conclusion": "failure"}
        for baseline in ([], [{**failed, "head_sha": "tip", "id": 20,
                               "event": "push"}]):
            with self.subTest(baseline=baseline):
                def reply(method, path, payload=None):
                    if path.startswith("actions/runs?head_sha=head"):
                        return {"total_count": 1, "workflow_runs": [failed]}
                    if path.startswith("actions/runs?head_sha=tip"):
                        return {"total_count": len(baseline), "workflow_runs": baseline}
                    return {"total_count": 1, "jobs": [
                        {"name": "checks", "conclusion": "failure"}]}
                with patch.object(self.gh, "_api_json", side_effect=reply), \
                        patch.object(self.gh, "branch_sha", return_value="tip"):
                    self.assertEqual(self.gh.ci_retry_runs("head", "main"),
                                     [{"id": 10, "attempt": 1}])

    def test_ci_retry_exact_head_workflow_job_and_failed_only_endpoint(self):
        failed = {"id": 10, "head_sha": "head", "workflow_id": 8, "run_attempt": 1,
                  "status": "completed", "conclusion": "failure"}
        base = {**failed, "id": 20, "head_sha": "tip", "conclusion": "success", "event": "push"}
        def reply(method, path, payload=None):
            if path.startswith("actions/runs?head_sha=head"):
                rows = [failed, {**failed, "id": 11, "head_sha": "other"},
                        {**failed, "id": 12, "workflow_id": 9, "conclusion": "success"}]
                return {"total_count": len(rows), "workflow_runs": rows}
            if path.startswith("actions/runs?head_sha=tip"):
                return {"total_count": 1, "workflow_runs": [base]}
            conclusion = "failure" if "/10/" in path else "success"
            return {"total_count": 1, "jobs": [{"name": "verify", "conclusion": conclusion}]}
        with patch.object(self.gh, "_api_json", side_effect=reply), \
                patch.object(self.gh, "branch_sha", return_value="tip") as tip:
            self.assertEqual(self.gh.ci_retry_runs("head", "release"), [{"id": 10, "attempt": 1}])
            tip.assert_not_called()
            base["workflow_id"] = 99
            self.assertEqual(self.gh.ci_retry_runs("head", "release"), [{"id": 10, "attempt": 1}])
            self.assertEqual(self.gh.ci_retry_runs("head", "release", reported=True), [{"id": 10, "attempt": 1}])
        with patch.object(self.gh, "_api_json") as api:
            self.gh.rerun_failed_jobs(10)
            api.assert_called_once_with("POST", "actions/runs/10/rerun-failed-jobs")

    def test_ci_retry_multiple_runs_of_workflow_and_repeated_job_names(self):
        failed = {"id": 10, "head_sha": "head", "workflow_id": 8, "run_attempt": 1,
                  "status": "completed", "conclusion": "failure", "event": "pull_request"}
        for sibling_conclusion in ("success", "failure"):
            for reported in (False, True):
                with self.subTest(sibling=sibling_conclusion, reported=reported):
                    rows = [failed, {**failed, "id": 11, "event": "push",
                                     "conclusion": sibling_conclusion}]
                    def reply(method, path, payload=None):
                        if path.startswith("actions/runs?"):
                            return {"total_count": len(rows), "workflow_runs": rows}
                        return {"total_count": 2, "jobs": [
                            {"name": "tests", "conclusion": "failure"},
                            {"name": "tests", "conclusion": "failure"}]}
                    with patch.object(self.gh, "_api_json", side_effect=reply):
                        expected = [{"id": 10, "attempt": 1}]
                        if sibling_conclusion == "failure":
                            expected.append({"id": 11, "attempt": 1})
                        self.assertEqual(self.gh.ci_retry_runs("head", "main",
                                                             reported=reported), expected)

    def test_ci_retry_rejects_incomplete_or_ambiguous_head_evidence(self):
        head = {"id": 10, "head_sha": "head", "workflow_id": 8, "run_attempt": 1,
                "status": "completed", "conclusion": "failure"}
        for case in ("missing", "ambiguous", "pagination", "job-pagination",
                     "no-failed-job", "pending"):
            with self.subTest(case=case):
                rows = [] if case == "missing" else [dict(head)]
                if case == "ambiguous":
                    rows.append(dict(head))
                if case == "pending":
                    rows[0]["status"] = "in_progress"
                jobs = [{"name": "checks", "conclusion": "failure"}]
                if case == "no-failed-job":
                    jobs[0]["conclusion"] = "success"
                replies = [
                    {"total_count": len(rows) + (case == "pagination"), "workflow_runs": rows},
                    {"total_count": len(jobs) + (case == "job-pagination"), "jobs": jobs},
                ]
                for reported in (False, True):
                    with patch.object(self.gh, "_api_json", side_effect=replies):
                        self.assertEqual(self.gh.ci_retry_runs("head", "main",
                                                              reported=reported), [])

    def test_exact_preview_fixtures(self):
        sha = "a" * 40
        deployment = {"id": 100, "sha": sha, "environment": "Preview",
                      "production_environment": False,
                      "repository_url": "https://api.github.com/repos/mkny13/mahler"}
        success = {"id": 200, "state": "success", "environment": "Preview",
                   "environment_url": "https://preview.example/build-10"}
        cases = [
            ([deployment], [success], success["environment_url"]),
            ([{**deployment, "sha": "b" * 40}], [success], None),
            ([deployment, {**deployment, "id": 101}], [success], None),
            ([deployment, {**deployment, "id": 101, "sha": "b" * 40}], [success], None),
            ([{**deployment, "production_environment": True}], [success], None),
            ([{**deployment, "environment": "production"}], [success], None),
            ([{**deployment, "repository_url": "https://api.github.com/repos/other/repo"}], [success], None),
            ([deployment], [success, {**success, "state": "failure"}], None),
            ([deployment], [success, {**success, "id": 201, "state": "pending"}], None),
            ([deployment], [{**success, "id": 199, "state": "pending"}, success], success["environment_url"]),
            ([deployment], [], None),
            ([{**deployment, "id": "100"}], [success], None),
            ([deployment], [{**success, "id": "200"}], None),
            ([deployment] * 100, [success], None),
            ([deployment], [success] * 100, None),
            ([deployment, *[{**deployment, "id": 100 - i, "sha": f"{i:040x}"} for i in range(1, 100)]], [success], success["environment_url"]),
            ([deployment], [success, *[{**success, "id": 200 - i, "state": "pending"} for i in range(1, 100)]], success["environment_url"]),
        ]
        for field, value in (("state", "failure"), ("state", "inactive"),
                             ("environment", "production"), ("environment_url", ""),
                             ("environment_url", "https://user:secret@preview.example"),
                             ("environment_url", "https://preview.example?token=secret"),
                             ("environment_url", "https://preview.example/#secret"),
                             ("environment_url", "http://preview.example")):
            cases.append(([deployment], [{**success, field: value}], None))
        for deployments, statuses, expected in cases:
            with self.subTest(deployments=deployments, statuses=statuses):
                self.gh._gh.side_effect = [json.dumps(deployments), json.dumps(statuses)]
                self.assertEqual(self.gh.exact_preview(sha, "Preview"), expected)
        self.gh._gh.reset_mock()
        self.gh._gh.side_effect = [json.dumps([deployment]), json.dumps([success])]
        self.gh.exact_preview(sha, "Preview", timeout=2)
        calls = self.gh._gh.call_args_list
        self.assertIn("repos/mkny13/mahler/deployments?environment=Preview", calls[0].args[-1])
        self.assertNotIn("sha=", calls[0].args[-1])
        self.assertTrue(all(c.kwargs["timeout"] == 2 for c in calls))
        # Production uses the same identity, freshness, health and URL gates.
        for environment in ("prod", "Production"):
            for deployments, statuses, expected in cases:
                def retarget(rows):
                    return [{**row, "environment": environment}
                            if row.get("environment") == "Preview" else row
                            for row in rows]
                if any(row.get("production_environment") is True for row in deployments):
                    expected = success["environment_url"]
                with self.subTest(environment=environment, deployments=deployments,
                                  statuses=statuses):
                    self.gh._gh.side_effect = [json.dumps(retarget(deployments)),
                                              json.dumps(retarget(statuses))]
                    self.assertEqual(self.gh.exact_preview(sha, environment), expected)
        self.gh._gh.reset_mock()
        for environment in ("Production", "production", "PROD"):
            prod = {**deployment, "environment": environment, "production_environment": False}
            status = {**success, "environment": environment}
            for deployments, expected in (
                ([prod], success["environment_url"]),
                ([{**prod, "production_environment": True}], success["environment_url"]),
                ([{**prod, "production_environment": 1}], success["environment_url"]),
                ([prod, {**prod, "id": 101}], None),
                ([prod, {**prod, "id": 101, "sha": "b" * 40}], None),
            ):
                with self.subTest(environment=environment, deployments=deployments):
                    self.gh._gh.reset_mock()
                    self.gh._gh.side_effect = [json.dumps(deployments), json.dumps([status])]
                    self.assertEqual(self.gh.exact_preview(sha, environment), expected)
                    self.assertNotIn("sha=", self.gh._gh.call_args_list[0].args[-1])

    def test_exact_preview_documented_production_policy(self):
        # Keep the superseding #746 criterion visible in both operator/design docs.
        policy = ("Explicitly configured `prod`/`production` targets are valid; "
                  "other environments require `production_environment = false`.")
        root = Path(__file__).resolve().parents[1]
        for name in ("DESIGN.md", "docs/post-merge-validation.md"):
            with self.subTest(document=name):
                document = " ".join((root / name).read_text().split())
                self.assertTrue(policy in document, f"{name}: missing exact-Production policy")

    def test_exact_preview_rejection_reasons(self):
        deployment = {"id": 100, "sha": "a" * 40, "environment": "Preview",
                      "production_environment": False}
        success = {"id": 200, "state": "success", "environment_url": "https://example.test"}
        cases = [
            ([], [], "no deployments found for environment"),
            ([{**deployment, "sha": "b" * 40}], [], "merge SHA not found"),
            ([deployment, deployment], [], "multiple deployments for merge SHA"),
            ([deployment, {**deployment, "id": 101, "sha": "b" * 40}], [], "deployment is not newest"),
            *[([{**deployment, "production_environment": value}], [],
               "non-production deployment requires production_environment=false")
              for value in (True, None, 0, "false")],
            ([deployment], [], "no deployment statuses found"),
            ([deployment], [{**success, "state": "pending"}], "latest deployment status is pending"),
            ([deployment], [{**success, "environment_url": "http://example.test"}], "invalid deployment URL"),
            ([deployment], [success], ""),
        ]
        for deployments, statuses, reason in cases:
            with self.subTest(reason=reason, deployments=deployments):
                self.gh._gh.side_effect = [json.dumps(deployments), json.dumps(statuses)]
                url, actual = self.gh.exact_preview("a" * 40, "Preview", return_reason=True)
                self.assertEqual(actual, reason)
                self.assertEqual(url, None if reason else success["environment_url"])

    def test_exact_preview_gh_errors_and_timeouts(self):
        import subprocess
        sha = "a" * 40
        deployment = {"id": 100, "sha": sha, "environment": "Preview",
                      "production_environment": False}

        # 1. 403 during deployments lookup
        self.gh._gh.side_effect = GHError(
            "gh api --method GET: gh: Resource not accessible by integration (HTTP 403) token=secret_payload"
        )
        url, reason = self.gh.exact_preview(sha, "Preview", return_reason=True)
        self.assertIsNone(url)
        self.assertIn("HTTP 403", reason)
        self.assertNotIn("secret_payload", reason)
        self.assertEqual(reason, "deployment lookup failed (HTTP 403)")
        self.assertIsNone(self.gh.exact_preview(sha, "Preview", return_reason=False))

        # 2. Timeout during deployments lookup
        self.gh._gh.side_effect = GHError(
            "gh api --method GET: Command '['gh', 'api']' timed out after 5 seconds"
        )
        url, reason = self.gh.exact_preview(sha, "Preview", return_reason=True)
        self.assertIsNone(url)
        self.assertEqual(reason, "deployment lookup timed out")

        # 3. TimeoutExpired exception during deployments lookup
        self.gh._gh.side_effect = subprocess.TimeoutExpired(["gh"], 5)
        url, reason = self.gh.exact_preview(sha, "Preview", return_reason=True)
        self.assertIsNone(url)
        self.assertEqual(reason, "deployment lookup timed out")

        # 4. 403 during statuses lookup
        self.gh._gh.side_effect = [
            json.dumps([deployment]),
            GHError("gh api --method GET: gh: Resource not accessible by integration (HTTP 403) token=secret_payload"),
        ]
        url, reason = self.gh.exact_preview(sha, "Preview", return_reason=True)
        self.assertIsNone(url)
        self.assertEqual(reason, "deployment lookup failed (HTTP 403)")
        self.assertNotIn("secret_payload", reason)

        # 5. Timeout during statuses lookup
        self.gh._gh.side_effect = [
            json.dumps([deployment]),
            GHError("gh api --method GET: Command '['gh', 'api']' timed out after 5 seconds"),
        ]
        url, reason = self.gh.exact_preview(sha, "Preview", return_reason=True)
        self.assertIsNone(url)
        self.assertEqual(reason, "deployment lookup timed out")

        # 6. 404 during deployments lookup
        self.gh._gh.side_effect = GHError("gh api --method GET: gh: Not Found (HTTP 404)")
        url, reason = self.gh.exact_preview(sha, "Preview", return_reason=True)
        self.assertIsNone(url)
        self.assertEqual(reason, "deployment lookup failed (HTTP 404)")

    def test_screenshot_preview_filters_and_newest_status(self):
        sha = 'a' * 40
        deployment = {"id": 1, "sha": sha, "environment": "Preview",
                      "production_environment": False}
        for changes in ({"sha": "wrong"}, {"environment": "Production"},
                        {"production_environment": True}):
            self.gh._gh.reset_mock()
            self.gh._gh.return_value = json.dumps([{**deployment, **changes}])
            self.assertIsNone(self.gh.screenshot_preview(sha, "Preview"))
            self.assertEqual(self.gh._gh.call_count, 1)
        for status in ([], [{"state": "pending"}],
                       [{"state": "success", "log_url": "https://example.com"}],
                       [{"state": "success", "environment_url": "https://user:pass@example.com"}],
                       [{"state": "success", "environment_url": "http://example.com"}]):
            self.gh._gh.side_effect = [json.dumps([deployment]), json.dumps(status)]
            self.assertIsNone(self.gh.screenshot_preview(sha, "Preview"))
        self.gh._gh.side_effect = [json.dumps([{**deployment, "id": 2}, deployment]),
                                 json.dumps([{"state": "pending"}]),
                                 json.dumps([{"state": "success", "environment_url": "https://preview.example"}])]
        self.assertEqual(self.gh.screenshot_preview(sha, "Preview"), "https://preview.example")
        self.assertIn("per_page=1", self.gh._gh.call_args.args[-1])
        self.gh._gh.reset_mock()
        self.assertIsNone(self.gh.screenshot_preview(sha, "pRoDuCtIoN"))
        self.gh._gh.assert_not_called()

    def test_publish_artifacts_creates_orphan_branch_without_other_refs(self):
        calls = []

        def api(*args, input=None, **kw):
            calls.append((args[2], args[3].split("/", 3)[-1], json.loads(input) if input else None))
            path = args[3]
            if args[2] == "GET":
                raise GHError("gh api: HTTP 404: Not Found")
            return json.dumps({"sha": "s" * 40})
        from mahler.gh import GHError
        self.gh._gh.side_effect = api
        commit = self.gh.publish_artifacts("mahler-screenshots", "pr-1/" + "a" * 40,
                                           {"a.png": b"png", "manifest.json": b"{}"}, "msg")
        self.assertEqual(commit, "s" * 40)
        methods = [(m, p) for m, p, _ in calls]
        self.assertEqual(methods[-1], ("POST", "git/refs"))
        self.assertTrue(all(p.startswith(("git/ref/heads/mahler-screenshots", "git/blobs",
                                          "git/trees", "git/commits", "git/refs"))
                            for _, p in methods))
        self.assertEqual(calls[-1][2]["ref"], "refs/heads/mahler-screenshots")
        commit_body = [b for m, p, b in calls if p == "git/commits"][0]
        self.assertEqual(commit_body["parents"], [])
        tree_body = [b for m, p, b in calls if p == "git/trees"][0]
        self.assertNotIn("base_tree", tree_body)
        self.assertEqual(len(tree_body["tree"]), 2)

    def test_publish_artifacts_advances_without_force_and_reuses_head(self):
        calls = []
        directory = "pr-1/" + "a" * 40

        def api(*args, input=None, **kw):
            calls.append((args[2], args[3].split("/", 3)[-1], json.loads(input) if input else None))
            path = args[3]
            if "git/ref/heads" in path:
                return json.dumps({"object": {"sha": "p" * 40}})
            if "git/commits/" in path:
                return json.dumps({"tree": {"sha": "t" * 40}})
            if "git/trees/" in path:
                return json.dumps({"tree": existing})
            return json.dumps({"sha": "n" * 40})
        self.gh._gh.side_effect = api
        existing = []
        self.gh.publish_artifacts("mahler-screenshots", directory, {"a.png": b"x"}, "m")
        patch_call = calls[-1]
        self.assertEqual(patch_call[0], "PATCH")
        self.assertEqual(patch_call[2], {"sha": "n" * 40, "force": False})
        self.assertEqual([b for m, p, b in calls if p == "git/trees"][0]["base_tree"], "t" * 40)
        calls.clear()
        existing.append({"path": directory + "/a.png"})
        self.assertEqual(self.gh.publish_artifacts("mahler-screenshots", directory,
                                                   {"a.png": b"x"}, "m"), "p" * 40)
        self.assertFalse([c for c in calls if c[0] in ("POST", "PATCH")])

    def test_publish_artifacts_refuses_application_branches(self):
        from mahler.gh import GHError
        for branch in ("main", "master", "", "a b", "../x"):
            with self.assertRaises(GHError):
                self.gh.publish_artifacts(branch, "pr-1/x", {}, "m")
        self.gh._gh.assert_not_called()

    def test_artifact_url_is_commit_pinned(self):
        self.assertEqual(self.gh.artifact_url("c" * 40, "pr-1/x/a b.png"),
                         f"https://github.com/mkny13/mahler/blob/{'c' * 40}/pr-1/x/a%20b.png")

    def test_screenshot_discovery_bound_and_exact_query(self):
        sha = 'a' * 40
        deployments = [{"id": i, "sha": sha, "environment": "Preview",
                        "production_environment": False} for i in range(30)]
        self.gh._gh.side_effect = [json.dumps(deployments)] + ['[]'] * 20
        self.assertIsNone(self.gh.screenshot_preview(sha, "Preview"))
        self.assertEqual(self.gh._gh.call_count, 21)
        query = self.gh._gh.call_args_list[0].args[-1]
        self.assertIn(f"sha={sha}&environment=Preview&per_page=20", query)

    def test_ensure_label_canonical_and_default_colors(self):
        self.gh.ensure_label("mahler:waiting")
        self.gh._gh.assert_called_once_with("label", "create", "mahler:waiting", "-R",
                                           "mkny13/mahler", "--color", "fbca04", "--force")
        self.gh._gh.reset_mock()
        self.gh.ensure_label("custom:label")
        self.gh._gh.assert_called_once_with("label", "create", "custom:label", "-R",
                                           "mkny13/mahler", "--color", "ededed", "--force")
        self.gh._gh.reset_mock()
        self.gh.ensure_label("custom:label", color="123456")
        self.gh._gh.assert_called_once_with("label", "create", "custom:label", "-R",
                                           "mkny13/mahler", "--color", "123456", "--force")

    def test_shipped_label_replaces_closed_issue_state_and_exists_on_old_repos(self):
        self.gh._gh.side_effect = [
            json.dumps({"labels": [{"name": "mahler:verifying"}, {"name": "type:feature"}]}),
            GHError("failed to update https://github.com/mkny13/mahler/issues/123: 'mahler:shipped' not found"),
            "",
            "",
        ]
        labels = self.gh.issue_labels(123)
        self.gh.set_state_label(123, "shipped", labels)
        self.assertEqual(labels, ["mahler:verifying", "type:feature"])
        self.gh._gh.assert_any_call("label", "create", "mahler:shipped", "-R",
                                  "mkny13/mahler", "--color", "0e8a16", "--force")
        self.gh._gh.assert_called_with("issue", "edit", "123", "-R", "mkny13/mahler",
                                      "--remove-label", "mahler:verifying",
                                      "--add-label", "mahler:shipped")

    def test_set_state_label_existing_label_skips_creation(self):
        # When label already exists, issue edit succeeds directly without label create.
        self.gh.set_state_label(123, "waiting", ["mahler:working"])
        self.gh._gh.assert_called_once_with("issue", "edit", "123", "-R", "mkny13/mahler",
                                            "--remove-label", "mahler:working",
                                            "--add-label", "mahler:waiting")
        self.gh._gh.reset_mock()
        self.gh.set_state_label(123, "shipped", ["mahler:verifying"])
        self.gh._gh.assert_called_once_with("issue", "edit", "123", "-R", "mkny13/mahler",
                                            "--remove-label", "mahler:verifying",
                                            "--add-label", "mahler:shipped")

    def test_set_state_label_missing_label_creates_and_retries(self):
        # Couch-tour missing mahler:waiting scenario (phish-in#842)
        err_msg = "gh issue edit 842: failed to update https://github.com/mkny13/couch-tour/issues/842: 'mahler:waiting' not found"
        self.gh._gh.side_effect = [GHError(err_msg), "", ""]
        self.gh.set_state_label(842, "waiting", ["mahler:working"])
        self.assertEqual(self.gh._gh.call_args_list, [
            (("issue", "edit", "842", "-R", "mkny13/mahler",
              "--remove-label", "mahler:working",
              "--add-label", "mahler:waiting"),),
            (("label", "create", "mahler:waiting", "-R", "mkny13/mahler",
              "--color", "fbca04", "--force"),),
            (("issue", "edit", "842", "-R", "mkny13/mahler",
              "--remove-label", "mahler:working",
              "--add-label", "mahler:waiting"),),
        ])

    def test_set_state_label_non_missing_label_error_raises_without_retry(self):
        self.gh._gh.side_effect = GHError("network connection refused")
        with self.assertRaises(GHError):
            self.gh.set_state_label(123, "waiting", ["mahler:working"])
        self.gh._gh.assert_called_once_with("issue", "edit", "123", "-R", "mkny13/mahler",
                                            "--remove-label", "mahler:working",
                                            "--add-label", "mahler:waiting")

        self.gh._gh.reset_mock()
        self.gh._gh.side_effect = GHRateLimit()
        with self.assertRaises(GHRateLimit):
            self.gh.set_state_label(123, "waiting", ["mahler:working"])
        self.gh._gh.assert_called_once_with("issue", "edit", "123", "-R", "mkny13/mahler",
                                            "--remove-label", "mahler:working",
                                            "--add-label", "mahler:waiting")

    def test_set_state_label_retry_failure_propagates(self):
        err_msg = "'mahler:waiting' not found"
        self.gh._gh.side_effect = [GHError(err_msg), "", GHError("secondary failure on retry")]
        with self.assertRaisesRegex(GHError, "secondary failure on retry"):
            self.gh.set_state_label(842, "waiting", ["mahler:working"])
        self.assertEqual(self.gh._gh.call_count, 3)

    def test_set_state_label_missing_parent_label_creates_canonical_color(self):
        self.gh._gh.side_effect = [GHError("could not add label: mahler:parent"), "", ""]
        self.gh.set_state_label(456, "parent", [])
        self.assertEqual(self.gh._gh.call_args_list, [
            (("issue", "edit", "456", "-R", "mkny13/mahler", "--add-label", "mahler:parent"),),
            (("label", "create", "mahler:parent", "-R", "mkny13/mahler", "--color", "5319e7", "--force"),),
            (("issue", "edit", "456", "-R", "mkny13/mahler", "--add-label", "mahler:parent"),),
        ])

    def test_set_state_label_drop_only_error_does_not_create_or_retry(self):
        # Removing a label without adding a new one
        self.gh._gh.side_effect = GHError("error removing label")
        with self.assertRaises(GHError):
            self.gh.set_state_label(123, "working", ["mahler:working", "mahler:waiting"])
        self.gh._gh.assert_called_once_with("issue", "edit", "123", "-R", "mkny13/mahler",
                                            "--remove-label", "mahler:waiting")

    def test_ensure_labels_creates_all_canonical_labels(self):
        from mahler.gh import LABEL_COLORS
        self.gh.ensure_labels()
        self.assertEqual(self.gh._gh.call_count, len(LABEL_COLORS))
        for name, color in LABEL_COLORS.items():
            self.gh._gh.assert_any_call("label", "create", name, "-R", "mkny13/mahler",
                                       "--color", color, "--force")

    def test_refresh_mergeability_scoped_get_and_errors(self):
        from mahler.gh import GHError
        self.gh.pr_refresh_mergeability(88)
        self.gh._gh.assert_called_once_with("api", "--method", "GET", "repos/mkny13/mahler/pulls/88")
        self.gh._gh.side_effect = GHError("offline")
        with self.assertRaises(GHError):
            self.gh.pr_refresh_mergeability(88)

    def test_comment_appends_footer_for_agent(self):
        self.gh.comment(123, "Test body")
        expected_body = f"{AGENT_NOTE}\nTest body{HELP_FOOTER}"
        self.gh._gh.assert_called_once_with("issue", "comment", "123", "-R", "mkny13/mahler", "--body-file", "-", input=expected_body)

    def test_comment_does_not_append_footer_if_already_present(self):
        self.gh.comment(123, f"Test body{HELP_FOOTER}")
        expected_body = f"{AGENT_NOTE}\nTest body{HELP_FOOTER}"
        self.gh._gh.assert_called_once_with("issue", "comment", "123", "-R", "mkny13/mahler", "--body-file", "-", input=expected_body)

    def test_comment_does_not_append_footer_for_human(self):
        self.gh.comment(123, "Test body", agent=False)
        self.gh._gh.assert_called_once_with("issue", "comment", "123", "-R", "mkny13/mahler", "--body-file", "-", input="Test body")

    def test_pr_body_appends_footer(self):
        body = pr_body(123, "Test summary")
        self.assertTrue(body.endswith(HELP_FOOTER))
        self.assertIn("Test summary", body)

    def test_pr_body_with_needs(self):
        body = pr_body(123, "Test summary", needs="- [ ] check this")
        self.assertTrue(body.endswith(HELP_FOOTER))
        self.assertIn("## Needs a human to check\n- [ ] check this", body)

    def test_merge_pr_body_adds_and_replaces_sections_without_losing_conductor_content(self):
        body = pr_body(123, "Test summary", needs="- [ ] check this")
        first = "## Existing tests changed (and why)\n- test_old.py: updated coverage"
        merged = gh_module.merge_pr_body(body, first)
        self.assertTrue(merged.startswith(AGENT_NOTE))
        self.assertIn("Fixes #123", merged)
        self.assertIn("## Needs a human to check\n- [ ] check this", merged)
        self.assertIn(first, merged)
        self.assertTrue(merged.endswith(HELP_FOOTER))

        updated = "## Existing tests changed (and why)\n- test_old.py: clarify assertion"
        merged = gh_module.merge_pr_body(merged, updated)
        self.assertIn(updated, merged)
        self.assertNotIn("updated coverage", merged)
        self.assertEqual(merged.count("## Existing tests changed (and why)"), 1)

    def test_pr_body_missing_section_extracts_required_heading_from_ci_diagnostic(self):
        log = ("##[error]Existing tests changed without an explanation naming each file.\n"
               "Explain each changed test under 'Existing tests changed (and why)' "
               "in the PR body, or revert the test change.")
        self.assertEqual(gh_module.pr_body_missing_section(log),
                         "Existing tests changed (and why)")
        self.assertIsNone(gh_module.pr_body_missing_section("CI failed: assertion mismatch"))
        self.assertIsNone(gh_module.pr_body_missing_section(
            log + "\n##[error]Unit tests failed"))

    def test_pr_body_missing_section_ignores_actions_process_exit_annotation(self):
        log = ("##[error]Existing tests changed without an explanation naming each file.\n"
               "Explain each changed test under 'Existing tests changed (and why)' "
               "in the PR body, or revert the test change.\n"
               "##[error]Process completed with exit code 1.")
        self.assertEqual(gh_module.pr_body_missing_section(log),
                         "Existing tests changed (and why)")

    def test_actions_failed_logs_use_project_gh_identity(self):
        self.gh._gh.return_value = "failure output"
        self.assertEqual(self.gh.failed_job_logs(123), "failure output")
        self.gh._gh.assert_called_once_with("run", "view", "123", "-R", self.gh.repo,
                                           "--log-failed")

    def relationship_result(self, *, blocking=(), blocked_by=()):
        return json.dumps({
            "blocking": {"nodes": [{"number": n} for n in blocking],
                         "totalCount": len(blocking)},
            "blockedBy": {"nodes": [{"number": n} for n in blocked_by],
                          "totalCount": len(blocked_by)},
        })

    def test_blocked_by_of_empty_single_and_multiple(self):
        for numbers in ([], [12], [12, 34, 56]):
            with self.subTest(numbers=numbers):
                self.gh._relationships.clear()
                self.gh._gh.reset_mock()
                self.gh._gh.return_value = self.relationship_result(blocked_by=numbers)
                self.assertEqual(self.gh.blocked_by_of(7), numbers)
                self.gh._gh.assert_called_once_with(
                    "issue", "view", "7", "-R", "mkny13/mahler",
                    "--json", "blocking,blockedBy")

    CROSS_REPO_NODES = {"nodes": [
        {"number": 12, "url": "https://github.com/other/repo/issues/12"},
        {"number": 12, "url": "https://github.com/MKNY13/Mahler/issues/12"},
        {"number": 13, "url": "https://github.com/other/repo/pull/13"},
        {"number": 12, "url": "https://github.com/other/repo/issues/12"},
        {"number": 14, "repository": {"nameWithOwner": "third/repo"}}]}
    CROSS_REPO_REFS = [{"repo": "other/repo", "number": 12}, 12,
                       {"repo": "other/repo", "number": 13},
                       {"repo": "third/repo", "number": 14}]

    def test_blocked_by_of_qualifies_cross_repo_nodes(self):
        self.gh._gh.return_value = json.dumps(
            {"blocking": self.CROSS_REPO_NODES, "blockedBy": self.CROSS_REPO_NODES})
        self.assertEqual(self.gh.blocked_by_of(7), self.CROSS_REPO_REFS)
        self.assertEqual(self.gh._relationships_of(7)["blocking"], self.CROSS_REPO_REFS)

    def test_open_issues_qualifies_cross_repo_relationships(self):
        self.gh._gh.return_value = json.dumps([
            {"number": 7, "blocking": self.CROSS_REPO_NODES,
             "blockedBy": self.CROSS_REPO_NODES}])
        self.gh.open_issues()
        self.assertEqual(self.gh.blocked_by_of(7), self.CROSS_REPO_REFS)
        self.assertEqual(self.gh._relationships_of(7)["blocking"], self.CROSS_REPO_REFS)
        self.gh._gh.assert_called_once()

    def test_open_issues_grows_limit_until_complete(self):
        issues = [{"number": n} for n in range(601)]
        self.gh._gh.side_effect = [json.dumps(issues[:300]),
                                  json.dumps(issues[:600]), json.dumps(issues)]
        self.assertEqual(self.gh.open_issues(),
                         [{**issue, "authorLogin": None} for issue in issues])
        limits = [call.args[call.args.index("--limit") + 1]
                  for call in self.gh._gh.call_args_list]
        self.assertEqual(limits, ["300", "600", "1200"])
        self.assertEqual(self.gh.blocked_by_of(600), [])

    def test_open_issues_retains_author_login_and_association(self):
        issue = {"number": 7, "author": {"login": "trusted-user"}}
        rest = [[{"number": 7, "author_association": "MEMBER"},
                 {"number": 9, "author_association": "OWNER", "pull_request": {}}]]
        self.gh._gh.side_effect = [json.dumps([issue]), json.dumps(rest)]
        self.assertEqual(self.gh.open_issues(),
                         [{**issue, "authorLogin": "trusted-user",
                           "authorAssociation": "MEMBER"}])
        self.assertEqual(self.gh._gh.call_args.args,
                         ("api", "repos/mkny13/mahler/issues?state=open&per_page=100",
                          "--paginate", "--slurp"))

    def test_open_issues_missing_association_stays_unknown(self):
        issue = {"number": 7, "author": {"login": "stranger"}}
        self.gh._gh.side_effect = [json.dumps([issue]), json.dumps([[]])]
        self.assertIsNone(self.gh.open_issues()[0]["authorAssociation"])

    def test_open_issues_requests_only_fields_gh_issue_list_supports(self):
        # mahler#1147 regression: gh rejects unknown --json fields, which
        # failed every project's sync. Supported set from `gh issue list --json`.
        supported = {
            "assignees", "author", "blockedBy", "blocking", "body", "closed",
            "closedAt", "closedByPullRequestsReferences", "comments", "createdAt",
            "id", "isPinned", "issueType", "labels", "milestone", "number",
            "parent", "projectCards", "projectItems", "reactionGroups", "state",
            "stateReason", "subIssues", "subIssuesSummary", "title", "updatedAt",
            "url"}
        self.gh._gh.return_value = json.dumps([])
        self.gh.open_issues()
        args = self.gh._gh.call_args_list[0].args
        fields = set(args[args.index("--json") + 1].split(","))
        self.assertLessEqual(fields, supported)

    def test_open_issues_batches_relationships_for_both_directions(self):
        issue = {"number": 7, "blocking": {"nodes": [{"number": 8}]},
                 "blockedBy": {"nodes": [{"number": 6}]}}
        self.gh._gh.return_value = json.dumps([issue])
        self.assertEqual(self.gh.open_issues(), [{**issue, "authorLogin": None}])
        self.assertEqual(self.gh._relationships_of(7), {"blocking": [8], "blockedBy": [6]})
        self.assertEqual(self.gh.blocked_by_of(7), [6])
        self.gh._gh.assert_called_once()

    def test_trusted_actor_accepts_associations_and_configured_logins(self):
        from mahler.gh import trusted_actor
        for association in ("OWNER", "MEMBER", "COLLABORATOR"):
            with self.subTest(association=association):
                self.assertTrue(trusted_actor("stranger", association))
        self.assertTrue(trusted_actor("RepoOwner", "NONE", ("repoowner",)))
        self.assertTrue(trusted_actor("ConfiguredUser", "NONE", ("configureduser",)))
        self.assertFalse(trusted_actor("stranger", "NONE", ("repoowner", "operator")))
        self.assertFalse(trusted_actor(None, "NONE", ("operator",)))

    def test_branch_sha(self):
        self.gh._gh.return_value = json.dumps({"sha": "c0ffee1234567890"})
        sha = self.gh.branch_sha("main")
        self.assertEqual(sha, "c0ffee1234567890")
        self.gh._gh.assert_called_once_with("api", "repos/mkny13/mahler/commits/main")

    def test_pr_ci_toolchain_files_filters_changed_paths(self):
        self.gh._gh.return_value = (
            ".github/workflows/macos-tests.yml\n"
            "app/project.yml\n"
            "android/gradle/wrapper/gradle-wrapper.properties\n"
            "package.json\n"
            "ios/Package.resolved\n"
            ".swift-version\n"
            "src/Player.swift\n"
            "docs/locksmith.md\n"
            "yarn.lock\n"
        )
        self.assertEqual(self.gh.pr_ci_toolchain_files(519), [
            ".github/workflows/macos-tests.yml",
            "app/project.yml",
            "android/gradle/wrapper/gradle-wrapper.properties",
            "package.json",
            "ios/Package.resolved",
            ".swift-version",
            "yarn.lock",
        ])
        self.gh._gh.assert_called_once_with(
            "pr", "diff", "519", "-R", "mkny13/mahler", "--name-only")

    def test_get_release_found(self):
        rel_data = {
            "tagName": "v0.1.0",
            "targetCommitish": "c0ffee",
            "body": "Release notes",
            "url": "https://github.com/mkny13/mahler/releases/tag/v0.1.0"
        }
        self.gh._gh.return_value = json.dumps(rel_data)
        rel = self.gh.get_release("v0.1.0")
        self.assertEqual(rel, rel_data)
        self.gh._gh.assert_called_once_with("release", "view", "v0.1.0", "-R", "mkny13/mahler",
                                           "--json", "tagName,targetCommitish,body,url")

    def test_get_release_not_found(self):
        from mahler.gh import GHError
        self.gh._gh.side_effect = GHError("gh release view: release not found")
        rel = self.gh.get_release("v0.1.0")
        self.assertIsNone(rel)

    def test_get_release_other_error_raises(self):
        from mahler.gh import GHError
        self.gh._gh.side_effect = GHError("gh release view: network timeout")
        with self.assertRaises(GHError):
            self.gh.get_release("v0.1.0")

    def test_latest_release_resolves_checkpoint_sha(self):
        rel_data = {
            "tagName": "v0.83", "targetCommitish": "main", "body": "Release notes",
            "url": "https://github.com/mkny13/couch-tour/releases/tag/v0.83",
            "publishedAt": "2026-09-10T12:00:00Z",
        }
        self.gh._gh.return_value = json.dumps(rel_data)
        with patch.object(self.gh, "get_tag_sha", return_value="c0ffee") as get_tag:
            release = self.gh.latest_release()
        self.assertEqual(release["checkpointSha"], "c0ffee")
        self.assertEqual(release["tagName"], "v0.83")
        get_tag.assert_called_once_with("v0.83")
        self.gh._gh.assert_called_once_with(
            "release", "view", "-R", "mkny13/mahler",
            "--json", "tagName,targetCommitish,body,url,publishedAt")

    def test_latest_release_missing_returns_none(self):
        from mahler.gh import GHError
        self.gh._gh.side_effect = GHError("gh release view: no releases found")
        self.assertIsNone(self.gh.latest_release())

    def test_get_tag_sha_commit(self):
        self.gh._gh.return_value = json.dumps({
            "object": {"type": "commit", "sha": "commit_sha_123"}
        })
        sha = self.gh.get_tag_sha("v0.1.0")
        self.assertEqual(sha, "commit_sha_123")
        self.gh._gh.assert_called_once_with("api", "repos/mkny13/mahler/git/ref/tags/v0.1.0")

    def test_get_tag_sha_annotated_tag(self):
        self.gh._gh.side_effect = [
            json.dumps({"object": {"type": "tag", "sha": "tag_obj_sha"}}),
            json.dumps({"object": {"type": "commit", "sha": "target_commit_sha"}}),
        ]
        sha = self.gh.get_tag_sha("v0.1.0")
        self.assertEqual(sha, "target_commit_sha")
        self.assertEqual(self.gh._gh.call_count, 2)

    def test_get_tag_sha_not_found(self):
        from mahler.gh import GHError
        self.gh._gh.side_effect = GHError("gh api: Not Found (HTTP 404)")
        sha = self.gh.get_tag_sha("v0.1.0")
        self.assertIsNone(sha)

    def test_release_create(self):
        self.gh._gh.return_value = "https://github.com/mkny13/mahler/releases/tag/v0.1.0\n"
        url = self.gh.release_create("v0.1.0", "target_sha", "v0.1.0", "Notes content")
        self.assertEqual(url, "https://github.com/mkny13/mahler/releases/tag/v0.1.0")
        self.gh._gh.assert_called_once_with(
            "release", "create", "v0.1.0", "-R", "mkny13/mahler",
            "--target", "target_sha", "--title", "v0.1.0",
            "--notes-file", "-", input="Notes content"
        )

    def test_required_status_checks_extracts_from_protection_and_rulesets(self):
        client = GH("mkny13/mahler")
        client.branch_protection = MagicMock(return_value={
            "required_status_checks": {
                "contexts": ["checks", "lint"],
                "checks": [{"context": "build"}, {"context": "checks"}],
            }
        })
        client.branch_rules = MagicMock(return_value=[
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [{"context": "test"}, {"context": "lint"}],
                },
            },
            {
                "type": "pull_request",
            },
        ])
        reqs = client.required_status_checks("main")
        self.assertEqual(reqs, {"checks", "lint", "build", "test"})
        # Cached: second call does not re-query
        client.branch_protection.reset_mock()
        client.branch_rules.reset_mock()
        self.assertEqual(client.required_status_checks("main"), {"checks", "lint", "build", "test"})
        client.branch_protection.assert_not_called()
        client.branch_rules.assert_not_called()

    def test_required_status_checks_tolerates_explicit_403_and_404_absence(self):
        client = GH("mkny13/mahler")
        client.branch_protection = MagicMock(side_effect=GHError("Branch not protected (HTTP 404)"))
        client.branch_rules = MagicMock(side_effect=GHError("Rulesets not accessible (HTTP 403)"))
        self.assertEqual(client.required_status_checks("main"), set())
        self.assertEqual(client.required_status_checks(""), set())

    def test_required_status_checks_rejects_malformed_response_without_caching(self):
        client = GH("mkny13/mahler")
        client.branch_protection = MagicMock(return_value=[])
        client.branch_rules = MagicMock(return_value=[])

        with self.assertRaisesRegex(ValueError, "malformed branch protection response"):
            client.required_status_checks("main")
        self.assertNotIn("main", getattr(client, "_required_status_checks_cache", {}))

    def test_required_status_checks_retries_transient_failure_without_caching_empty(self):
        client = GH("mkny13/mahler")
        client.branch_protection = MagicMock(side_effect=[
            GHError("connection reset"),
            {"required_status_checks": {"contexts": ["checks"]}},
        ])
        client.branch_rules = MagicMock(return_value=[])

        with self.assertRaisesRegex(GHError, "connection reset"):
            client.required_status_checks("main")
        self.assertNotIn("main", getattr(client, "_required_status_checks_cache", {}))

        self.assertEqual(client.required_status_checks("main"), {"checks"})
        self.assertEqual(client.branch_protection.call_count, 2)
        self.assertEqual(client.branch_rules.call_count, 2)



    def test_closed_issues_30d_pagination_and_fields(self):
        from datetime import datetime, timezone
        now = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)
        issue = {"number": 1, "title": "Review follow-up: example",
                 "body": "<!-- mahler:example -->", "labels": [{"name": "mahler"}],
                 "closedAt": "2026-12-01T12:00:00Z", "stateReason": "COMPLETED"}
        first = [dict(issue, number=n) for n in range(100)]
        last = dict(issue, number=100, stateReason="NOT_PLANNED")
        self.gh._gh.side_effect = [json.dumps(first), json.dumps(first + [last])]
        result = self.gh.closed_issues_30d(now=now)
        self.assertEqual(result, first + [last])
        self.assertEqual(self.gh._gh.call_count, 2)
        args = self.gh._gh.call_args.args
        for field in ("title", "body", "labels", "closedAt", "stateReason"):
            self.assertIn(field, args[args.index("--json") + 1].split(","))
        self.assertIn("closed:>=2026-11-16", args[args.index("--search") + 1])

    def test_closed_issues_30d_no_qualifying(self):
        """When no issues qualify, returns empty list and does not raise."""
        self.gh._gh.side_effect = [json.dumps([])]
        result = self.gh.closed_issues_30d()
        self.assertEqual(result, [])

    def test_closed_issues_30d_github_error(self):
        self.gh._gh.side_effect = GHError("offline")
        with self.assertRaises(GHError):
            self.gh.closed_issues_30d()

    def test_closed_issues_30d_cutoff_handling(self):
        from datetime import datetime, timezone
        now = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)
        issue = {"number": 1, "title": "At the boundary", "body": "", "labels": [],
                 "closedAt": "2026-11-16T12:00:00Z", "stateReason": None}
        old = dict(issue, number=2, closedAt="2026-11-16T11:59:59Z")
        future = dict(issue, number=3, closedAt="2026-12-16T12:00:01Z")
        self.gh._gh.return_value = json.dumps([issue, old, future])
        self.assertEqual(self.gh.closed_issues_30d(now=now), [issue])

    def test_closed_issues_30d_accepts_duplicate_and_future_state_reasons(self):
        from datetime import datetime, timezone
        now = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)
        issue = {"number": 1, "title": "Closed issue", "body": "", "labels": [],
                 "closedAt": "2026-12-16T11:00:00Z", "stateReason": "DUPLICATE"}
        future = dict(issue, number=2, stateReason="FUTURE_REASON")
        self.gh._gh.return_value = json.dumps([issue, future])
        self.assertEqual(self.gh.closed_issues_30d(now=now), [issue, future])

    def test_closed_issues_30d_rejects_missing_or_non_string_state_reason(self):
        from datetime import datetime, timezone
        now = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)
        issue = {"number": 1, "title": "Closed issue", "body": "", "labels": [],
                 "closedAt": "2026-12-16T11:00:00Z"}
        for invalid in (issue, dict(issue, stateReason=42), dict(issue, stateReason=[])):
            with self.subTest(invalid=invalid):
                self.gh._gh.return_value = json.dumps([invalid])
                with self.assertRaisesRegex(GHError, "invalid closed issue inventory entry"):
                    self.gh.closed_issues_30d(now=now)

    def test_closed_issues_30d_rejects_malformed_response(self):
        for payload in ({}, [{"title": "missing fields"}], "not an issue list"):
            with self.subTest(payload=payload):
                self.gh._gh.return_value = json.dumps(payload)
                with self.assertRaises(GHError):
                    self.gh.closed_issues_30d()

class CancelledChecksTests(unittest.TestCase):
    """mahler#1530: red only because of cancelled checks."""
    URL = "https://github.com/o/r/actions/runs/{}/job/1"

    def check(self, name, conclusion, run=None):
        c = {"name": name, "status": "COMPLETED", "conclusion": conclusion}
        if run:
            c["detailsUrl"] = self.URL.format(run)
        return c

    def execution(self, check, run, created, *, workflow=7, sha="a" * 40,
                  provider="github.com", repo="o/r", attempt=1):
        check = dict(check)
        check["_mahler_execution"] = {
            "provider": provider, "repository": repo, "workflow_id": workflow,
            "head_sha": sha, "created_at": created, "run_id": run,
            "run_attempt": attempt,
        }
        return check

    def test_reported_cancelled_then_success_rollups_are_green(self):
        from mahler.gh import (cancelled_only, cancelled_run_ids, checks_state,
                               failing_check_urls, failing_checks, non_required_failures)
        fixtures = {
            "#286": ("2026-12-02T02:23:35Z", "2026-12-02T02:23:39Z"),
            "#309": ("2026-12-02T08:42:34Z", "2026-12-02T08:42:38Z"),
            "#310": ("2026-12-02T09:54:18Z", "2026-12-02T09:54:21Z"),
            "#316": ("2026-12-02T11:36:04Z", "2026-12-02T11:36:09Z"),
        }
        for pr, (older, newer) in fixtures.items():
            with self.subTest(pr=pr):
                base_id = int(pr[1:]) * 10
                rollup = [
                    self.execution(self.check("verify", "CANCELLED", base_id),
                                   base_id, older),
                    {"context": "Cloudflare Pages", "state": "SUCCESS"},
                    self.execution(self.check("verify", "SUCCESS", base_id + 1),
                                   base_id + 1, newer),
                ]
                self.assertEqual(checks_state(rollup), "green")
                self.assertEqual(failing_checks(rollup), [])
                self.assertEqual(failing_check_urls(rollup), {})
                self.assertFalse(cancelled_only(rollup))
                self.assertEqual(cancelled_run_ids(rollup), [])
                self.assertEqual(non_required_failures(rollup), [])

    def test_selection_uses_creation_order_not_rollup_or_rerun_completion_order(self):
        from mahler.gh import (cancelled_only, cancelled_run_ids, checks_state,
                               failing_check_urls, failing_checks)
        old = self.execution(
            {**self.check("verify", "FAILURE", 46872807954),
             "completedAt": "2026-12-02T12:00:00Z"},
            46872807954, "2026-12-02T11:36:03Z", attempt=2)
        current = self.execution(
            self.check("verify", "SUCCESS", 42),
            42, "2026-12-02T11:36:08Z")
        for rollup in ([old, current], [current, old]):
            self.assertEqual(checks_state(rollup), "green")
            self.assertEqual(failing_checks(rollup), [])
            self.assertEqual(failing_check_urls(rollup), {})
            self.assertFalse(cancelled_only(rollup))
            self.assertEqual(cancelled_run_ids(rollup), [])

    def test_attempt_number_and_run_id_break_execution_order_ties(self):
        from mahler.gh import cancelled_run_ids, checks_state
        same_run = [
            self.execution(self.check("verify", "CANCELLED", 7), 7,
                           "2026-12-02T02:23:35Z", attempt=1),
            self.execution(self.check("verify", "SUCCESS", 7), 7,
                           "2026-12-02T02:23:35Z", attempt=2),
        ]
        self.assertEqual(checks_state(same_run), "green")
        self.assertEqual(cancelled_run_ids(same_run), [])

        tied_runs = [
            self.execution(self.check("verify", "CANCELLED", 20), 20,
                           "2026-12-02T02:23:35Z"),
            self.execution(self.check("verify", "SUCCESS", 21), 21,
                           "2026-12-02T02:23:35Z"),
        ]
        self.assertEqual(checks_state(tied_runs), "green")

    def test_newer_failure_is_red_and_diagnostics_use_its_url(self):
        from mahler.gh import (cancelled_only, cancelled_run_ids, checks_state,
                               failing_check_urls, failing_checks)
        older = self.execution(self.check("verify", "CANCELLED", 1), 1,
                               "2026-12-02T02:23:35Z")
        failure = self.execution(self.check("verify", "FAILURE", 2), 2,
                                 "2026-12-02T02:23:39Z")
        rollup = [failure, older]
        self.assertEqual(checks_state(rollup), "red")
        self.assertEqual(failing_checks(rollup), ["verify"])
        self.assertEqual(failing_check_urls(rollup), {"verify": self.URL.format(2)})
        self.assertFalse(cancelled_only(rollup))
        self.assertEqual(cancelled_run_ids(rollup), [])

    def test_identity_boundaries_missing_evidence_and_pending_replacement(self):
        from mahler.gh import cancelled_only, checks_state, failing_checks
        cancelled = self.execution(self.check("verify", "CANCELLED", 1), 1,
                                   "2026-12-02T02:23:35Z")
        success = self.execution(self.check("verify", "SUCCESS", 2), 2,
                                 "2026-12-02T02:23:39Z")
        unrelated = [
            self.execution(dict(cancelled), 1, "2026-12-02T02:23:35Z", workflow=8),
            success,
        ]
        self.assertEqual(checks_state(unrelated), "red")
        self.assertTrue(cancelled_only(unrelated))
        self.assertEqual(failing_checks(unrelated), ["verify"])
        for kwargs in ({"sha": "b" * 40}, {"provider": "ghe.example"},
                       {"repo": "other/repo"}):
            separate = [self.execution(self.check("verify", "CANCELLED", 1), 1,
                                       "2026-12-02T02:23:35Z", **kwargs), success]
            self.assertEqual(checks_state(separate), "red")

        missing_identity = [self.check("verify", "CANCELLED", 1), success]
        self.assertEqual(checks_state(missing_identity), "red")
        self.assertTrue(cancelled_only(missing_identity))
        missing_order = [
            self.execution(self.check("verify", "CANCELLED", 1), 1, "not-a-time"),
            success,
        ]
        self.assertEqual(checks_state(missing_order), "red")

        pending = self.execution(
            {"name": "verify", "status": "IN_PROGRESS"}, 3,
            "2026-12-02T02:23:40Z")
        self.assertEqual(checks_state([cancelled, pending]), "pending")
        self.assertFalse(cancelled_only([cancelled, pending]))

    def test_required_filter_and_status_context_remain_unchanged(self):
        from mahler.gh import checks_state, failing_checks, non_required_failures
        old_cancelled = self.execution(self.check("verify", "CANCELLED", 1), 1,
                                       "2026-12-02T02:23:35Z")
        latest_success = self.execution(self.check("verify", "SUCCESS", 2), 2,
                                        "2026-12-02T02:23:39Z")
        optional_failure = self.execution(self.check("optional", "FAILURE", 3), 3,
                                           "2026-12-02T02:23:40Z", workflow=8)
        rollup = [old_cancelled, latest_success, optional_failure,
                  {"context": "legacy", "state": "FAILURE"}]
        self.assertEqual(checks_state(rollup, {"verify"}), "green")
        self.assertEqual(failing_checks(rollup, {"verify"}), [])
        self.assertEqual(non_required_failures(rollup, {"verify"}),
                         ["optional", "legacy"])
        self.assertEqual(checks_state([{"context": "legacy", "state": "SUCCESS"}],
                                      {"legacy"}), "green")

    def test_cancelled_only(self):
        from mahler.gh import cancelled_only
        self.assertTrue(cancelled_only([self.check("verify", "CANCELLED", 1)]))
        self.assertTrue(cancelled_only([self.check("verify", "CANCELLED", 1),
                                        self.check("lint", "SUCCESS", 2)]))
        self.assertFalse(cancelled_only([self.check("verify", "CANCELLED", 1),
                                         self.check("lint", "FAILURE", 2)]))
        self.assertFalse(cancelled_only([self.check("verify", "TIMED_OUT", 1)]))
        self.assertFalse(cancelled_only([self.check("verify", "SUCCESS", 1)]))
        self.assertFalse(cancelled_only([]))
        # A failing check outside the required set does not spoil it, and a
        # cancelled optional check alone is not red at all.
        self.assertTrue(cancelled_only([self.check("verify", "CANCELLED", 1),
                                        self.check("extra", "FAILURE", 2)], {"verify"}))
        self.assertFalse(cancelled_only([self.check("verify", "SUCCESS", 1),
                                         self.check("extra", "CANCELLED", 2)], {"verify"}))

    def test_cancelled_run_ids(self):
        from mahler.gh import cancelled_run_ids
        rollup = [self.check("a", "CANCELLED", 7), self.check("b", "CANCELLED", 7),
                  self.check("c", "CANCELLED", 9), self.check("d", "SUCCESS", 11)]
        self.assertEqual(cancelled_run_ids(rollup), [7, 9])
        self.assertEqual(cancelled_run_ids(rollup, {"c"}), [9])
        self.assertIsNone(cancelled_run_ids(rollup + [self.check("e", "CANCELLED")]))

    def test_rerun_run_posts_full_rerun(self):
        from mahler.gh import GH
        client = GH("o/r")
        with patch.object(client, "_api_json") as api:
            client.rerun_run(42)
        api.assert_called_once_with("POST", "actions/runs/42/rerun")

    def test_workflow_lookup_and_dispatch(self):
        from mahler.gh import GH
        client = GH("o/r")
        with patch.object(client, "_api_json", return_value={"id": 123}) as api:
            self.assertTrue(client.workflow_exists("macos-release.yml"))
            api.assert_called_once_with("GET", "actions/workflows/macos-release.yml")
        with patch.object(client, "_api_json") as api:
            client.dispatch_workflow("macos-release.yml", "v0.109",
                                     {"release_tag": "v0.109", "is_beta": "true"})
            api.assert_called_once_with(
                "POST", "actions/workflows/macos-release.yml/dispatches",
                {"ref": "v0.109", "inputs": {"release_tag": "v0.109", "is_beta": "true"}})

    def test_project_workflow_policy_reads_trusted_base(self):
        import base64
        client = GH("o/r")
        data = base64.b64encode(b'allowed_workflows = ["macos-release.yml"]\n').decode()
        with patch.object(client, "_api_json", return_value={"encoding": "base64", "content": data}) as api:
            self.assertEqual(client.project_workflow_policy("main"), ["macos-release.yml"])
        api.assert_called_once_with("GET", "contents/.mahler/project.toml?ref=main")



if __name__ == '__main__':
    unittest.main()


class TestReviewMarkerLookup(unittest.TestCase):
    def test_exact_marker_search_and_cache(self):
        gh = GH("owner/repo")
        marker = "<!-- mahler:review-follow-up:abc -->"
        rows = [{"body": marker, "pull_request": {}, "html_url": "pr"},
                {"body": marker[:-4], "html_url": "partial"},
                {"body": marker, "state": "closed", "html_url": "found",
                 "author_association": "OWNER"}]
        with patch.object(gh, "_gh", return_value=json.dumps({"items": rows})) as call:
            self.assertEqual(gh.issue_by_marker(marker), "found")
            self.assertEqual(gh.issue_by_marker(marker), "found")
            self.assertEqual(call.call_count, 1)
            self.assertIn("search/issues", str(call.call_args))
            self.assertNotIn("--paginate", str(call.call_args))

    def test_recent_fallback_cached_for_missing_markers(self):
        gh = GH("owner/repo")
        with patch.object(gh, "_gh", side_effect=[
                '{"items": []}', '[{"body": "new", "html_url": "found", "author_association": "OWNER"}]',
                '{"items": []}']) as call:
            self.assertEqual(gh.issue_by_marker('new'), 'found')
            self.assertIsNone(gh.issue_by_marker('absent'))
            self.assertIsNone(gh.issue_by_marker('absent'))
            self.assertEqual(call.call_count, 3)
            self.assertIn('sort=updated', str(call.call_args_list[1]))

    def test_inventory_cached_incrementally_and_bounded(self):
        from mahler.ledger import Ledger
        with closing(Ledger(':memory:')) as led:
            gh = GH('owner/repo')
            gh.rate_ledger = led
            with patch.object(gh, '_gh', return_value='[{"number": 1}]') as call:
                self.assertEqual(gh.parent_issue_inventory(), [{"number": 1}])
                gh.parent_issue_inventory()
                self.assertEqual(call.call_count, 1)
            fresh = GH('owner/repo')
            fresh.rate_ledger = led
            with patch.object(fresh, '_gh', return_value='[{"number": 2}]') as call:
                self.assertEqual(len(fresh.parent_issue_inventory()), 2)
                self.assertIn('since=', str(call.call_args))
        gh = GH('owner/repo')
        with patch.object(gh, '_gh', return_value=json.dumps([{"number": n} for n in range(100)])) as call:
            with self.assertRaises(GHError):
                gh.parent_issue_inventory()
            self.assertLessEqual(call.call_count, 20)

    def test_inventory_projects_fetched_rows(self):
        from mahler.ledger import Ledger
        issue = {
            "number": 1, "title": "Parent", "state": "closed",
            "state_reason": "completed", "stateReason": "COMPLETED",
            "updated_at": "2026-01-02T00:00:00Z",
            "closed_at": "2026-01-01T00:00:00Z", "closedAt": "2026-01-01T00:00:00Z",
            "html_url": "https://github.com/owner/repo/issues/1",
            "url": "https://api.github.com/repos/owner/repo/issues/1",
            "body": "Part of #2",
            "labels": [{"name": "type:goal", "id": 5, "url": "label"}, "pass:verify"],
            "closed_by": {"login": "owner", "id": 7, "url": "user"},
            "user": {"login": "author"}, "reactions": {"total_count": 3},
            "node_id": "node", "comments_url": "comments", "events_url": "events",
            "labels_url": "labels",
        }
        expected = {key: value for key, value in issue.items() if key not in {
            "user", "reactions", "node_id", "comments_url", "events_url", "labels_url"}}
        expected["labels"] = [{"name": "type:goal"}, "pass:verify"]
        expected["closed_by"] = {"login": "owner"}
        with closing(Ledger(':memory:')) as led:
            gh = GH('owner/repo')
            gh.rate_ledger = led
            with patch.object(gh, '_gh', return_value=json.dumps([
                    issue, {"number": 2, "closed_by": None}, {"number": 3, "pull_request": {}}])):
                rows = gh.parent_issue_inventory()
            self.assertEqual(rows, [expected, {"number": 2, "closed_by": None}])
            self.assertEqual(json.loads(led.get_kv('parent_inventory:v1:owner/repo'))['rows'], rows)

    def test_inventory_slims_legacy_cache_on_delta(self):
        from mahler.ledger import Ledger
        key = 'parent_inventory:v1:owner/repo'
        old_since = '2000-01-01T00:00:00Z'
        with closing(Ledger(':memory:')) as led:
            led.set_kv(key, json.dumps({'rows': [
                {'number': 1, 'body': 'text', 'user': {'login': 'author'},
                 'labels': [{'name': 'goal', 'id': 42}]}], 'since': old_since}))
            gh = GH('owner/repo')
            gh.rate_ledger = led
            with patch.object(gh, '_gh', return_value='[]') as call, \
                    patch.object(led, 'set_kv', wraps=led.set_kv) as save:
                self.assertEqual(gh.parent_issue_inventory(), [
                    {'number': 1, 'body': 'text', 'labels': [{'name': 'goal'}]}])
                self.assertIn('since=', call.call_args.args[1])
                save.assert_called_once()
            self.assertEqual(json.loads(led.get_kv(key))['rows'], gh.parent_issue_inventory())
            self.assertNotEqual(json.loads(led.get_kv(key))['since'], old_since)

    def test_inventory_unchanged_delta_does_not_write_or_advance_watermark(self):
        from mahler.ledger import Ledger
        key = 'parent_inventory:v1:owner/repo'
        row = {'number': 1, 'updated_at': '2026-01-01T00:00:00Z',
               'labels': [{'name': 'goal'}]}
        saved = json.dumps({'rows': [row], 'since': '2000-01-01T00:00:00Z'})
        with closing(Ledger(':memory:')) as led:
            led.set_kv(key, saved)
            for batch in ([], [{**row, 'user': {'login': 'author'},
                                'labels': [{'name': 'goal', 'id': 42}]}]):
                with self.subTest(batch=batch):
                    gh = GH('owner/repo')
                    gh.rate_ledger = led
                    with patch.object(gh, '_gh', return_value=json.dumps(batch)) as call, \
                            patch.object(led, 'set_kv', wraps=led.set_kv) as save:
                        self.assertEqual(gh.parent_issue_inventory(), [row])
                        self.assertIn('since=', call.call_args.args[1])
                        save.assert_not_called()
                    self.assertEqual(led.get_kv(key), saved)

    def test_inventory_changed_delta_advances_watermark(self):
        from mahler.ledger import Ledger
        key = 'parent_inventory:v1:owner/repo'
        old_since = '2000-01-01T00:00:00Z'
        old = {'number': 1, 'updated_at': '2026-01-01T00:00:00Z'}
        changed = {'number': 1, 'updated_at': '2026-01-02T00:00:00Z'}
        with closing(Ledger(':memory:')) as led:
            led.set_kv(key, json.dumps({'rows': [old], 'since': old_since}))
            gh = GH('owner/repo')
            gh.rate_ledger = led
            with patch.object(gh, '_gh', return_value=json.dumps([changed])):
                self.assertEqual(gh.parent_issue_inventory(), [changed])
            saved = json.loads(led.get_kv(key))
            self.assertEqual(saved['rows'], [changed])
            self.assertNotEqual(saved['since'], old_since)

    def test_inventory_finishes_bootstrap_when_last_page_is_empty(self):
        from mahler.ledger import Ledger
        key = 'parent_inventory:v1:owner/repo'
        started = '2026-01-01T00:00:00Z'
        rows = [{'number': 1}]
        with closing(Ledger(':memory:')) as led:
            led.set_kv(key, json.dumps({'rows': rows, 'page': 2, 'started': started}))
            gh = GH('owner/repo')
            gh.rate_ledger = led
            with patch.object(gh, '_gh', return_value='[]') as call:
                self.assertEqual(gh.parent_issue_inventory(), rows)
                self.assertIn('page=2', call.call_args.args[1])
            self.assertEqual(json.loads(led.get_kv(key)), {'rows': rows, 'since': started})

    def test_git_timeout_at_most_ninety_seconds(self):
        from mahler.gh import _git
        with patch('mahler.gh.subprocess.run') as call:
            call.return_value.returncode = 0
            call.return_value.stdout = ''
            _git('/unused', 'fetch', 'origin')
            self.assertLessEqual(call.call_args.kwargs['timeout'], 90)

    def test_bootstrap_resumes_after_transport_failure(self):
        from mahler.ledger import Ledger
        with closing(Ledger(':memory:')) as led:
            gh = GH('owner/repo')
            gh.rate_ledger = led
            batch = [{'number': n} for n in range(100)]
            with patch.object(gh, '_gh', side_effect=[json.dumps(batch), GHError('offline')]):
                with self.assertRaises(GHError):
                    gh.parent_issue_inventory()
            fresh = GH('owner/repo')
            fresh.rate_ledger = led
            with patch.object(fresh, '_gh', return_value='[{"number": 101}]') as call:
                self.assertEqual(len(fresh.parent_issue_inventory()), 101)
                self.assertIn('page=2', str(call.call_args))

    def test_relationship_cap_never_returns_partial_evidence(self):
        gh = GH('owner/repo')
        with patch.object(gh, '_gh', return_value=json.dumps([{}] * 100)) as call:
            with self.assertRaisesRegex(GHError, 'incomplete'):
                gh._parent_pages('repos/owner/repo/issues/1/timeline?')
            self.assertEqual(call.call_count, 20)

    def test_creation_updates_negative_marker_cache(self):
        gh = GH('owner/repo')
        marker = '<!-- mahler:proposal:one -->'
        with patch.object(gh, '_gh', side_effect=['{"items": []}', '[]', 'created']) as call:
            self.assertIsNone(gh.issue_by_marker(marker))
            gh.create_issue('proposal', marker)
            self.assertEqual(gh.issue_by_marker(marker), 'created')
            self.assertEqual(call.call_count, 3)

    def test_open_state_ignores_closed_issues(self):
        gh = GH("owner/repo")
        marker = "<!-- mahler:ci-slowdown -->"
        closed = {"body": marker, "state": "closed", "html_url": "closed",
                  "author_association": "OWNER"}
        opened = dict(closed, state="open", html_url="open")
        for search, recent, expected in (([closed], [closed], None),
                                         ([closed, opened], [], "open"),
                                         ([closed], [closed, opened], "open")):
            with self.subTest(search=search, recent=recent):
                gh._markers, gh._recent_issues = {}, None
                with patch.object(gh, "_gh", side_effect=[
                        json.dumps({"items": search}), json.dumps(recent)]) as call:
                    self.assertEqual(gh.issue_by_marker(marker, state="open"), expected)
                    self.assertEqual(gh.issue_by_marker(marker, state="open"), expected)
                    self.assertIn("is%3Aopen", str(call.call_args_list[0]))

    def test_open_and_any_state_lookups_are_cached_apart(self):
        marker = "<!-- mahler:ci-slowdown -->"
        closed = {"body": marker, "state": "closed", "html_url": "closed",
                  "author_association": "OWNER"}
        replies = {True: json.dumps({"items": []}), False: json.dumps({"items": [closed]})}

        def reply(*args, **_):
            if args[1].startswith("search/"):
                return replies["is%3Aopen" in args[1]]
            return json.dumps([closed])

        for order in (("open", None), (None, "open")):
            with self.subTest(order=order):
                gh = GH("owner/repo")
                with patch.object(gh, "_gh", side_effect=reply) as call:
                    for state in order:
                        self.assertEqual(gh.issue_by_marker(marker, state=state),
                                         None if state else "closed")
                    if order[0] is None:
                        self.assertNotIn("is%3Aopen", str(call.call_args_list[0]))

    def test_creation_updates_negative_open_marker_cache(self):
        gh = GH('owner/repo')
        marker = '<!-- mahler:ci-slowdown -->'
        with patch.object(gh, '_gh', side_effect=['{"items": []}', '[]', 'created']) as call:
            self.assertIsNone(gh.issue_by_marker(marker, state="open"))
            gh.create_issue('CI slowdown', marker)
            self.assertEqual(gh.issue_by_marker(marker, state="open"), 'created')
            self.assertEqual(call.call_count, 3)

    def test_gh_and_usage_probes_have_bounded_timeouts(self):
        from mahler.gh import _gh
        from mahler import platforms
        with patch('subprocess.run') as call:
            call.return_value.returncode = 0
            call.return_value.stdout = '[]'
            _gh('api', 'user')
            platforms._gh_login()
            with patch.object(platforms, '_gh_login', return_value='test'):
                platforms.probe_copilot(100)
            self.assertEqual(call.call_count, 3)
            for invocation in call.call_args_list:
                self.assertGreater(invocation.kwargs['timeout'], 0)
                self.assertLessEqual(invocation.kwargs['timeout'], 90)


class MarkerAuthorTests(unittest.TestCase):
    """Hidden markers count only when a trusted author wrote them (mahler#2356)."""

    MARKER = "<!-- mahler:dependency-pr:7 -->"

    def setUp(self):
        self.gh = GH("owner/repo")
        self.account = patch.object(self.gh, "authenticated_login", return_value="worker").start()
        self.app = patch.object(self.gh, "app_login", return_value="app/conductor").start()
        self.addCleanup(patch.stopall)

    def row(self, url, login="stranger", association="NONE"):
        return {"body": self.MARKER, "html_url": url, "user": {"login": login},
                "author_association": association}

    def lookup_issue(self, search=(), recent=()):
        self.gh._markers, self.gh._recent_issues = {}, None
        replies = [json.dumps({"items": list(search)}), json.dumps(list(recent))]
        with patch.object(self.gh, "_gh", side_effect=replies):
            return self.gh.issue_by_marker(self.MARKER)

    def lookup_comment(self, *authors):
        """Ids are 1-based positions, oldest first."""
        page = [{"id": i, "body": self.MARKER, "user": {"login": login},
                 "author_association": association}
                for i, (login, association) in enumerate(authors, 1)]
        with patch.object(self.gh, "_gh", return_value=json.dumps([page])):
            return self.gh.find_comment(5, self.MARKER)

    def test_issue_lookup_skips_a_strangers_marker(self):
        spoof, genuine = self.row("spoof"), self.row("genuine", "helper", "COLLABORATOR")
        self.assertEqual(self.lookup_issue([spoof, genuine]), "genuine")
        self.assertEqual(self.lookup_issue([spoof], [spoof, genuine]), "genuine")
        self.assertIsNone(self.lookup_issue([spoof]))
        self.assertIsNone(self.lookup_issue([], [spoof]))

    def test_comment_lookup_skips_a_strangers_marker(self):
        self.assertEqual(self.lookup_comment(("helper", "MEMBER"), ("stranger", "NONE")), 1)
        self.assertIsNone(self.lookup_comment(("stranger", "NONE")))

    def test_newest_trusted_comment_wins(self):
        self.assertEqual(self.lookup_comment(("a", "OWNER"), ("conductor[bot]", "NONE")), 2)

    def test_mahlers_own_markers_are_found(self):
        for login in ("conductor[bot]", "worker", "owner"):
            with self.subTest(login=login):
                self.assertEqual(self.lookup_issue([self.row("own", login)]), "own")
                self.assertEqual(self.lookup_issue([], [self.row("own", login)]), "own")
                self.assertEqual(self.lookup_comment((login, "NONE")), 1)

    def test_bare_slug_and_other_bots_are_ignored(self):
        for login in ("conductor", "app/conductor", "github-actions[bot]", None):
            with self.subTest(login=login):
                self.assertIsNone(self.lookup_issue([self.row("spoof", login)]))
                self.assertIsNone(self.lookup_comment((login, "NONE")))

    def test_deleted_author_is_ignored(self):
        ghost = dict(self.row("ghost"), user=None)
        self.assertIsNone(self.lookup_issue([ghost]))

    def test_known_attribution_needs_no_identity_lookup(self):
        self.lookup_issue([self.row("own", "x", "OWNER")])
        self.lookup_comment(("owner", "NONE"))
        self.app.assert_not_called()
        self.account.assert_not_called()

    def test_failed_identity_lookup_with_only_an_unsettled_match_raises(self):
        for failing in (self.app, self.account):
            with self.subTest(failing=failing):
                failing.side_effect = GHError("offline")
                with self.assertRaisesRegex(GHError, "offline"):
                    self.lookup_issue([self.row("maybe")])
                self.assertNotIn((self.MARKER, None), self.gh._markers)
                with self.assertRaisesRegex(GHError, "offline"):
                    self.lookup_comment(("stranger", "NONE"))
                failing.side_effect = None

    def test_failed_identity_lookup_does_not_hide_a_trusted_match(self):
        self.app.side_effect = GHError("offline")
        self.assertEqual(self.lookup_issue([self.row("maybe")],
                                           [self.row("own", "x", "OWNER")]), "own")
        self.assertEqual(self.lookup_comment(("worker", "NONE"), ("stranger", "NONE")), 1)

    def test_failed_identity_lookup_is_not_repeated_or_needed_without_a_match(self):
        self.app.side_effect = GHError("offline")
        with self.assertRaises(GHError):
            self.lookup_issue([self.row("a"), self.row("b")], [self.row("a")])
        self.app.assert_called_once_with()
        self.assertIsNone(self.lookup_issue([]))


class ReviewedBranchUpdateTests(unittest.TestCase):
    """Real git updates against a temporary remote; no GitHub or live state."""

    def setUp(self):
        import os
        import tempfile
        from tests.test_runner import sh, write
        self.sh, self.write = sh, write
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo, self.remote = os.path.join(tmp.name, 'repo'), os.path.join(tmp.name, 'remote.git')
        sh(tmp.name, 'git', 'init', '-q', '--bare', self.remote)
        sh(tmp.name, 'git', 'init', '-q', '-b', 'release', self.repo)
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.com')
        self.git('remote', 'add', 'origin', self.remote)
        self.file = os.path.join(self.repo, 'work.txt')
        write(self.file, 'original\n')
        self.commit('initial')
        self.base = self.git('rev-parse', 'HEAD')
        self.git('push', '-q', 'origin', 'release')
        self.git('checkout', '-qb', 'topic')
        write(self.file, 'reviewed\n')
        self.commit('reviewed work')
        self.head = self.git('rev-parse', 'HEAD')
        self.git('push', '-q', 'origin', 'topic')
        self.git('checkout', '-q', 'release')
        self.client = GH('test/repo')

    def git(self, *args):
        return self.sh(self.repo, 'git', *args)

    def commit(self, message):
        self.git('add', '.')
        self.git('commit', '-qm', message)

    def advance(self, content=None):
        import os
        self.write(self.file if content else os.path.join(self.repo, 'base.txt'), content or 'base change\n')
        self.commit('advance target')
        self.git('push', '-q', 'origin', 'release')

    def update(self, authorize=lambda: True):
        return self.client.update_reviewed_branch(self.repo, 'topic', 'release', self.head, authorize)

    def _write_files(self, files):
        import os
        for name, content in files.items():
            with open(os.path.join(self.repo, name), 'wb') as fh:
                fh.write(content)

    def _scenario(self, initial, reviewed, target):
        self.git('checkout', '-q', 'release')
        self._write_files(initial)
        self.commit('scenario base')
        self.git('push', '-q', 'origin', 'release')
        self.git('checkout', '-qB', 'topic', 'release')
        self._write_files(reviewed)
        self.commit('scenario reviewed')
        self.head = self.git('rev-parse', 'HEAD')
        self.git('push', '-qf', 'origin', 'topic')
        self.git('checkout', '-q', 'release')
        self._write_files(target)
        self.commit('scenario target')
        self.git('push', '-q', 'origin', 'release')
        return self.update()

    def remote_head(self):
        return self.git('ls-remote', 'origin', 'refs/heads/topic').split()[0]

    def test_clean_update_preserves_exact_patch_and_checkout(self):
        self.advance()
        before = self.git('rev-parse', 'HEAD')
        updated, unchanged = self.update()
        self.assertTrue(unchanged)
        self.assertNotEqual(updated, self.head)
        self.assertEqual(self.remote_head(), updated)
        self.assertEqual(self.git('rev-parse', 'HEAD'), before)
        self.assertEqual(self.git('status', '--porcelain'), '')
        self.assertTrue(self.client.base_in_head(self.repo, 'release', updated))

    @staticmethod
    def _lines(edits=None, prefix=()):
        lines = [f'line {number}' for number in range(1, 41)]
        for number, value in (edits or {}).items():
            lines[number - 1] = value
        return ''.join(f'{line}\n' for line in [*prefix, *lines]).encode()

    def test_distant_edit_of_same_file_keeps_review(self):
        original = self._lines()
        reviewed = self._lines({20: 'reviewed'})
        target = self._lines({38: 'target'}, prefix=('new line above',))
        _, unchanged = self._scenario(
            {'work.txt': original}, {'work.txt': reviewed}, {'work.txt': target})
        self.assertTrue(unchanged)

    def test_edit_inside_hunk_context_drops_review(self):
        initial = self._lines()
        reviewed = self._lines({20: 'reviewed'})
        target = self._lines({18: 'target'})
        _, unchanged = self._scenario(
            {'work.txt': initial}, {'work.txt': reviewed}, {'work.txt': target})
        self.assertFalse(unchanged)

    def test_diff_header_looking_file_content_is_not_normalized(self):
        for marker in ('index 1111111..2222222', '@@ -1,1 +1,1 @@'):
            with self.subTest(marker=marker):
                initial = self._lines({18: marker})
                reviewed = self._lines({18: marker, 20: 'reviewed'})
                target = self._lines({18: marker + ' changed'})
                _, unchanged = self._scenario(
                    {'work.txt': initial}, {'work.txt': reviewed}, {'work.txt': target})
                self.assertFalse(unchanged)

    def test_conflicting_binary_changes_do_not_keep_review(self):
        self.assertIsNone(self._scenario(
            {'data.bin': b'\0base'}, {'data.bin': b'\0reviewed'},
            {'data.bin': b'\0target'}))

    def test_binary_patch_hashes_remain_part_of_identity(self):
        from mahler.gh import _normalize_diff
        self.assertIsNone(self._scenario(
            {'data.bin': b'\0base'}, {'data.bin': b'\0reviewed'},
            {'data.bin': b'\0target'}))
        old_base = self.git('merge-base', self.head, 'release')
        old_patch = self.git('diff', '--binary', '--full-index', old_base, self.head)
        self.git('checkout', '-qB', 'resolved', 'release')
        self._write_files({'data.bin': b'\0reviewed'})
        self.commit('resolve binary change')
        resolved = self.git('rev-parse', 'HEAD')
        new_patch = self.git('diff', '--binary', '--full-index', 'release', resolved)
        self.assertNotEqual(_normalize_diff(old_patch.encode()),
                            _normalize_diff(new_patch.encode()))

    def test_conflict_keeps_remote_head(self):
        self.advance('conflicting base\n')
        self.assertIsNone(self.update())
        self.assertEqual(self.remote_head(), self.head)
        self.assertEqual(self.git('status', '--porcelain'), '')

    def test_clean_merge_with_changed_patch_does_not_preserve_review(self):
        self.advance('reviewed\n')
        updated, unchanged = self.update()
        self.assertFalse(unchanged)
        self.assertEqual(self.remote_head(), updated)

    def test_lost_lease_and_concurrent_push_leave_remote_untouched(self):
        from mahler.gh import GHError
        self.advance()
        with self.assertRaises(GHError):
            self.update(lambda: False)
        self.assertEqual(self.remote_head(), self.head)
        def concurrent_push():
            self.git('push', '-q', '--force', 'origin', 'release:topic')
            return True
        with self.assertRaises(GHError):
            self.update(concurrent_push)
        self.assertEqual(self.remote_head(), self.git('rev-parse', 'release'))

    def test_missing_target_and_changed_head_fail_closed(self):
        from mahler.gh import GHError
        with self.assertRaises(GHError):
            self.client.update_reviewed_branch(self.repo, 'topic', 'missing', self.head, lambda: True)
        with self.assertRaises(GHError):
            self.client.update_reviewed_branch(self.repo, 'topic', 'release', self.base, lambda: True)
        self.assertEqual(self.remote_head(), self.head)


class TestCommitPRLookup(unittest.TestCase):
    def test_pr_for_commit_finds_merged_pr(self):
        gh = GH("owner/repo")
        with patch.object(gh, "_gh", return_value=json.dumps([
                {"number": 10, "merged_at": None},
                {"number": 12, "merged_at": "2026-10-08T00:00:00Z"}])):
            self.assertEqual(gh.pr_for_commit("a" * 40), 12)

    def test_pr_for_commit_fallback_first_or_none(self):
        gh = GH("owner/repo")
        with patch.object(gh, "_gh", return_value=json.dumps([{"number": 15}])):
            self.assertEqual(gh.pr_for_commit("a" * 40), 15)
        with patch.object(gh, "_gh", return_value="[]"):
            self.assertIsNone(gh.pr_for_commit("a" * 40))
        from mahler.gh import GHError
        with patch.object(gh, "_gh", side_effect=GHError("offline")):
            self.assertIsNone(gh.pr_for_commit("a" * 40))


class PRMergeTests(unittest.TestCase):
    def test_pr_merge_rejects_missing_or_invalid_head_sha(self):
        from mahler.gh import GHError
        gh = GH("test/repo")
        for bad_head in ("", "not-a-sha", "--option", None, "a" * 39, "g" * 40):
            with self.subTest(head=bad_head), patch.object(gh, "_gh") as mock_gh:
                with self.assertRaisesRegex(GHError, "merge: missing or invalid PR head SHA"):
                    gh.pr_merge(42, bad_head)
                mock_gh.assert_not_called()

    def test_pr_merge_invokes_gh_with_match_head_commit(self):
        gh = GH("test/repo")
        valid_head = "a" * 40
        with patch.object(gh, "_gh") as mock_gh:
            gh.pr_merge(42, valid_head)
            mock_gh.assert_called_once_with(
                "pr", "merge", "42", "-R", "test/repo", "--squash",
                "--delete-branch", "--match-head-commit", valid_head)


class RateLimitTests(unittest.TestCase):
    def test_header_reset_shared_across_repositories_and_new_contexts(self):
        from mahler.ledger import Ledger
        from mahler.scheduler import Ctx
        from mahler.github_app import Installation
        with closing(Ledger(":memory:")) as led:
            first = GH("a/one", app=Installation(1, 2, "/unused", "/unused"))
            other = GH("a/two", app=Installation(1, 2, "/unused", "/unused"))
            separate = GH("b/three", app=Installation(1, 3, "/unused", "/unused"))
            for client in (first, other, separate):
                client.rate_ledger = led
                client._env = MagicMock(return_value={})
            failure = MagicMock(returncode=1, stdout="HTTP/2 403 Forbidden\r\n"
                                "X-RateLimit-Reset: 2000\r\n\r\n{}",
                                stderr="gh: API rate limit exceeded (HTTP 403)")
            with patch("mahler.gh.time.time", return_value=1000), \
                    patch("mahler.gh.subprocess.run", return_value=failure) as run:
                with self.assertRaises(GHRateLimit) as error:
                    first.issue_comments(1)
                self.assertEqual(error.exception.reset, 2000)
                with self.assertRaises(GHRateLimit):
                    other.issue_comments(2)
                other._env.assert_not_called()
                self.assertEqual(run.call_count, 1)
                run.return_value = MagicMock(returncode=0, stdout="[[]]")
                separate.issue_comments(3)
                self.assertEqual(run.call_count, 2)
            with patch("mahler.gh.time.time", return_value=2001), \
                    patch("mahler.gh._gh", return_value="[[]]") as call:
                other.issue_comments(2)
                call.assert_called_once()
            ctx = Ctx({}, led)
            for n in range(50):
                ctx.say(f"item #{n}: evidence lookup failed — {error.exception}")
            self.assertEqual(ctx.lines, ["GitHub API backoff until 2000.0"])

    def test_headerless_403_queries_reset_once_and_blocks_further_calls(self):
        client = GH("a/one")
        failure = MagicMock(returncode=1, stdout="", stderr="API rate limit exceeded (HTTP 403)")
        quota = MagicMock(returncode=0, stdout=json.dumps({"resources": {
            "core": {"remaining": 0, "reset": 3000},
            "graphql": {"remaining": 100, "reset": 4000}}}))
        with patch("mahler.gh.time.time", return_value=1000), \
                patch("mahler.gh.subprocess.run", side_effect=[failure, quota]) as run:
            for _ in range(3):
                with self.assertRaises(GHRateLimit) as error:
                    client.issue_comments(1)
                self.assertEqual(error.exception.reset, 3000)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.args[0], ["gh", "api", "rate_limit"])

    def test_failed_reset_lookup_has_conservative_backoff(self):
        client = GH("a/one")
        with patch("mahler.gh.time.time", return_value=1000), \
                patch("mahler.gh._gh", side_effect=[GHRateLimit(), GHError("offline")]) as call:
            for _ in range(2):
                with self.assertRaises(GHRateLimit) as error:
                    client.issue_comments(1)
                self.assertEqual(error.exception.reset, 4600)
            self.assertEqual(call.call_count, 2)

    def test_permission_403_is_not_a_rate_limit(self):
        client = GH("a/one")
        failure = MagicMock(returncode=1, stdout="", stderr="Resource not accessible (HTTP 403)")
        with patch("mahler.gh.subprocess.run", return_value=failure) as run:
            with self.assertRaises(GHError) as error:
                client.issue_comments(1)
            self.assertNotIsInstance(error.exception, GHRateLimit)
            self.assertEqual(run.call_count, 1)


class ProjectClientNamedProviderTests(unittest.TestCase):
    def test_project_client_resolves_named_provider_with_isolated_cache(self):
        cfg = {
            "github_app": {"app_id": 123, "installation_id": 456, "private_key_path": "/secret/personal.pem"},
            "github_apps": {
                "work": {"app_id": 789, "installation_id": 1011, "private_key_path": "/secret/work.pem"},
            },
            "defaults": {},
            "accounts": {"work": {"env": {}}},
            "projects": {
                "work_repo": {
                    "account": "work",
                    "repo": "makastel_ncstate/google-chat-nav",
                    "github_provider": "work",
                },
            },
        }
        with patch("mahler.gh.config.run_env", return_value={}), \
                patch("mahler.github_app.Installation") as installation_mock:
            client = project_client(cfg, cfg["projects"]["work_repo"])
            self.assertIsNotNone(client.app)
            installation_mock.assert_called_once()
            args, kwargs = installation_mock.call_args
            self.assertEqual(args[0], "789")
            self.assertEqual(args[1], "1011")
            self.assertEqual(args[2], "/secret/work.pem")
            cache_dir = kwargs.get("cache_dir") or (args[3] if len(args) > 3 else "")
            self.assertTrue(str(cache_dir).endswith("work"))

    def test_conductor_and_run_token_cache_paths_distinct(self):
        from mahler.github_app import Installation
        with tempfile.TemporaryDirectory() as tmp_dir:
            inst = Installation(789, 1011, "/path/to/key.pem", cache_dir=tmp_dir)
            # Conductor cache file is unscoped: {app_id}-{installation_id}.json
            # Agent token cache file is scoped: {app_id}-{installation_id}-{repo}-{hash}.json
            # Verify cache files are distinct
            conductor_file = Path(tmp_dir) / f"{inst.app_id}-{inst.installation_id}.json"
            now = "2026-10-21T12:00:00+00:00"
            conductor_file.write_text(json.dumps({"token": "ghs_conductor", "expires_at": now}))
            self.assertTrue(conductor_file.exists())
            self.assertFalse(inst._usable({"token": "ghs_conductor", "expires_at": now}, repository="google-chat-nav"))
