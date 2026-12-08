"""Offline contract gate: python3 -m unittest tests/test_agy_quota_contract.py."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from mahler import config, platforms, scheduler, usage
from mahler.ledger import Ledger


VALID = {"command": {"data": {"groups": [
    {"name": name, "buckets": [
        {"window": w, "remaining_fraction": 0.8, "reset_time": None}
        for w in ("5h", "weekly")]}
    for name in ("Claude and GPT models", "Gemini Models")]}}}


class AgyContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.exe = Path(self.tmp) / "agy"
        self.exe.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys, time\n"
            "assert sys.argv[1:] == ['-p', '/usage', '--output-format', 'json', '--print-timeout', '1m']\n"
            "assert sys.stdin.read() == ''\n"
            "if os.environ.get('MODE') == 'timeout': time.sleep(2)\n"
            "if os.environ.get('MODE') == 'exit': sys.exit(1)\n"
            "print(os.environ.get('PAYLOAD', ''))\n"
        )
        self.exe.chmod(0o755)
        self.enterContext(mock.patch.object(platforms, "agy_exe", return_value=str(self.exe)))
        self.now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.led = Ledger(":memory:", clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"] = {"x": {"repo": "x/y", "path": self.tmp, "enabled": True}}
        self.cfg["accounts"] = {"personal": {"env": {"SYNTHETIC_SECRET": "not-for-storage"}}}
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=True)
        self.projects = [config.project_policy(self.cfg, "x")]
        self.alert = self.enterContext(mock.patch.object(usage.notify, "send"))
        self.enterContext(mock.patch.object(usage, "refresh_cline_holds"))
        self.enterContext(mock.patch("mahler.api_credits.refresh"))
        self.enterContext(mock.patch.dict(os.environ, {"PAYLOAD": json.dumps(VALID)}, clear=False))

    def refresh(self, payload=VALID, mode=""):
        with mock.patch.dict(os.environ, {"PAYLOAD": json.dumps(payload), "MODE": mode}):
            usage.refresh_usage(self.ctx, self.projects)
        self.now += timedelta(minutes=16)
        return self.led.get_kv("agy:contract:status:personal")

    def test_scheduled_status_latch_and_sanitization(self):
        renamed = copy.deepcopy(VALID)
        renamed["command"]["data"]["groups"][0]["name"] = "renamed-sensitive-payload"
        malformed = copy.deepcopy(VALID)
        malformed["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"] = "bad"
        missing_window = copy.deepcopy(VALID)
        missing_window["command"]["data"]["groups"][1]["buckets"].pop()
        self.assertEqual(self.refresh(), "ok")
        for payload in (renamed, malformed, missing_window, {"command": {"data": {}}}):
            self.assertEqual(self.refresh(payload), "drift")
        self.assertEqual(self.alert.call_count, 1)
        self.assertEqual(self.refresh({"error": "signed out"}), "unavailable")
        self.assertEqual(self.refresh(VALID, "exit"), "unavailable")
        self.assertTrue(self.led.get_kv("notified:agy-contract:personal"))
        self.assertEqual(self.refresh(), "ok")
        self.assertFalse(self.led.get_kv("notified:agy-contract:personal"))
        self.assertEqual(self.refresh(renamed), "drift")
        self.assertEqual(self.alert.call_count, 2)
        rows = self.led.con.execute("SELECT key, value FROM kv").fetchall()
        messages = [(call.args[1:], call.kwargs) for call in self.alert.call_args_list]
        persisted = repr([tuple(row) for row in rows]) + repr(messages)
        for secret in ("not-for-storage", "renamed-sensitive-payload", "remaining_fraction"):
            self.assertNotIn(secret, persisted)

    def test_timeout_non_json_and_output_limit_unavailable(self):
        env = {**os.environ, "MODE": "timeout"}
        self.assertEqual(platforms.probe_agy(env=env, timeout=0.1).status, "unavailable")
        env.update(MODE="", PAYLOAD="not json")
        self.assertEqual(platforms.probe_agy(env=env).status, "unavailable")
        env["PAYLOAD"] = "x" * 1000
        self.assertEqual(platforms.probe_agy(env=env, max_bytes=100).status, "unavailable")
        with mock.patch.object(platforms, "agy_exe", return_value=None):
            self.assertEqual(platforms.probe_agy(env=env).status, "unavailable")

    def test_tick_runs_check_before_schedule(self):
        order = []
        def run_pass(ctx, name, fn, **kw):
            if name in ("refresh_usage", "schedule"):
                order.append(name)
                if name == "refresh_usage":
                    fn()
                else:
                    self.assertEqual(self.led.get_kv("agy:contract:status:personal"), "ok")
        with mock.patch.object(scheduler, "run_pass", side_effect=run_pass), \
             mock.patch.object(scheduler, "_project_ok", return_value=True), \
             mock.patch.object(scheduler, "record_holds"), \
             mock.patch.object(scheduler, "relearn_due", return_value=False), \
             mock.patch.object(scheduler.capacity, "of") as capacity:
            scheduler.tick(self.ctx)
        self.assertLess(order.index("refresh_usage"), order.index("schedule"))

    def test_other_account_never_uses_personal_login(self):
        self.cfg["projects"]["x"]["accounts"] = ["work"]
        self.cfg["accounts"]["work"] = {"env": {}}
        self.cfg["platforms"]["work-agy"] = {
            "kind": "agy", "account": "work", "enabled": True, "pool": "Gemini Models"}
        with mock.patch.object(platforms, "probe_agy") as probe:
            usage.refresh_usage(self.ctx, [config.project_policy(self.cfg, "x")])
        probe.assert_not_called()
        self.assertEqual(self.led.get_kv("agy:contract:status:work"), "unavailable")


if __name__ == "__main__":
    unittest.main()
