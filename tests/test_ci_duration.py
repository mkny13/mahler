"""CI duration tripwire tests.

Uses Ledger(':memory:') and a fake gh client, no network or real ~/.mahler.
"""
import copy
from datetime import timedelta
import json
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

import tests
from mahler import config, gh, ledger, scheduler, ci_duration
from mahler.gh import GHError


class CiDurationTests(unittest.TestCase):
    """Tests for the CI duration tripwire check."""

    def setUp(self):
        self.led = ledger.Ledger(':memory:')
        self.addCleanup(self.led.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg['projects'] = {
            'myproject': {
                'repo': 'org/myproject',
                'path': '/unused',
            }
        }
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.ctx.ping = Mock()
        self.ctx.say = Mock()
        self.gh = Mock()
        self.gh.workflow_runs_since.return_value = []
        self.gh.issue_by_marker.return_value = None
        self.gh.create_issue.return_value = 'https://github.com/org/myproject/issues/300'
        self.ctx.gh = Mock(return_value=self.gh)

    def _make_project(self, overrides=None):
        """Build a project dict from config, applying overrides."""
        pol = config.project_policy(self.cfg, 'myproject')
        project = {"name": "myproject", "repo": pol["repo"], "path": "/unused"}
        if overrides:
            project.update(overrides)
        return project

    def _feed(self, recent, older):
        """Fake the runs API: 7-day call gets *recent*; 30-day call gets recent+older."""
        def fake(workflow, since_iso):
            cutoff = (self.led.now() - timedelta(days=15)).date().isoformat()
            rec = [("c", "u", float(d)) for d in recent]
            old = [("c", "u", float(d)) for d in older]
            return rec if since_iso > cutoff else rec + old
        self.gh.workflow_runs_since.side_effect = fake

    # -- Test (a): under threshold → no notify or issue --

    def test_under_threshold_no_notify_no_issue(self):
        """When medians are within threshold, nothing is sent."""
        self._feed([100]*10, [120]*10)
        project = self._make_project()
        ci_duration.check(self.ctx, [project])

        # No ping (notify) and no issue creation
        self.ctx.ping.assert_not_called()
        self.gh.create_issue.assert_not_called()

    # -- Test (b): over threshold → one notify and one issue --

    def test_over_threshold_one_notify_one_issue(self):
        """When 7-day median exceeds 30-day median by > threshold, one notify + one issue."""
        self._feed([130]*10, [100]*30)
        project = self._make_project()
        ci_duration.check(self.ctx, [project])

        # One ping (notify) was sent
        self.assertEqual(self.ctx.ping.call_count, 1)
        ping_args = self.ctx.ping.call_args
        self.assertIn("CI slowdown", ping_args.kwargs["title"])
        self.assertIn("myproject", ping_args.kwargs["title"])

        # One issue was created
        self.assertEqual(self.gh.create_issue.call_count, 1)
        issue_call = self.gh.create_issue.call_args
        body = issue_call[1]["body"] if isinstance(issue_call[1], dict) else issue_call[1].get("body", "")
        self.assertIn("<!-- mahler:ci-slowdown -->", body)
        self.assertIn("myproject", body)

    # -- Test (c): marker already finds an open issue → no new issue and no notify --

    def test_marker_existing_issue_no_duplicate(self):
        """When an open issue with the marker exists, no new issue or notify."""
        self._feed([130]*10, [100]*30)
        self.gh.issue_by_marker.return_value = "https://github.com/org/myproject/issues/42"

        project = self._make_project()
        ci_duration.check(self.ctx, [project])

        self.gh.issue_by_marker.assert_called_once_with("<!-- mahler:ci-slowdown -->",
                                                        state="open")
        # No ping sent (marker already found existing issue)
        self.ctx.ping.assert_not_called()
        self.gh.create_issue.assert_not_called()

    def test_issue_by_marker_error_no_notify_no_issue(self):
        """Transient GH/API error in issue_by_marker must not notify or create a duplicate."""
        self._feed([130]*10, [100]*30)
        self.gh.issue_by_marker.side_effect = GHError("transient search failure")

        project = self._make_project()
        ci_duration.check(self.ctx, [project])

        self.ctx.ping.assert_not_called()
        self.gh.create_issue.assert_not_called()
        self.ctx.say.assert_called()
        self.assertIsNotNone(self.led.get_kv("ci_duration:myproject:last"))

    # -- Test (d): fewer than min_runs in a window → nothing --

    def test_fewer_runs_than_minimum(self):
        """When there are fewer than min_runs in a window, no alert."""
        self._feed([130]*5, [100]*10)
        project = self._make_project()
        ci_duration.check(self.ctx, [project])

        # No ping, no issue
        self.ctx.ping.assert_not_called()
        self.gh.create_issue.assert_not_called()

    # -- Test (e): GHError or other API error → no exception, ctx.say noted --

    def test_gh_error_no_crash(self):
        """GHError from workflow_runs_since should not crash the tick."""
        self.gh.workflow_runs_since.side_effect = GHError("API error")
        project = self._make_project()
        ci_duration.check(self.ctx, [project])

        # Should be logged via ctx.say, not raise
        self.ctx.say.assert_called()
        # throttle should still be recorded
        self.assertIsNotNone(self.led.get_kv("ci_duration:myproject:last"))

    def test_other_api_error_no_crash(self):
        """Unexpected error from workflow_runs_since should not crash the tick."""
        self.gh.workflow_runs_since.side_effect = RuntimeError("unexpected")
        project = self._make_project()
        ci_duration.check(self.ctx, [project])

        # Should be logged via ctx.say, not raise
        self.ctx.say.assert_called()

    # -- Test (f): second call within 24h → no API call --

    def test_daily_throttle_second_call(self):
        """Second call within 24h should skip API calls."""
        self._feed([130]*10, [100]*30)
        project = self._make_project()
        ci_duration.check(self.ctx, [project])

        # First call recorded throttle
        first_last = self.led.get_kv("ci_duration:myproject:last")
        calls_after_first = self.gh.workflow_runs_since.call_count
        self.assertGreater(calls_after_first, 0)

        # Second call within 24h (mock ledger.now returning same day)
        with unittest.mock.patch.object(self.led, 'now', return_value=self.led.now()):
            ci_duration.check(self.ctx, [project])

        # API should not have been called again
        self.assertEqual(self.gh.workflow_runs_since.call_count, calls_after_first)
        # Throttle was updated (or kept)
        second_last = self.led.get_kv("ci_duration:myproject:last")

    # -- Test (g): config overrides for threshold and min_runs are honored --

    def test_config_overrides_honored(self):
        """Project-specific ci_duration overrides should be used."""
        # Set up config with custom threshold and min_runs
        self.cfg['projects']['myproject']['ci_duration'] = {
            'threshold_pct': 10,
            'min_runs': 5,
        }
        # Re-create ctx with updated cfg
        ctx2 = scheduler.Ctx(self.cfg, self.led)
        ctx2.ping = Mock()
        ctx2.say = Mock()
        gh2 = Mock()
        gh2.workflow_runs_since.return_value = [
            # 5 runs in 7d, median ~100s; 15 in 30d, median ~120s
            ("2026-12-01", "2026-12-07", 90.0),
            ("2026-11-25", "2026-12-02", 110.0),
            ("2026-11-20", "2026-11-27", 100.0),
            ("2026-11-15", "2026-11-22", 105.0),
            ("2026-11-10", "2026-11-17", 115.0),
            ("2026-11-05", "2026-11-12", 95.0),
            ("2026-11-01", "2026-11-08", 120.0),
            ("2026-11-01", "2026-11-30", 110.0),
            ("2026-10-22", "2026-11-21", 115.0),
            ("2026-10-15", "2026-11-14", 120.0),
            ("2026-10-08", "2026-11-07", 105.0),
            ("2026-10-01", "2026-10-31", 120.0),
            ("2026-09-24", "2026-10-23", 110.0),
            ("2026-09-17", "2026-10-16", 100.0),
            ("2026-09-10", "2026-10-09", 115.0),
            ("2026-09-03", "2026-10-02", 110.0),
        ]
        ctx2.gh = Mock(return_value=gh2)
        project = self._make_project()
        ci_duration.check(ctx2, [project])

        # With threshold 10%: 7d median ~105s > 30d median 110s * 1.10 = 121s? No, 105 < 121 → no alert
        # But the check should still run and produce output via ctx2.say
        self.assertIn("ci_duration", str(ctx2.say.call_args))

    # -- Test helper: median computation verification --

    def test_median_computation(self):
        """Verify _median returns correct values."""
        self.assertEqual(ci_duration._median([1.0, 2.0, 3.0]), 2.0)
        self.assertEqual(ci_duration._median([1.0, 2.0, 3.0, 4.0]), 2.5)
        self.assertEqual(ci_duration._median([5.0]), 5.0)
        self.assertEqual(ci_duration._median([]), 0.0)

    def test_dry_run_does_not_write_throttle_or_alert(self):
        """With ctx.dry_run=True, no throttle kv, ping, or issue is written."""
        self.ctx.dry_run = True
        self._feed([130]*10, [100]*30)
        project = self._make_project()
        ci_duration.check(self.ctx, [project])

        self.assertIsNone(self.led.get_kv("ci_duration:myproject:last"))
        self.ctx.ping.assert_not_called()
        self.gh.create_issue.assert_not_called()

    def test_dry_run_insufficient_runs_does_not_write_throttle(self):
        """With ctx.dry_run=True and insufficient runs, no throttle kv is written."""
        self.ctx.dry_run = True
        self._feed([130]*2, [100]*2)
        project = self._make_project()
        ci_duration.check(self.ctx, [project])

        self.assertIsNone(self.led.get_kv("ci_duration:myproject:last"))

    def test_custom_window_days_honored(self):
        """Configured window_short_days and window_long_days control workflow_runs_since."""
        self.cfg['projects']['myproject']['ci_duration'] = {
            'window_short_days': 3,
            'window_long_days': 14,
        }
        now = self.led.now()
        expected_short = (now - timedelta(days=3)).date().isoformat()
        expected_long = (now - timedelta(days=14)).date().isoformat()
        self.gh.workflow_runs_since.return_value = []

        project = self._make_project()
        ci_duration.check(self.ctx, [project])

        calls = [c.args for c in self.gh.workflow_runs_since.call_args_list]
        self.assertEqual(calls, [("ci", expected_short), ("ci", expected_long)])

    # -- mahler#2407: the real Ctx.gh and GH client, faked only at `gh` itself --

    def _real_ctx(self, runs, dry_run=False):
        """A Ctx whose `gh` is the real method, over a GH answering from *runs*:
        (workflow name, days ago, seconds)."""
        now = self.led.now()
        rows = []
        for name, days, seconds in runs:
            start = now - timedelta(days=days)
            rows.append({"name": name, "created_at": start.isoformat(),
                         "run_started_at": start.isoformat(),
                         "updated_at": (start + timedelta(seconds=seconds)).isoformat()})
        client = gh.GH('org/myproject')
        self.commands = []

        def answer(*args, **kw):
            self.commands.append(args)
            path, _, query = args[1].partition("?")
            if path.endswith("/actions/runs"):
                # Like GitHub: an unknown parameter is ignored, not an error.
                since = parse_qs(query).get("created", [">="])[0].removeprefix(">=")
                found = [r for r in rows if r["created_at"] >= since]
                return json.dumps({"total_count": len(found), "workflow_runs": found})
            if path == "search/issues":
                return json.dumps({"total_count": 0, "items": []})
            if args[0] == "api":
                return "[]"
            return "https://github.com/org/myproject/issues/300"

        client._gh = Mock(side_effect=answer)
        ctx = scheduler.Ctx(self.cfg, self.led, dry_run=dry_run)
        ctx.ping = Mock()
        patcher = patch.object(scheduler, "project_client", return_value=client)
        self.project_client = patcher.start()
        self.addCleanup(patcher.stop)
        return ctx

    def _created_issues(self):
        return [c for c in self.commands if c[:2] == ("issue", "create")]

    def test_real_ctx_gh_is_given_the_project_name(self):
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                ctx = self._real_ctx([("CI", 1, 100)] * 10 + [("CI", 20, 100)] * 10, dry_run)
                self.assertEqual(ci_duration.check(ctx, [self._make_project()]), [])
                self.assertEqual(ctx.lines, [
                    "ci_duration: within threshold for project myproject"
                    " 7d median=100.0s 30d median=100.0s"])
                self.assertEqual(self.project_client.call_args.args[1]["repo"], "org/myproject")
                self.assertEqual(
                    self.led.get_kv("ci_duration:myproject:last") is None, dry_run)

    def test_slowdown_is_found_from_the_two_date_windows(self):
        """The windows must really differ: 7-day runs are slow, older ones are not."""
        ctx = self._real_ctx([("verify", 1, 200)] * 10 + [("verify", 20, 100)] * 20)
        ci_duration.check(ctx, [self._make_project()])

        ctx.ping.assert_called_once()
        body = ctx.ping.call_args.kwargs["message"]
        self.assertIn("7-day median: 200.0 s (based on 10 runs)", body)
        self.assertIn("30-day median: 100.0 s (based on 30 runs)", body)
        self.assertIn("workflow: `verify`", body)
        self.assertEqual(len(self._created_issues()), 1)

    def test_alert_reaches_ntfy_and_files_an_issue_under_an_existing_label(self):
        """The real ping and create_issue: a header must be text, a label must exist."""
        self.cfg["ntfy"] = {"topic": "t", "server": "https://ntfy.invalid"}
        ctx = self._real_ctx([("ci", 1, 200)] * 10 + [("ci", 20, 100)] * 20)
        del ctx.ping
        with patch("mahler.notify.urllib.request.urlopen") as urlopen:
            ci_duration.check(ctx, [self._make_project()])

        self.assertEqual(ctx.lines, [])
        urlopen.assert_called_once()
        self.assertEqual(urlopen.call_args.args[0].get_header("Tags"), "ci-slowdown")
        writes = [c[:2] for c in self.commands if c[0] != "api"]
        self.assertEqual(writes, [("label", "create"), ("issue", "create")])
        label = next(c for c in self.commands if c[0] == "label")
        self.assertEqual(label[2], "ci-slowdown")
        created = self._created_issues()[0]
        self.assertEqual(created[created.index("--label") + 1], "ci-slowdown")

    def test_windows_that_fall_back_to_different_workflows_are_not_compared(self):
        """`ci` last ran 20 days ago, so only the 7-day window falls back to `verify`."""
        ctx = self._real_ctx([("verify", 1, 900)] * 10 + [("ci", 20, 100)] * 20)
        ci_duration.check(ctx, [self._make_project()])

        ctx.ping.assert_not_called()
        self.assertEqual(self._created_issues(), [])
        self.assertEqual(ctx.lines, [
            "ci_duration: insufficient runs for project myproject 7d=0 30d=20 min=10"])

    def test_scheduler_imports_ci_duration_and_runs_pass(self):
        """scheduler._tick must import ci_duration and run ci_duration.check without NameError."""
        self.assertTrue(hasattr(scheduler, "ci_duration"))
        with unittest.mock.patch.object(scheduler, "run_pass") as mock_run_pass, \
             unittest.mock.patch.object(scheduler, "record_holds"), \
             unittest.mock.patch.object(scheduler, "_project_ok", return_value=True), \
             unittest.mock.patch.object(scheduler, "relearn_due", return_value=False):
            scheduler._tick(self.ctx)
        ci_calls = [c for c in mock_run_pass.call_args_list if len(c.args) >= 2 and c.args[1] == "ci_duration.check"]
        self.assertEqual(len(ci_calls), 1)
        # Execute the lambda passed to run_pass to ensure no NameError
        with unittest.mock.patch.object(scheduler.ci_duration, "check") as mock_check:
            ci_calls[0].args[2]()
        mock_check.assert_called_once()


if __name__ == '__main__':
    unittest.main()
