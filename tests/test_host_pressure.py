import copy
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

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


if __name__ == "__main__":
    unittest.main()
