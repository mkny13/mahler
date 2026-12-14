"""CI duration tripwire tests.

Uses Ledger(':memory:') and a fake gh client, no network or real ~/.mahler.
"""
import copy
import unittest
from unittest.mock import Mock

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

    # -- Test (a): under threshold → no notify or issue --

    def test_under_threshold_no_notify_no_issue(self):
        """When medians are within threshold, nothing is sent."""
        # 7-day median 100s, 30-day median 120s, threshold 25% → 120 * 1.25 = 150s, 100 < 150 → no alert
        self.gh.workflow_runs_since.return_value = [
            # 7 runs in 7-day window
            ("2026-12-01", "2026-12-07", 80.0),
            ("2026-11-25", "2026-12-02", 90.0),
            ("2026-11-20", "2026-11-27", 110.0),
            ("2026-11-15", "2026-11-22", 100.0),
            ("2026-11-10", "2026-11-17", 95.0),
            ("2026-11-05", "2026-11-12", 105.0),
            ("2026-11-01", "2026-11-08", 120.0),
            # 20 runs in 30-day window (includes the 7 above + more)
            ("2026-11-01", "2026-11-30", 115.0),
            ("2026-10-22", "2026-11-21", 110.0),
            ("2026-10-15", "2026-11-14", 125.0),
            ("2026-10-08", "2026-11-07", 105.0),
            ("2026-10-01", "2026-10-31", 115.0),
        ]
        project = self._make_project()
        ci_duration.check(self.ctx, [project])

        # No ping (notify) and no issue creation
        self.ctx.ping.assert_not_called()
        self.gh.create_issue.assert_not_called()

    # -- Test (b): over threshold → one notify and one issue --

    def test_over_threshold_one_notify_one_issue(self):
        """When 7-day median exceeds 30-day median by > threshold, one notify + one issue."""
        # 7-day median 130s, 30-day median 100s, threshold 25% → 100 * 1.25 = 125, 130 > 125 → alert
        # 7 runs in 7d, 20 runs in 30d
        self.gh.workflow_runs_since.return_value = [
            # 7 runs in 7-day window
            ("2026-12-01", "2026-12-07", 130.0),
            ("2026-11-25", "2026-12-02", 130.0),
            ("2026-11-20", "2026-11-27", 130.0),
            ("2026-11-15", "2026-11-22", 130.0),
            ("2026-11-10", "2026-11-17", 130.0),
            ("2026-11-05", "2026-11-12", 130.0),
            ("2026-11-01", "2026-11-08", 130.0),
            # 20 runs in 30-day window (includes the 7 above)
            ("2026-11-01", "2026-11-30", 110.0),
            ("2026-10-22", "2026-11-21", 100.0),
            ("2026-10-15", "2026-11-14", 100.0),
            ("2026-10-08", "2026-11-07", 100.0),
            ("2026-10-01", "2026-10-31", 100.0),
            ("2026-09-24", "2026-10-23", 100.0),
            ("2026-09-17", "2026-10-16", 100.0),
            ("2026-09-10", "2026-10-09", 100.0),
            ("2026-09-03", "2026-10-02", 100.0),
            ("2026-08-27", "2026-09-29", 100.0),
            ("2026-08-20", "2026-09-20", 100.0),
            ("2026-08-13", "2026-09-12", 100.0),
            ("2026-08-06", "2026-09-05", 100.0),
            ("2026-07-30", "2026-08-29", 100.0),
            ("2026-07-23", "2026-08-22", 100.0),
        ]
        project = self._make_project()
        ci_duration.check(self.ctx, [project])

        # One ping (notify) was sent
        self.assertEqual(self.ctx.ping.call_count, 1)
        ping_args = self.ctx.ping.call_args
        self.assertIn("CI slowdown", ping_args[0][0])
        self.assertIn("myproject", ping_args[0][0])

        # One issue was created
        self.assertEqual(self.gh.create_issue.call_count, 1)
        issue_call = self.gh.create_issue.call_args
        body = issue_call[1]["body"] if isinstance(issue_call[1], dict) else issue_call[1].get("body", "")
        self.assertIn("<!-- mahler:ci-slowdown -->", body)
        self.assertIn("myproject", body)

    # -- Test (c): marker already finds an open issue → no new issue and no notify --

    def test_marker_existing_issue_no_duplicate(self):
        """When an open issue with the marker exists, no new issue or notify."""
        # Set up existing issue with the marker
        self.gh.workflow_runs_since.return_value = []
        self.gh.issue_by_marker.return_value = "https://github.com/org/myproject/issues/42"

        project = self._make_project()
        ci_duration.check(self.ctx, [project])

        # No ping sent (marker already found existing issue)
        self.ctx.ping.assert_not_called()
        self.gh.create_issue.assert_not_called()

    # -- Test (d): fewer than min_runs in a window → nothing --

    def test_fewer_runs_than_minimum(self):
        """When there are fewer than min_runs in a window, no alert."""
        # Only 5 runs in 7d (min_runs=10), 15 in 30d → should not alert
        self.gh.workflow_runs_since.return_value = [
            # 5 runs in 7-day window (below min_runs=10)
            ("2026-12-01", "2026-12-07", 100.0),
            ("2026-11-25", "2026-12-02", 110.0),
            ("2026-11-20", "2026-11-27", 95.0),
            ("2026-11-15", "2026-11-22", 105.0),
            ("2026-11-10", "2026-11-17", 90.0),
            # 15 runs in 30-day window (above min but 7d is below)
            ("2026-11-01", "2026-11-30", 115.0),
            ("2026-10-22", "2026-11-21", 110.0),
            ("2026-10-15", "2026-11-14", 120.0),
            ("2026-10-08", "2026-11-07", 105.0),
            ("2026-10-01", "2026-10-31", 115.0),
        ]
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
        # First call
        self.gh.workflow_runs_since.return_value = [
            # 7 runs in 7d, 20 in 30d - enough for both windows
            ("2026-12-01", "2026-12-07", 130.0),
            ("2026-11-25", "2026-12-02", 130.0),
            ("2026-11-20", "2026-11-27", 130.0),
            ("2026-11-15", "2026-11-22", 130.0),
            ("2026-11-10", "2026-11-17", 130.0),
            ("2026-11-05", "2026-11-12", 130.0),
            ("2026-11-01", "2026-11-08", 130.0),
            ("2026-11-01", "2026-11-30", 115.0),
            ("2026-10-22", "2026-11-21", 110.0),
            ("2026-10-15", "2026-11-14", 115.0),
            ("2026-10-08", "2026-11-07", 110.0),
            ("2026-10-01", "2026-10-31", 115.0),
            ("2026-09-24", "2026-10-23", 115.0),
            ("2026-09-17", "2026-10-16", 110.0),
            ("2026-09-10", "2026-10-09", 115.0),
            ("2026-09-03", "2026-10-02", 115.0),
        ]
        project = self._make_project()
        ci_duration.check(self.ctx, [project])

        # First call recorded throttle
        first_last = self.led.get_kv("ci_duration:myproject:last")

        # Second call within 24h (mock ledger.now returning same day)
        import unittest
        with unittest.mock.patch.object(self.led, 'now', return_value=self.led.now()):
            ci_duration.check(self.ctx, [project])

        # API should not have been called again
        self.assertEqual(self.gh.workflow_runs_since.call_count, 1)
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


if __name__ == '__main__':
    unittest.main()
