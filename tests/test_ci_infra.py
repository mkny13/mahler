"""Registry rate limits are transient CI infrastructure (mahler#2108)."""

import json
import unittest
from datetime import timedelta
from unittest import mock

try:
    from . import test_ship as ts
except ImportError:
    import test_ship as ts

import tests
from mahler import ci_infra, scheduler, ship

MAVEN_429 = ("test\tbuild\t> Could not resolve com.x:y:1.0.\n"
             "Could not GET 'https://repo.maven.apache.org/maven2/a/b.pom'. "
             "Received status code 429 from server: Too Many Requests\n")
COMPILE = "e: Foo.kt: (12, 5): Unresolved reference: bar\nFAILED compileKotlin\n"


class ClassifyTests(unittest.TestCase):
    def test_infra_samples(self):
        samples = [
            MAVEN_429,
            "Could not GET 'https://repo.maven.apache.org/maven2/x.pom'. Connection reset",
            "Could not resolve https://dl.google.com/dl/android/maven2/x.pom",
            "Could not GET 'https://plugins.gradle.org/m2/x.pom'.",
            "Could not GET 'https://repo1.maven.org/maven2/x.pom'.",
            "npm ERR! network request to https://registry.npmjs.org/foo failed, reason: ETIMEDOUT",
            "npm ERR! ECONNRESET https://registry.npmjs.org/foo",
            "pip._vendor.urllib3.exceptions.ReadTimeoutError: HTTPSConnectionPool",
            "GET https://repo.maven.apache.org/x returned 503 Service Unavailable",
        ]
        for text in samples:
            self.assertIsNotNone(ci_infra.classify(text), text)

    def test_non_infra(self):
        for text in (COMPILE, "FAILED FooTest > bar()\norg.junit.AssertionError: expected 1",
                     "HTTP 429 from our own API in test fixture", "", None):
            self.assertIsNone(ci_infra.classify(text), text)

    def test_application_api_429_is_not_registry_infra(self):
        text = ("POST https://api.example.com failed: Received status code 429 "
                "from server: Too Many Requests")
        self.assertIsNone(ci_infra.classify(text))


