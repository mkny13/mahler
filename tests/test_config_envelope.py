import io
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import tests
from mahler import cli, config


class HostEnvelopeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.toml"
        self.now = datetime(2026, 12, 15, tzinfo=timezone.utc)

    def load(self, user):
        self.path.write_text(config.dumps_toml(user))
        return config.load(self.path)

    def test_load_clamps_total_and_preserves_configured_value(self):
        cfg = self.load({"concurrency": {"total": 8}})
        self.assertEqual(cfg["concurrency"]["total"], 4)
        self.assertEqual(cfg["_envelope"]["configured"]["concurrency"]["total"], 8)
        warnings = cfg["_envelope"]["warnings"]
        self.assertEqual(len(warnings), 1)
        for value in ("concurrency.total", "8", "4"):
            self.assertIn(value, warnings[0])

    def test_host_ceiling_and_invalid_caps(self):
        for value, cap in ((10, 6), (0, 4), (-1, 4), (True, 4), ("6", 4), (2.5, 4)):
            with self.subTest(value=value):
                cfg = self.load({"host": {"max_concurrent_runs": value}})
                self.assertEqual(cfg["_envelope"]["cap"], cap)
                self.assertEqual(len(cfg["_envelope"]["warnings"]), 1)
                self.assertIn("host.max_concurrent_runs", cfg["_envelope"]["warnings"][0])

    def test_platform_clamped_and_invalid_values_do_not_stop_load(self):
        for value, used in ((4, 3), (0, 1), (False, 1), ("4", 1)):
            with self.subTest(value=value):
                cfg = self.load({"host": {"max_concurrent_runs": 3},
                                 "platforms": {"copilot-high": {"max_runs": value}}})
                self.assertEqual(cfg["platforms"]["copilot-high"]["max_runs"], used)
                self.assertTrue(any("platforms.copilot-high.max_runs" in w
                                    for w in cfg["_envelope"]["warnings"]))

    def test_bad_total_values_and_tables_are_clamped(self):
        for value in (0, -1, True, "8", 2.5):
            with self.subTest(value=value):
                cfg = self.load({"concurrency": {"total": value}})
                self.assertEqual(cfg["concurrency"]["total"], 2)
                self.assertEqual(len(cfg["_envelope"]["warnings"]), 1)
        cfg = self.load({"host": False, "concurrency": False})
        self.assertEqual(cfg["_envelope"]["cap"], 4)
        self.assertEqual(cfg["concurrency"]["total"], 2)
        self.assertEqual(len(cfg["_envelope"]["warnings"]), 2)

    def test_self_parallel_requires_explicit_unexpired_permission(self):
        for permission, expiry, expected in (
                (False, self.now + timedelta(days=1), 1),
                (True, self.now + timedelta(days=1), 3),
                (True, self.now - timedelta(days=1), 1),
                (True, self.now, 1), (True, "invalid", 1),
                ("true", self.now + timedelta(days=1), 1),
                (True, None, 1)):
            with self.subTest(permission=permission, expiry=expiry):
                project = {"max_parallel": 3, "allow_self_parallel": permission}
                if expiry is not None:
                    project["allow_self_parallel_until"] = expiry
                cfg = {"projects": {"mahler": project}}
                config.apply_host_envelope(cfg, now=self.now)
                self.assertEqual(project["max_parallel"], expected)
                self.assertEqual(bool(cfg["_envelope"]["warnings"]), expected == 1)

    def test_load_self_parallel_and_host_limit(self):
        cfg = self.load({"projects": {"mahler": {"max_parallel": 3}}})
        self.assertEqual(cfg["projects"]["mahler"]["max_parallel"], 1)
        self.assertIn("projects.mahler.max_parallel", cfg["_envelope"]["warnings"][0])
        cfg = {"host": {"max_concurrent_runs": 2}, "projects": {"mahler": {
            "max_parallel": 3, "allow_self_parallel": True,
            "allow_self_parallel_until": (self.now + timedelta(days=1)).isoformat()}}}
        config.apply_host_envelope(cfg, now=self.now)
        self.assertEqual(cfg["projects"]["mahler"]["max_parallel"], 2)

    def test_effective_max_counts_enabled_projects_and_shared_groups_once(self):
        cfg = {"concurrency": {"total": 4}, "projects": {
            "a": {"enabled": True, "max_parallel": 2},
            "b": {"enabled": True, "max_parallel": 2},
            "off": {"enabled": False, "max_parallel": 20}},
            "platforms": {"a": {"quota_group": "shared"},
                          "variant": {"quota_group": "shared", "max_runs": 2},
                          "b": {}, "off": {"enabled": False, "max_runs": 4}}}
        config.apply_host_envelope(cfg)
        self.assertEqual(cfg["_envelope"]["quota_groups"], {"shared": 2, "b": 1})
        self.assertEqual(cfg["_envelope"]["project_total"], 4)
        self.assertEqual(cfg["_envelope"]["effective_max"], 3)
        self.assertEqual(cfg["_envelope"]["warnings"], [])

    def test_inside_envelope_unchanged(self):
        cfg = self.load({"concurrency": {"total": 3},
                         "projects": {"app": {"enabled": True, "max_parallel": 2}}})
        self.assertEqual(cfg["concurrency"]["total"], 3)
        self.assertEqual(cfg["projects"]["app"]["max_parallel"], 2)
        self.assertEqual(cfg["_envelope"]["effective_max"], 2)
        self.assertEqual(cfg["_envelope"]["warnings"], [])

    def test_writers_refuse_violations_without_writing(self):
        cases = [
            {"concurrency": {"total": 8}},
            {"host": {"max_concurrent_runs": 10}},
            {"host": {"max_concurrent_runs": 3},
             "platforms": {"copilot-high": {"max_runs": 4}}},
            {"projects": {"mahler": {"enabled": True, "max_parallel": 3}}},
        ]
        for user in cases:
            with self.subTest(user=user):
                user.setdefault("projects", {}).setdefault("app", {"enabled": True})
                self.path.write_text(config.dumps_toml(user))
                before = self.path.read_bytes()
                raw = config.resolve_platforms(config._merge(config.DEFAULTS, user))
                form = config.settings(raw)
                with self.assertRaises(ValueError):
                    config.validate_settings(form, raw)
                with self.assertRaises(ValueError):
                    config.set_project_max_parallel("app", 2, self.path)
                self.assertEqual(self.path.read_bytes(), before)

    def test_settings_checks_submitted_values_not_stale_load_metadata(self):
        cfg = self.load({"concurrency": {"total": 8}})
        form = config.settings(cfg)
        config.validate_settings(form, cfg)
        form["concurrency"]["total"] = 8
        with self.assertRaises(ValueError):
            config.validate_settings(form, cfg)

    def test_writer_refuses_new_self_parallel_but_accepts_temporary_permission(self):
        for expiry, accepted in (("2000-01-01T00:00:00Z", False),
                                 ("2999-01-01T00:00:00Z", True)):
            cfg = self.load({"projects": {"mahler": {
                "enabled": True, "allow_self_parallel": True,
                "allow_self_parallel_until": expiry}}})
            form = config.settings(cfg)
            form["projects"][0]["max_parallel"] = 3
            if accepted:
                config.validate_settings(form, cfg)
                self.assertEqual(config.set_project_max_parallel("mahler", 3, self.path), 3)
            else:
                with self.assertRaises(ValueError):
                    config.validate_settings(form, cfg)
                with self.assertRaises(ValueError):
                    config.set_project_max_parallel("mahler", 3, self.path)

    def test_cli_check_reports_envelope_and_exit_status_without_ledger(self):
        for total, status in ((3, 0), (8, 1)):
            with self.subTest(total=total):
                self.load({"concurrency": {"total": total},
                           "projects": {"app": {"enabled": True, "max_parallel": 2}}})
                out = io.StringIO()
                with patch.object(config, "CONFIG_PATH", self.path), \
                        patch.object(cli, "Ledger") as ledger, redirect_stdout(out):
                    self.assertEqual(cli.main(["config", "check"]), status)
                ledger.assert_not_called()
                self.assertIn("Effective max concurrent runs: 2", out.getvalue())
                self.assertIn(f"configured {total}", out.getvalue())


if __name__ == "__main__":
    unittest.main()
