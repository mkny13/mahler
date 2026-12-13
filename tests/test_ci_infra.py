"""Registry rate limits are transient CI infrastructure (mahler#2108)."""

import json
import unittest
from datetime import timedelta
from unittest import mock

try:
    from . import test_ship as ts
except ImportError:
    import test_ship as ts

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
        self.gh.rollup = [{"name": "test", "conclusion": "FAILURE"}]
        self.gh.ci_retry_runs = mock.Mock(
            return_value=[{"id": i, "attempt": 1} for i in logs])
        self.gh.failed_job_logs = mock.Mock(side_effect=lambda i: logs[i])
        self.gh.rerun_failed_jobs = mock.Mock()
        self.gh.actions_run = mock.Mock(return_value={})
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
        for _ in range(ci_infra.INFRA_MAX_RERUNS + 1):
            self.ship()          # first sighting / waits
            self.now += timedelta(minutes=11)
            self.ship()
        self.assertEqual(self.gh.rerun_failed_jobs.call_count, ci_infra.INFRA_MAX_RERUNS)
        start.assert_called_once()
        self.assertEqual(self.item()["attempts"], 1)
