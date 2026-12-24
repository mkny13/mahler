import io
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import tests
from mahler import cli, config, scheduler
from mahler.ledger import Ledger


NOW = datetime(2026, 12, 17, tzinfo=timezone.utc)
FUTURE = "2026-12-20T09:00:00-05:00"
PAST = "2026-12-16T09:00:00-05:00"


class BurstOverrideTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.toml"

    def load(self, user):
        self.path.write_text(config.dumps_toml(user))
        return config.load(self.path, now=NOW)

    def test_active_expired_invalid_and_boundary(self):
        for until, state in ((FUTURE, "active"), (PAST, "expired"),
                             (NOW.isoformat(), "expired"), ("bad", "invalid"),
                             (None, "invalid")):
            with self.subTest(until=until):
                override = {"burst": {"hard": 99, "weekly_lead_hours": 168}}
                if until is not None:
                    override["until"] = until
                cfg = self.load({"burst_override": override})
                self.assertEqual(cfg["_burst_override"]["state"], state)
                self.assertEqual(cfg["burst"]["hard"], 99 if state == "active" else 97)
                self.assertEqual(cfg["burst"]["weekly_lead_hours"], 168 if state == "active" else 5)
        self.assertEqual(self.load({})["_burst_override"]["state"], "none")

    def test_host_cap_self_parallel_and_supported_overrides(self):
        cfg = self.load({"host": {"max_concurrent_runs": 3},
                         "projects": {"mahler": {"enabled": True}},
                         "burst_override": {"until": FUTURE,
                             "concurrency": {"total": 8},
                             "platforms": {"copilot": {"max_runs": 5}},
                             "projects": {"mahler": {"max_parallel": 5}}}})
        self.assertEqual(cfg["concurrency"]["total"], 3)
        self.assertEqual(cfg["platforms"]["copilot"]["max_runs"], 3)
        self.assertEqual(cfg["projects"]["mahler"]["max_parallel"], 3)

    def test_risky_base_settings_require_override(self):
        base = {"burst": {"human_quiet_minutes": 0}, "claude_peak": {"enabled": False}}
        for override in (None, {"until": PAST}, {"until": "bad"}):
            user = dict(base)
            if override is not None:
                user["burst_override"] = override
            cfg = self.load(user)
            self.assertEqual(cfg["burst"]["human_quiet_minutes"], 20)
            self.assertIs(cfg["claude_peak"]["enabled"], True)
            warnings = " ".join(cfg["_envelope"]["warnings"])
            self.assertIn("burst.human_quiet_minutes", warnings)
            self.assertIn("claude_peak.enabled", warnings)
            self.assertIn("[burst_override]", warnings)
        cfg = self.load({**base, "burst_override": {"until": FUTURE,
            "burst": {"human_quiet_minutes": 0}, "claude_peak": {"enabled": False}}})
        self.assertEqual(cfg["burst"]["human_quiet_minutes"], 0)
        self.assertIs(cfg["claude_peak"]["enabled"], False)

    def test_unknown_override_keys_are_ignored_and_warned(self):
        cfg = self.load({"burst_override": {"until": FUTURE, "host": {"max_concurrent_runs": 6},
            "burst": {"hard": 99, "mystery": 3}, "platforms": {"copilot": {"enabled": False}},
            "projects": {"mahler": {"path": "/not-allowed"}}}})
        self.assertEqual(cfg["host"]["max_concurrent_runs"], 4)
        self.assertNotIn("mystery", cfg["burst"])
        self.assertTrue(cfg["platforms"]["copilot"]["enabled"])
        self.assertNotIn("mahler", cfg["projects"])
        warnings = " ".join(cfg["_envelope"]["warnings"])
        for key in ("host", "burst.mystery", "platforms.copilot.enabled", "projects.mahler.path"):
            self.assertIn(key, warnings)

    def test_group_override_validation_and_config_check(self):
        self.assertEqual(self.load({})["burst"]["groups"], [])
        for value in ([], ["claude"], ["claude@work", "claude"]):
            with self.subTest(value=value):
                cfg = self.load({"burst_override": {"until": FUTURE, "burst": {"groups": value}}})
                self.assertEqual(cfg["burst"]["groups"], value)
                self.assertNotIn("burst_override.burst.groups", " ".join(cfg["_envelope"]["warnings"]))
        for value in ("claude", 1, [1], [""], ["  "], ["claude", 1]):
            with self.subTest(value=value):
                cfg = self.load({"burst": {"groups": ["claude@work"]},
                                 "burst_override": {"until": FUTURE, "burst": {"groups": value}}})
                self.assertEqual(cfg["burst"]["groups"], ["claude@work"])
                self.assertIn("burst_override.burst.groups", " ".join(cfg["_envelope"]["warnings"]))
        self.path.write_text(config.dumps_toml({"burst_override": {
            "until": "2999-12-20T09:00:00-05:00", "burst": {"groups": ["claude"]}}}))
        out = io.StringIO()
        with patch.object(config, "CONFIG_PATH", self.path), redirect_stdout(out):
            self.assertEqual(cli.main(["config", "check"]), 0)
        self.assertIn("burst.groups", out.getvalue())
        self.assertIn("claude", out.getvalue())

    def test_base_group_validation_even_when_override_would_hide_it(self):
        for value in ("claude", 1, [1], [""], ["  "], ["claude", 1]):
            with self.subTest(value=value):
                user = {"burst": {"groups": value}, "burst_override": {
                    "until": FUTURE, "burst": {"groups": ["claude"]}}}
                with self.assertRaises(ValueError):
                    self.load(user)
                cfg = config._merge(config.DEFAULTS, {"burst": {"groups": value}})
                with self.assertRaises(ValueError):
                    config.validate_accounts(cfg)

    def test_cli_reports_active_override_and_effective_values(self):
        until = "2999-12-20T09:00:00-05:00"
        self.path.write_text(config.dumps_toml({"burst_override": {"until": until,
            "burst": {"hard": 99, "weekly_lead_hours": 168}}}))
        out = io.StringIO()
        with patch.object(config, "CONFIG_PATH", self.path), redirect_stdout(out):
            self.assertEqual(cli.main(["config", "check"]), 0)
        for part in ("active", until, "burst.hard", "99", "burst.weekly_lead_hours", "168"):
            self.assertIn(part, out.getvalue())

    def test_expiry_notifies_once_per_until_and_failure_does_not_stop_tick(self):
        cfg = self.load({"burst_override": {"until": PAST}})
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        ctx = scheduler.Ctx(cfg, led)
        with patch.object(scheduler, "run_pass") as passes, \
                patch.object(ctx.capacity, "flush"), \
                patch.object(scheduler.notify, "send", return_value=True) as send:
            scheduler.tick(ctx)
            scheduler.tick(ctx)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(len(led.q("SELECT * FROM events WHERE kind = ?",
                                       ("burst_override_reverted",))), 1)
            ctx.cfg["_burst_override"]["until"] = "2026-12-15T00:00:00Z"
            scheduler.tick(ctx)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(len(led.q("SELECT * FROM events WHERE kind = ?",
                                       ("burst_override_reverted",))), 2)
            ctx.cfg["_burst_override"]["until"] = "2026-12-14T00:00:00Z"
            with patch.object(led, "event", side_effect=RuntimeError("test failure")):
                scheduler.tick(ctx)
            self.assertTrue(any("test failure" in line for line in ctx.lines))
            self.assertTrue(passes.called)


if __name__ == "__main__":
    unittest.main()