class InfraRerunTests(unittest.TestCase):
    setUp = ts.ShipTests.setUp
    item = ts.ShipTests.item
    patch_start = ts.ShipTests.patch_start
    fresh_usage = ts.ShipTests.fresh_usage

    def arm(self, logs):
        self.led.upsert_item("x", 5, pr=88)
        self.gh.rollup = [
            {"name": "test", "conclusion": "FAILURE",
             "detailsUrl": f"https://github.com/o/r/actions/runs/{i}/job/{i}0"}
            for i in logs
        ]
        self.gh.ci_retry_runs = mock.Mock(
            return_value=[{"id": i, "attempt": 1} for i in logs])
        self.gh.failed_job_logs = mock.Mock(side_effect=lambda i: logs[i])
        self.gh.rerun_failed_jobs = mock.Mock()
        self.run_states = {
            i: {"head_sha": "abc123", "run_attempt": 1,
                "status": "completed", "conclusion": "failure"}
            for i in logs
        }
        self.gh.actions_run = mock.Mock(side_effect=lambda i: dict(self.run_states[i]))
        self.now = ts.NOW
        self.led.now = lambda: self.now
        # spend the one free ci-rerun so the infra path is next
        self.led.set_kv("ci-rerun:x#5:88:abc123", json.dumps({"done": True}))
        return self.patch_start()

    def ship(self):
        self.fresh_usage()
        return ts.ShipTests.ship(self)

    def events(self):
        return [r for r in self.led.con.execute(
            "SELECT detail FROM events WHERE kind='ci_infra_rerun'")]

    def assert_free_pending(self, start):
        it = self.item()
        self.assertEqual((it["attempts"], it["esc_tier"], it["esc_fails"]), (0, 0, 0))
        self.assertEqual(it["state"], "verifying")
        start.assert_not_called()

    def test_backoff_then_free_rerun(self):
        start = self.arm({10: MAVEN_429})
        self.ship()
        self.gh.rerun_failed_jobs.assert_not_called()
        self.now += timedelta(minutes=9)
        self.ship()
        self.gh.rerun_failed_jobs.assert_not_called()
        self.now += timedelta(minutes=2)
        self.ship()
        self.gh.rerun_failed_jobs.assert_called_once_with(10)
        it = self.item()
        self.assertEqual((it["attempts"], it["esc_tier"], it["esc_fails"]), (0, 0, 0))
        start.assert_not_called()
        events = self.events()
        self.assertEqual(len(events), 1)
        self.assertIn("registry-429", events[0][0])

    def _backoff_with_broken_lookup(self, **kw):
        start = self.arm({10: MAVEN_429})
        self.ship()
        self.gh.ci_retry_runs = mock.Mock(**kw)
        self.now += timedelta(minutes=2)
        self.ship()
        return start

    def test_backoff_survives_run_lookup_error(self):
        start = self._backoff_with_broken_lookup(
            side_effect=ts.gh_module.GHError("boom"))
        self.gh.rerun_failed_jobs.assert_not_called()
        self.assert_free_pending(start)

    def test_backoff_survives_empty_run_lookup(self):
        start = self._backoff_with_broken_lookup(return_value=[])
        self.gh.rerun_failed_jobs.assert_not_called()
        self.assert_free_pending(start)

    def test_real_failure_is_charged(self):
        start = self.arm({10: COMPILE})
        self.ship()
        self.gh.rerun_failed_jobs.assert_not_called()
        start.assert_called_once()
        self.assertEqual(self.item()["attempts"], 1)

    def test_optional_failure_does_not_block_required_infra_rerun(self):
        start = self.arm({10: MAVEN_429, 11: COMPILE})
        self.gh.required_checks = {"test"}
        self.gh.rollup = [
            {"name": "test", "conclusion": "FAILURE",
             "detailsUrl": "https://github.com/o/r/actions/runs/10/job/100"},
            {"name": "optional-lint", "conclusion": "FAILURE",
             "detailsUrl": "https://github.com/o/r/actions/runs/11/job/110"},
        ]
        self.ship()
        self.gh.rerun_failed_jobs.assert_not_called()
        self.now += timedelta(minutes=9)
        self.ship()
        self.gh.rerun_failed_jobs.assert_not_called()
        self.now += timedelta(minutes=1)
        self.ship()
        self.gh.rerun_failed_jobs.assert_called_once_with(10)
        self.assertEqual({call.args[0] for call in self.gh.failed_job_logs.call_args_list}, {10})
        it = self.item()
        self.assertEqual((it["attempts"], it["esc_tier"], it["esc_fails"]), (0, 0, 0))
        start.assert_not_called()
        self.assertEqual(len(self.events()), 1)

    def test_required_failure_without_selected_run_is_charged(self):
        start = self.arm({10: MAVEN_429})
        self.gh.required_checks = {"test", "lint"}
        self.gh.rollup = [
            {"name": "test", "conclusion": "FAILURE",
             "detailsUrl": "https://github.com/o/r/actions/runs/10/job/100"},
            {"name": "lint", "conclusion": "FAILURE",
             "detailsUrl": "https://github.com/o/r/actions/runs/11/job/110"},
        ]
        self.ship()
        self.gh.rerun_failed_jobs.assert_not_called()
        start.assert_called_once()
        self.assertEqual(self.item()["attempts"], 1)

    def test_mixed_failure_is_not_transient(self):
        start = self.arm({10: MAVEN_429, 11: COMPILE})
        self.now += timedelta(minutes=30)
        self.ship()
        self.gh.rerun_failed_jobs.assert_not_called()
        start.assert_called_once()
        self.assertEqual(self.item()["attempts"], 1)

    def test_bounded_then_charged(self):
        start = self.arm({10: MAVEN_429})
        self.ship()              # first sighting starts the backoff
        for attempt in range(2, ci_infra.INFRA_MAX_RERUNS + 2):
            self.now += timedelta(minutes=11)
            self.ship()
            self.assertEqual(self.gh.rerun_failed_jobs.call_count, attempt - 1)
            self.run_states[10].update(run_attempt=attempt, status="completed",
                                       conclusion="failure")
        self.ship()              # only terminal exhaustion enters the charged path
        self.assertEqual(self.gh.rerun_failed_jobs.call_count, ci_infra.INFRA_MAX_RERUNS)
        self.assertEqual(len(self.events()), ci_infra.INFRA_MAX_RERUNS)
        start.assert_called_once()
        self.assertEqual(self.item()["attempts"], 1)

    def test_third_round_queued_and_running_precedes_cap_and_empty_selection(self):
        start = self.arm({10: MAVEN_429})
        self.ship()
        for attempt in range(2, ci_infra.INFRA_MAX_RERUNS + 2):
            self.now += timedelta(minutes=10)
            self.ship()
            self.run_states[10].update(run_attempt=attempt, status="completed",
                                       conclusion="failure")
        self.gh.ci_retry_runs.return_value = []
        self.run_states[10].update(status="queued", conclusion=None)
        self.ship()
        self.assert_free_pending(start)
        self.run_states[10]["status"] = "in_progress"
        self.ship()
        self.assert_free_pending(start)
        self.assertEqual(self.gh.rerun_failed_jobs.call_count, ci_infra.INFRA_MAX_RERUNS)
        self.assertEqual(len(self.events()), ci_infra.INFRA_MAX_RERUNS)

    def test_pending_rerun_precedes_empty_selection_and_stale_red(self):
        start = self.arm({10: MAVEN_429})
        self.ship()
        self.now += timedelta(minutes=10)
        self.ship()
        self.gh.ci_retry_runs.return_value = []

        self.ship()  # the new attempt is not visible yet
        self.assert_free_pending(start)
        self.run_states[10].update(run_attempt=2, status="queued", conclusion=None)
        self.ship()
        self.assert_free_pending(start)
        self.run_states[10]["status"] = "in_progress"
        self.ship()
        self.assert_free_pending(start)
        self.assertEqual(self.gh.rerun_failed_jobs.call_count, 1)

    def test_successful_rerun_waits_for_stale_matching_red_rollup(self):
        start = self.arm({10: MAVEN_429})
        self.ship()
        self.now += timedelta(minutes=10)
        self.ship()
        self.gh.ci_retry_runs.return_value = []
        self.run_states[10].update(run_attempt=2, status="completed", conclusion="success")

        self.ship()
        self.assert_free_pending(start)
        self.gh.rollup = [{"name": "test", "conclusion": "SUCCESS",
                           "detailsUrl": "https://github.com/o/r/actions/runs/10/job/100"}]
        with mock.patch.object(ship, "_review_gate") as gate:
            self.ship()
        gate.assert_called_once()
        start.assert_not_called()
        self.assertEqual(self.item()["attempts"], 0)

    def test_terminal_infra_failure_starts_next_round_only_after_reconciliation(self):
        start = self.arm({10: MAVEN_429})
        self.ship()
        self.now += timedelta(minutes=10)
        self.ship()
        self.gh.ci_retry_runs.return_value = []
        self.run_states[10].update(run_attempt=2, status="completed", conclusion="failure")

        self.ship()  # terminal result is reconciled, but round two still has its backoff
        self.assertEqual(self.gh.rerun_failed_jobs.call_count, 1)
        self.now += timedelta(minutes=10)
        self.ship()
        self.assertEqual(self.gh.rerun_failed_jobs.call_count, 2)
        self.assertEqual(len(self.events()), 2)
        self.assert_free_pending(start)

    def test_repeated_429_ignores_superseded_red_execution(self):
        log = ("Could not GET 'https://repo.maven.apache.org/maven2/a/b.pom'.\n"
               "Received status code 429 from server: Too Many Requests\n")
        start = self.arm({10: log})
        self.gh.required_checks = {"test"}
        self.ship()
        self.now += timedelta(minutes=10)
        self.ship()
        self.run_states[10].update(run_attempt=2, status="completed", conclusion="failure")

        def check(run_id, attempt, created):
            return {
                "name": "test", "conclusion": "FAILURE",
                "detailsUrl": f"https://github.com/o/r/actions/runs/{run_id}/job/{run_id}0",
                "_mahler_execution": {
                    "provider": "github.com", "repository": "o/r",
                    "workflow_id": 1, "head_sha": "abc123", "run_id": run_id,
                    "run_attempt": attempt, "created_at": created,
                },
            }

        self.gh.rollup = [
            check(9, 1, "2026-09-12T10:00:00Z"),
            check(10, 2, "2026-09-12T11:00:00Z"),
        ]
        self.ship()
        self.assert_free_pending(start)
        self.now += timedelta(minutes=10)
        self.ship()
        self.assertEqual(self.gh.rerun_failed_jobs.call_args_list,
                         [mock.call(10), mock.call(10)])
        details = [json.loads(event[0]) for event in self.events()]
        self.assertEqual([event["count"] for event in details], [1, 2])
        self.assertEqual([event["pattern"] for event in details],
                         ["gradle-could-not-get", "gradle-could-not-get"])
        self.assert_free_pending(start)

    def test_new_unmapped_red_after_infra_rerun_is_charged(self):
        start = self.arm({10: MAVEN_429})
        self.gh.required_checks = {"test", "lint"}
        self.gh.rollup.append({"name": "lint", "conclusion": "SUCCESS"})
        self.ship()
        self.now += timedelta(minutes=10)
        self.ship()
        self.run_states[10].update(run_attempt=2, status="completed", conclusion="failure")
        self.gh.rollup[1]["conclusion"] = "FAILURE"
        self.ship()
        self.gh.rerun_failed_jobs.assert_called_once_with(10)
        start.assert_called_once()
        self.assertEqual(self.item()["attempts"], 1)

    def test_terminal_real_failure_after_infra_rerun_is_charged(self):
        start = self.arm({10: MAVEN_429})
        self.ship()
        self.now += timedelta(minutes=10)
        self.ship()
        self.gh.ci_retry_runs.return_value = []
        self.run_states[10].update(run_attempt=2, status="completed", conclusion="failure")
        self.gh.failed_job_logs.side_effect = lambda i: COMPILE

        self.ship()
        self.assertEqual(self.gh.rerun_failed_jobs.call_count, 1)
        start.assert_called_once()
        self.assertEqual(self.item()["attempts"], 1)

    def test_unadvanced_attempt_waits_for_grace_then_charges_without_repost(self):
        start = self.arm({10: MAVEN_429})
        self.ship()
        self.now += timedelta(minutes=10)
        self.ship()
        self.gh.ci_retry_runs.return_value = []

        self.now += timedelta(minutes=4)
        self.ship()
        self.assert_free_pending(start)
        self.now += timedelta(minutes=2)
        self.ship()
        start.assert_called_once()
        self.assertEqual(self.item()["attempts"], 1)
        self.assertEqual(self.gh.rerun_failed_jobs.call_count, 1)

    def test_running_rerun_uses_ci_timeout_backstop_without_charging(self):
        start = self.arm({10: MAVEN_429})
        self.cfg["projects"]["x"]["verify_timeout_minutes"] = 15
        self.ship()
        self.now += timedelta(minutes=10)
        self.ship()
        self.gh.ci_retry_runs.return_value = []
        self.run_states[10].update(run_attempt=2, status="in_progress", conclusion=None)

        self.now += timedelta(minutes=6)
        self.ship()
        self.assertEqual(self.item()["state"], "waiting")
        wait = json.loads(self.led.get_kv("wait:x#5"))
        self.assertEqual(wait["cause"], "ci_stalled")
        self.assertEqual((self.item()["attempts"], self.item()["esc_tier"],
                          self.item()["esc_fails"]), (0, 0, 0))
        start.assert_not_called()

    def test_uncertain_post_is_reconciled_after_restart_without_duplicate(self):
        start = self.arm({10: MAVEN_429})
        self.ship()
        self.now += timedelta(minutes=10)
        self.gh.rerun_failed_jobs.side_effect = ts.gh_module.GHError("response lost")
        self.ship()
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh.rerun_failed_jobs.side_effect = None
        self.gh.ci_retry_runs.return_value = []
        self.run_states[10].update(run_attempt=2, status="in_progress", conclusion=None)

        self.ship()
        self.assertEqual(self.gh.rerun_failed_jobs.call_count, 1)
        self.assert_free_pending(start)

    def test_partial_multi_run_submission_resumes_only_unrequested_runs(self):
        start = self.arm({10: MAVEN_429, 11: MAVEN_429, 12: MAVEN_429})
        self.ship()
        self.now += timedelta(minutes=10)
        self.gh.rerun_failed_jobs.side_effect = [None, ts.gh_module.GHError("response lost"), None]
        self.ship()
        self.assertEqual(self.gh.rerun_failed_jobs.call_args_list, [mock.call(10), mock.call(11)])
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh.ci_retry_runs.return_value = []
        self.run_states[10].update(run_attempt=2, status="in_progress", conclusion=None)

        self.ship()
        self.assertEqual(self.gh.rerun_failed_jobs.call_args_list,
                         [mock.call(10), mock.call(11), mock.call(12)])
        self.assert_free_pending(start)

    def test_legacy_pending_ids_are_reconciled_without_repost(self):
        start = self.arm({10: MAVEN_429})
        key = "ci-infra:x#5:88:abc123"
        self.led.set_kv(key, json.dumps({
            "count": 1,
            "next_at": ts.iso(self.now + timedelta(minutes=10)),
            "pending_run_ids": [10],
        }))
        self.gh.ci_retry_runs.return_value = []
        self.run_states[10].update(status="in_progress", conclusion=None)

        self.ship()
        self.gh.rerun_failed_jobs.assert_not_called()
        self.assert_free_pending(start)
