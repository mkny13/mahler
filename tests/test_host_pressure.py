import copy
import io
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import tests
from mahler import config, scheduler, tick
from mahler.ledger import Ledger


class HostPressureTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["concurrency"]["total"] = 8
        self.cfg["host"]["max_load"] = 10
        self.ctx = scheduler.Ctx(self.cfg, self.led)

    def evaluate(self, load, seconds=None, volume=0, failed=False):
        from mahler import host_pressure
        if seconds is not None:
            self.led.set_kv("last_tick_seconds", str(seconds))
        with patch("os.getloadavg", return_value=(0, load, 0)):
            return host_pressure.evaluate(self.ctx, volume, failed)

    @patch("mahler.notify.send")
    def test_halves_and_recovers_with_deduplicated_notifications(self, send):
        self.assertEqual(self.evaluate(11)["effective_cap"], 4)
        self.assertEqual(self.evaluate(11)["effective_cap"], 2)
        self.assertEqual(self.evaluate(1)["effective_cap"], 3)
        for expected in range(4, 9):
            self.assertEqual(self.evaluate(1)["effective_cap"], expected)
        self.assertEqual(self.evaluate(1)["effective_cap"], 8)
        self.assertEqual(send.call_count, 2)

    def test_tick_and_volume_signals(self):
        self.assertEqual(self.evaluate(1, seconds=601)["effective_cap"], 4)
        self.assertEqual(self.evaluate(1, seconds=0, volume=2.1)["effective_cap"], 2)
        state = self.evaluate(1, volume=0, failed=True)
        self.assertEqual(state["effective_cap"], 1)
        self.assertTrue(state["measured"]["volume_failed"])

    def test_burst_does_not_bypass_pressure_or_hold_platform(self):
        self.evaluate(11)
        self.ctx.burst_lines = {"anything": 100}
        project = {"name": "example"}
        item = {"number": 123}
        st = {"total": 4}
        with patch.object(tick, "_observe_pin_block"), patch.object(tick, "start") as start:
            tick.schedule(self.ctx, [project], prepared=(st, [(project, "build", item)]))
        start.assert_not_called()
        self.assertEqual(self.ctx.holds[0]["kind"], "host_pressure")
        self.assertEqual(self.ctx.holds[0]["load5"], 11)
        self.assertFalse(any("platform" in h for h in self.ctx.holds))
        self.assertTrue(self.ctx.capacity.seen("example", 123, "build"))
        self.assertEqual(self.ctx.capacity.obs[("example", 123, "build")]["platforms"], {})

    def test_status_exposes_measurements(self):
        from mahler import cli
        self.evaluate(11)
        for json_output in (False, True):
            out = io.StringIO()
            with patch("sys.stdout", out):
                cli.cmd_status(SimpleNamespace(json=json_output, project=None),
                               self.cfg, self.led)
            if json_output:
                self.assertEqual(json.loads(out.getvalue())["host_pressure"]["measured"]["load5"], 11)
            else:
                self.assertIn("11", out.getvalue())

    def test_console_shows_cap_and_measurements(self):
        from mahler.console import page, state
        pressure = self.evaluate(11)
        hold = {"kind": "host_pressure", "project": "example", "number": 123,
                "effective_cap": 4, "total_cap": 8, **pressure["measured"]}
        pending = {"example": [{"number": 123}]}
        reasons = state._hold_reasons(self.cfg, [hold], pending, [], self.led.now(), self.led)
        self.assertIn("11", reasons[0]["text"])
        text = page._wide_text({"parallel": {"mahler_total": 8, "effective_total": 4,
                                             "host_pressure": pressure}})
        self.assertIn("4", text)
        self.assertIn("11", text)

    def test_probe_results_are_measured_and_feed_tick(self):
        self.ctx.dry_run = True
        project = {"name": "example", "repo": "a/b", "path": "/unused"}
        with patch.object(scheduler, "_access_failures", return_value=[("/unused", "timeout", "")]), \
             patch.object(scheduler.time, "monotonic", side_effect=[10, 13]):
            self.assertFalse(scheduler._project_ok(self.ctx, project))
        self.assertEqual(self.ctx._volume_probe_seconds, 3)
        self.assertTrue(self.ctx._volume_failed)
        with patch("os.getloadavg", return_value=(0, 0, 0)):
            from mahler import host_pressure
            result = host_pressure.evaluate(self.ctx, self.ctx._volume_probe_seconds,
                                            self.ctx._volume_failed)
        self.assertEqual(result["effective_cap"], 4)
        self.assertIsNone(self.led.get_kv("host_pressure"))
        self.assertEqual(host_pressure.effective_cap(self.cfg, self.led, self.ctx), 4)

    def test_tick_records_duration(self):
        with patch.object(scheduler, "_tick", return_value=[]), \
             patch.object(scheduler.time, "monotonic", side_effect=[100, 701]):
            scheduler.tick(self.ctx)
        self.assertEqual(float(self.led.get_kv("last_tick_seconds")), 601)
        self.assertEqual(self.evaluate(0)["effective_cap"], 4)

    def test_tick_evaluates_preflight_before_scheduling(self):
        project = {"name": "example", "repo": "a/b", "path": "/unused"}
        self.ctx.dry_run = True
        caps = []

        def run_pass(ctx, name, action, **kwargs):
            if name in ("host_pressure", "schedule"):
                return action()

        def schedule(ctx, projects):
            from mahler import host_pressure
            caps.append(host_pressure.effective_cap(ctx.cfg, ctx.led, ctx))

        with patch.object(config, "enabled_projects", return_value=[project]), \
             patch.object(scheduler, "_access_failures",
                          return_value=[("/unused", "timeout", "")]), \
             patch.object(scheduler, "run_pass", side_effect=run_pass), \
             patch.object(scheduler, "schedule", side_effect=schedule), \
             patch("os.getloadavg", return_value=(0, 0, 0)):
            scheduler.tick(self.ctx)
        self.assertEqual(caps, [4])
        self.assertEqual(self.ctx._host_pressure["reasons"], ["volume"])

    def test_configuration_rejects_invalid_values(self):
        for field in ("host.max_load", "host.volume_slow_seconds", "tick.max_minutes"):
            section, key = field.split(".")
            for value in (0, -1, True, float("inf")):
                cfg = copy.deepcopy(config.DEFAULTS)
                cfg[section][key] = value
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    config.validate_host_pressure(cfg)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.toml")
            with open(path, "w") as f:
                f.write("[host]\nmax_load = 0\n")
            with self.assertRaises(ValueError):
                config.load(path)


if __name__ == "__main__":
    unittest.main()
