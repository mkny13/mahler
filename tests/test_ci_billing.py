"""CI that GitHub never starts because the Actions allowance is used up (mahler#2411).

The payload is the one seen live on 2026-12-23: a job that "failed" with no runner,
no steps, no log and a billing annotation.
"""

import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import tests
from mahler import ci_failures, config, platforms, scheduler, ship, waits
from mahler import gh as gh_module
from mahler.ledger import Ledger
from tests.test_ship import FakeGH

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
NOTE = ("The job was not started because recent account payments have failed or your "
        "spending limit needs to be increased. Please check the 'Billing & plans' section "
        "in your settings")
REFUSED = {"conclusion": "failure", "runner_id": 0, "steps": []}
STEP_FAILED = {"conclusion": "failure", "runner_id": 9,
               "steps": [{"name": "Run tests", "conclusion": "failure"}]}


CANCELLED = {"conclusion": "cancelled", "runner_id": 0, "steps": []}


def check(run=42, job=7, name="verify", conclusion="FAILURE", at="2026-12-23T11:00:00Z",
          started=None):
    return {"name": name, "status": "COMPLETED", "conclusion": conclusion, "completedAt": at,
            "startedAt": started or at,
            "detailsUrl": f"https://github.com/x/y/actions/runs/{run}/job/{job}"}


def matrix(run, refused_job, cancelled_job):
    """A matrix whose first job billing refused; fail-fast cancelled the second."""
    return [check(run, refused_job, "verify (1)"),
            check(run, cancelled_job, "verify (2)", "CANCELLED")]


class BillingGH(FakeGH):
    """Two open PRs, 88 and 89, whose checks and jobs each test sets."""

    def __init__(self):
        super().__init__()
        self.rollups = {88: [check()], 89: [check(43, 8)]}
        self.jobs = {7: REFUSED, 8: REFUSED, 9: REFUSED}
        self.notes = {n: [{"message": NOTE}] for n in self.jobs}
        self.jobs.update({17: CANCELLED, 18: CANCELLED, 19: CANCELLED})
        self.base = [{"name": "verify", "conclusion": "SUCCESS"}]
        self.private = True
        self.heads = {}
        self.reruns, self.issues = [], []
        self.rerun_error = self.job_error = None

    def pr_view(self, number):
        return {**super().pr_view(number), "statusCheckRollup": self.rollups[number],
                "headRefOid": self.heads.get(number, self.head_sha)}

    def actions_job(self, job_id):
        if self.job_error:
            raise self.job_error
        return self.jobs[int(job_id)]

    def check_run_annotations(self, job_id):
        return self.notes.get(int(job_id), [])

    def failed_step(self, url):
        job = self.jobs[int(url.rsplit("/", 1)[1])]
        return next((s["name"] for s in job["steps"]), None)

    def repo_is_private(self):
        return self.private

    def base_checks(self, branch):
        return self.base

    def rerun_run(self, run_id):
        self.reruns.append(run_id)
        if self.rerun_error:
            raise self.rerun_error

    def create_issue(self, title, body="", labels=()):
        self.issues.append(title)
        return "https://github.com/x/y/issues/99"


class BillingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(mock.patch.object(config, "RUNS_DIR", tmp.name))
        self.enterContext(mock.patch.object(platforms, "available", return_value=True))
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["x"] = {"path": tmp.name, "repo": "x/y"}
        self.now = NOW
        self.led = Ledger(":memory:", clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(cfg, self.led, dry_run=False)
        self.gh = BillingGH()
        self.enterContext(mock.patch.object(self.ctx, "gh", return_value=self.gh))
        self.ping = self.enterContext(mock.patch.object(self.ctx, "ping"))
        self.start = self.enterContext(mock.patch.object(ship, "start"))
        self.add(5, 88)

    def add(self, n, pr):
        self.led.upsert_item("x", n, state="verifying", priority=2, title="Exporter",
                             branch=f"mahler/{n}-x", pr=pr)

    def item(self, n=5):
        return self.led.item("x", n)

    def wait_record(self, n=5):
        return json.loads(self.led.get_kv(f"wait:x#{n}") or "null")

    def ship(self):
        ship.ship(self.ctx, [{"name": "x"}])

    def recheck(self, **later):
        self.now += timedelta(**later)
        waits.recheck(self.ctx, "x")

    def recheck_at(self, when):
        self.now = when
        waits.recheck(self.ctx, "x")

    def assert_held(self, n=5):
        self.assertEqual(self.item(n)["state"], "waiting")
        self.assertEqual(self.wait_record(n)["cause"], "ci_billing")
        self.assertEqual((self.item(n)["attempts"], self.item(n)["esc_fails"]), (0, 0))
        self.assertIsNone(self.led.lease("x", n))
        self.start.assert_not_called()
        self.assertEqual(self.gh.issues, [])

    # -- recognising it ---------------------------------------------------------

    def test_only_the_full_signature_is_a_billing_stop(self):
        url = check()["detailsUrl"]
        self.assertTrue(ship.is_billing_stop(self.gh, url))
        for change in ({"runner_id": 3}, {"steps": [{"name": "Set up job"}]},
                       {"conclusion": "success"}, {"conclusion": "cancelled"}):
            with self.subTest(change=change):
                self.gh.jobs[7] = {**REFUSED, **change}
                self.assertFalse(ship.is_billing_stop(self.gh, url))
        self.gh.jobs[7] = {**REFUSED, "runner_id": None}
        self.assertTrue(ship.is_billing_stop(self.gh, url))
        for notes in ([], [{"message": None}],
                      [{"message": "The runner has received a shutdown signal."}]):
            with self.subTest(notes=notes):
                self.gh.notes[7] = notes
                self.assertFalse(ship.is_billing_stop(self.gh, url))
        self.assertFalse(ship.is_billing_stop(self.gh, "https://ci.example.com/1"))
        self.assertFalse(ship.is_billing_stop(self.gh, None))

    def test_github_lookups_use_the_rest_endpoints(self):
        client = gh_module.GH("x/y")
        with mock.patch.object(client, "_gh", side_effect=[
                json.dumps(REFUSED), json.dumps([{"message": NOTE}]), '{"private": false}',
                "{}"]) as call:
            self.assertTrue(ship.is_billing_stop(client, check()["detailsUrl"]))
            self.assertIs(client.repo_is_private(), False)
            self.assertIsNone(client.repo_is_private())
        self.assertEqual([c.args[-1] for c in call.call_args_list][:3], [
            "repos/x/y/actions/jobs/7", "repos/x/y/check-runs/7/annotations?per_page=100",
            "repos/x/y"])

    def test_a_run_is_judged_by_the_complete_list_of_its_jobs(self):
        client = gh_module.GH("x/y")
        run = {"id": 42, "run_attempt": 2, "conclusion": "failure"}
        jobs = [{"id": 7, "name": "verify", **REFUSED}]
        with mock.patch.object(client, "_gh", side_effect=[
                json.dumps({"total_count": 1, "jobs": jobs}), json.dumps(REFUSED),
                json.dumps([{"message": NOTE}]),
                json.dumps({"total_count": 101, "jobs": jobs})]) as call:
            self.assertTrue(ci_failures.billing_stop_run(client, run))
            self.assertFalse(ci_failures.billing_stop_run(client, run))
        self.assertEqual(call.call_args_list[0].args[-1],
                         "repos/x/y/actions/runs/42/attempts/2/jobs?per_page=100")

    # -- holding ----------------------------------------------------------------

    def test_blocked_pr_waits_without_charge_fix_run_rerun_or_issue(self):
        self.gh.ci_retry_runs = mock.Mock(return_value=[{"id": 42, "attempt": 1}])
        self.ship()
        self.ship()
        self.assert_held()
        self.assertIn("not a code failure", self.wait_record()["reason"])
        self.assertEqual(self.wait_record()["wake"]["run_ids"], [42])
        self.assertEqual(self.gh.reruns, [])
        self.assertFalse(hasattr(self.gh, "rerun_jobs"))
        self.ping.assert_called_once()
        self.assertIn("allowance used up", self.ping.call_args.args[0])
        self.assertIs(self.ping.call_args.kwargs["card"], False)

    def test_several_prs_and_a_blocked_base_file_no_repo_wide_issue_and_ping_once(self):
        self.add(6, 89)
        self.gh.base = [check(44, 9)]
        self.ship()
        self.assert_held(5)
        self.assert_held(6)
        self.assertIsNone(self.led.get_kv("ci_blocker:x"))
        self.ping.assert_called_once()

    def test_matrix_siblings_cancelled_alongside_do_not_make_it_real(self):
        self.gh.rollups[88].append(check(42, 11, "verify (2)", "CANCELLED"))
        self.ship()
        self.assert_held()

    def assert_held_then_rerun_in_january(self, prs):
        self.ship()
        for n in prs:
            self.assert_held(n)
        self.assertIsNone(self.led.get_kv("ci_blocker:x"))
        self.ping.assert_called_once()
        self.recheck_at(datetime(2027, 1, 1, 6, 0, tzinfo=timezone.utc))
        self.assertEqual(self.gh.reruns, list(prs.values()))

    def test_sibling_cancelled_on_a_blocked_base_is_no_repo_wide_failure(self):
        self.gh.base = matrix(44, 9, 19)
        self.gh.rollups[88] = [check(42, 7, "verify (1)")]
        self.assert_held_then_rerun_in_january({5: 42})

    def test_sibling_cancelled_on_two_blocked_prs_is_no_repo_wide_failure(self):
        self.add(6, 89)
        self.gh.rollups = {88: matrix(42, 7, 17), 89: matrix(43, 8, 18)}
        self.assert_held_then_rerun_in_january({5: 42, 6: 43})

    def test_real_base_failure_beside_a_blocked_check_still_files_the_repo_wide_issue(self):
        self.gh.jobs[20] = STEP_FAILED
        self.gh.base = [check(45, 20, "lint"), check(44, 9, "verify (1)")]
        self.ship()
        self.assertEqual(self.gh.issues, ["Repo-wide CI failure: lint is red"])

    def test_optional_blocked_check_does_not_hold(self):
        self.gh.required_checks = {"lint"}
        self.gh.rollups[88].append(check(45, 12, "lint", "SUCCESS"))
        with mock.patch.object(ship, "_review_gate") as gate:
            self.ship()
        gate.assert_called_once()

    # -- a job that really ran ----------------------------------------------------

    def test_real_step_failure_is_handled_as_before(self):
        self.gh.jobs[7] = STEP_FAILED
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
        red.assert_called_once()
        self.assertEqual(self.item()["state"], "verifying")

    def test_real_failure_beside_a_blocked_check_is_handled_as_before(self):
        self.gh.jobs[8] = STEP_FAILED
        self.gh.rollups[88].append(check(43, 8, "lint"))
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
        red.assert_called_once()

    def test_mixed_failures_do_not_fetch_the_missing_billing_log_or_rerun_it(self):
        self.gh.jobs[8] = STEP_FAILED
        self.gh.rollups[88].append(check(43, 8, "lint"))
        self.gh.ci_retry_runs = mock.Mock(return_value=[
            {"id": 42, "attempt": 1}, {"id": 43, "attempt": 1}])
        self.gh.failed_job_logs = mock.Mock(side_effect=gh_module.GHError("log not found"))
        self.gh.rerun_failed_jobs = mock.Mock()
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
            self.ship()
        self.assertEqual(red.call_count, 2)
        self.gh.failed_job_logs.assert_not_called()
        self.gh.rerun_failed_jobs.assert_not_called()
        self.assertEqual(self.item()["state"], "verifying")

    def test_mixed_failures_with_no_retry_candidates_reach_real_failure(self):
        self.gh.jobs[8] = STEP_FAILED
        self.gh.rollups[88] = [check(43, 8, "lint"), check()]
        self.gh.ci_retry_runs = mock.Mock(return_value=[])
        self.gh.failed_job_logs = mock.Mock(side_effect=gh_module.GHError("log not found"))
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
            self.ship()
        self.assertEqual(red.call_count, 2)
        self.gh.failed_job_logs.assert_not_called()

    def test_real_shared_failure_still_files_the_repo_wide_issue(self):
        self.add(6, 89)
        self.gh.jobs.update({7: STEP_FAILED, 8: STEP_FAILED})
        self.ship()
        self.assertEqual(self.gh.issues, ["Repo-wide CI failure: verify is red"])

    def test_blocked_base_does_not_make_a_real_pr_failure_repo_wide(self):
        self.gh.jobs[7] = STEP_FAILED
        self.gh.base = [check(44, 9)]
        self.assertFalse(ship.repo_wide_red(self.ctx, "x", self.gh.pr_view(88)))
        # Nor does a base job that was cancelled alongside the blocked one.
        self.gh.rollups[88] = [check(42, 7, "verify (2)")]
        self.gh.base = matrix(44, 9, 19)
        self.assertFalse(ship.repo_wide_red(self.ctx, "x", self.gh.pr_view(88)))
        self.gh.jobs[9] = STEP_FAILED
        self.assertTrue(ship.repo_wide_red(self.ctx, "x", self.gh.pr_view(88)))

    def test_lookup_trouble_waits_a_tick_but_a_refused_lookup_is_an_ordinary_red(self):
        self.gh.job_error = gh_module.GHError("gh api: HTTP 502")
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
            red.assert_not_called()
            self.assertEqual(self.item()["state"], "verifying")
            self.gh.job_error = gh_module.GHError("gh api: HTTP 403")
            self.ship()
            red.assert_called_once()

    def test_rate_limited_lookup_is_not_an_ordinary_red(self):
        self.gh.job_error = gh_module.GHError("gh api: API rate limit exceeded (HTTP 403)")
        with mock.patch.object(ship, "_red_ci") as red:
            self.ship()
        red.assert_not_called()
        self.assertEqual(self.item()["state"], "verifying")

    # -- waiting and recovery -----------------------------------------------------

    def test_rechecks_are_at_least_six_hours_apart_and_never_ask_per_pr(self):
        self.ship()
        with mock.patch.object(self.gh, "pr_view", wraps=self.gh.pr_view) as view:
            self.recheck(hours=5, minutes=59)
            view.assert_not_called()
            self.recheck(minutes=1)
            self.assertEqual(view.call_count, 1)
            self.recheck(hours=5, minutes=59)
            self.assertEqual(view.call_count, 1)
        self.recheck(hours=self.ctx.policy("x")["wait_escalate_hours"] + 1)
        self.assert_held()
        self.assertEqual(self.gh.reruns, [])
        self.ping.assert_called_once()

    def test_monthly_reset_reruns_once_and_the_pr_carries_on(self):
        self.gh.rollups[88] = [check(conclusion="")]
        self.ship()                             # CI was seen pending before the refusal
        self.gh.rollups[88] = [check()]
        self.ship()
        self.recheck_at(datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc))
        self.assert_held()
        self.recheck_at(datetime(2027, 1, 1, 6, 0, tzinfo=timezone.utc))
        self.assertEqual(self.gh.reruns, [42])
        self.assertEqual(self.item()["state"], "verifying")
        self.assertTrue(self.led.get_kv("ci-billing:x"))
        self.ship()     # GitHub still shows the old refusal
        self.assertEqual((self.item()["state"], self.gh.reruns), ("verifying", [42]))
        self.gh.rollups[88] = [check(conclusion="SUCCESS", at="2027-01-01T06:01:00Z")]
        with mock.patch.object(ship, "_review_gate") as gate:
            self.ship()
        gate.assert_called_once()
        self.assertFalse(self.led.get_kv("ci-billing:x"))
        self.ping.assert_called_once()

    def test_the_wait_does_not_count_as_slow_ci(self):
        self.gh.rollups[88] = [check(conclusion="")]
        self.ship()                             # CI was seen pending before the refusal
        self.gh.rollups[88] = [check()]
        self.ship()
        self.assert_held()
        self.recheck_at(datetime(2027, 1, 1, 6, 0, tzinfo=timezone.utc))
        self.gh.rollups[88] = [check(conclusion="")]
        self.ship()
        self.assertEqual(self.item()["state"], "verifying")

    def test_refused_again_after_the_reset_is_a_new_spell_without_a_rerun_loop(self):
        self.ship()
        self.recheck_at(datetime(2027, 1, 1, 6, 0, tzinfo=timezone.utc))
        self.gh.rollups[88] = [check(at="2027-01-01T06:01:00Z")]
        self.now += timedelta(minutes=10)
        self.ship()
        self.assert_held()
        self.assertEqual(self.ping.call_count, 2)
        for _ in range(10):
            self.recheck(hours=7)
        self.assertEqual(self.gh.reruns, [42])
        self.recheck_at(datetime(2027, 2, 1, 0, 1, tzinfo=timezone.utc))
        self.assertEqual(self.gh.reruns, [42, 42])

    def test_public_repo_reruns_once_even_if_refused_again(self):
        self.add(6, 89)
        self.ship()
        self.gh.private = False
        self.recheck(hours=6)
        self.assertEqual(self.gh.reruns, [42, 43])
        self.now += timedelta(minutes=10)
        self.ship()
        self.assert_held(5)
        self.assert_held(6)
        self.assertEqual(self.ping.call_count, 1)
        for _ in range(5):
            self.recheck(hours=7)
        self.assertEqual(self.gh.reruns, [42, 43])

    def second_spell(self, **passed):
        """PR 88 is refused on 23 December and gets green CI; PR 89 is refused on the 28th."""
        self.ship()
        self.assert_held()
        self.gh.heads[88] = "def456"
        self.gh.rollups[88] = [check(46, 13, **{
            "conclusion": "SUCCESS", "at": "2026-12-23T13:10:00Z",
            "started": "2026-12-23T13:00:00Z", **passed})]
        self.recheck(hours=6)
        with mock.patch.object(ship, "_review_gate"), mock.patch.object(ship, "_shipped"):
            self.ship()
        self.led.set_state("x", 5, "done", "test")
        self.now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        self.add(6, 89)
        self.gh.rollups[89] = [check(43, 8, at="2026-12-28T11:59:00Z")]
        self.ship()
        self.assert_held(6)

    def test_second_spell_in_a_month_pings_again_after_green_ci(self):
        self.second_spell()
        self.assertEqual(self.ping.call_count, 2)
        self.assertEqual(json.loads(self.led.get_kv("ci-billing:x"))["since"],
                         "2026-12-28T12:00:00+00:00")

    def test_second_spell_pings_again_when_the_green_pr_was_merged_by_hand(self):
        self.ship()
        self.gh.rollups[88] = [check(46, 13, conclusion="SUCCESS", at="2026-12-23T13:10:00Z")]
        self.gh.heads[88], self.gh.view_state = "def456", "MERGED"
        self.recheck(hours=6)
        with mock.patch.object(ship, "_shipped") as shipped:
            self.ship()
        shipped.assert_called_once()
        self.assertFalse(self.led.get_kv("ci-billing:x"))

    def test_green_ci_that_does_not_prove_actions_runs_again_keeps_the_spell(self):
        cases = {
            "already running when the allowance ran out": {"started": "2026-12-23T11:58:00Z"},
            "skipped, so it never needed a runner": {"conclusion": "SKIPPED"},
        }
        for name, passed in cases.items():
            with self.subTest(name):
                self.gh.__init__()
                self.ping.reset_mock()
                self.now = NOW
                self.led.set_kv("ci-billing:x", None)
                self.led.set_state("x", 5, "verifying", "test")
                self.second_spell(**passed)
                self.ping.assert_called_once()

    def test_another_ci_provider_going_green_keeps_the_spell(self):
        self.ship()
        spell = self.led.get_kv("ci-billing:x")
        ship.end_billing_spell(self.led, "x", {"statusCheckRollup": [
            {"context": "preview", "state": "SUCCESS", "targetUrl": "https://ci.example.com/1"},
            {**check(conclusion="SUCCESS", at="2026-12-24T11:00:00Z"),
             "detailsUrl": "https://ci.example.com/2"}]})
        self.assertEqual(self.led.get_kv("ci-billing:x"), spell)

    def test_refusal_from_before_the_reset_is_retried_without_a_ping(self):
        self.now = datetime(2027, 1, 1, 0, 5, tzinfo=timezone.utc)
        self.ship()
        self.assert_held()
        self.ping.assert_not_called()
        self.recheck(hours=6)
        self.assertEqual(self.gh.reruns, [42])

    def test_wakes_when_ci_or_the_pr_moved_on(self):
        def merged(gh): gh.view_state = "MERGED"
        def pushed(gh): gh.heads[88] = "def456"
        def running(gh): gh.rollups[88] = [check(conclusion="")]
        def passed(gh): gh.rollups[88] = [check(conclusion="SUCCESS")]
        def failed(gh): gh.jobs[7] = STEP_FAILED
        for change, spell_over in ((merged, False), (pushed, False), (running, False),
                                   (passed, True), (failed, True)):
            with self.subTest(change=change.__name__):
                self.gh.__init__()
                self.led.set_state("x", 5, "verifying", "test")
                self.led.set_kv("ci-billing:x", None)
                self.ship()
                self.assert_held()
                change(self.gh)
                self.recheck(hours=6)
                self.assertEqual(self.item()["state"], "verifying")
                self.assertEqual(not self.led.get_kv("ci-billing:x"), spell_over)
                self.assertEqual(self.gh.reruns, [])

    def test_lost_rerun_answers_are_retried_a_bounded_number_of_times(self):
        self.ship()
        self.gh.rerun_error = gh_module.GHError("response lost")
        self.recheck_at(datetime(2027, 1, 1, 6, 0, tzinfo=timezone.utc))
        self.assert_held()
        for _ in range(6):
            self.recheck(hours=7)
        self.assertEqual(self.gh.reruns, [42] * waits.BILLING_RERUN_TRIES)
        self.assert_held()

    def test_rate_limited_rerun_spends_no_try_and_is_no_refusal(self):
        self.ship()
        self.now = datetime(2027, 1, 1, 6, 0, tzinfo=timezone.utc)
        for error in (gh_module.GHError("API rate limit exceeded (HTTP 403)"),
                      gh_module.GHRateLimit(1)) * waits.BILLING_RERUN_TRIES:
            self.gh.rerun_error = error
            self.recheck(hours=7)
            self.assert_held()
        self.ping.assert_called_once()      # the allowance, not a refused rerun
        self.gh.rerun_error = None
        self.recheck(hours=7)
        self.assertEqual(self.item()["state"], "verifying")

    def test_refused_rerun_tells_the_owner_once(self):
        self.add(6, 89)
        self.ship()
        self.gh.rerun_error = gh_module.GHError("HTTP 403: run is over a month old")
        self.recheck_at(datetime(2027, 1, 23, 13, 0, tzinfo=timezone.utc))
        self.recheck(hours=7)
        self.assertEqual(self.gh.reruns, [42, 43])
        self.assertIn("Re-run it on GitHub or push", self.wait_record()["reason"])
        self.assertEqual([c.args[0] for c in self.ping.call_args_list],
                         ["Actions allowance used up — x", "CI rerun refused — x"])
        text = self.ping.call_args.args[1]
        self.assertIn("PR #88", text)
        self.assertIn("PR #89", text)

    def test_refused_rerun_ping_leaves_out_prs_that_do_not_need_the_owner(self):
        self.add(6, 89)
        self.ship()
        self.led.set_state("x", 6, "done", "test")
        self.gh.rerun_error = gh_module.GHError("HTTP 403: run is over a month old")
        self.recheck_at(datetime(2027, 1, 23, 13, 0, tzinfo=timezone.utc))
        text = self.ping.call_args.args[1]
        self.assertIn("PR #88", text)
        self.assertNotIn("89", text)


if __name__ == "__main__":
    unittest.main()
