"""refresh_usage keeps reviewer quota fresh while PRs wait in verifying (#620)."""
import copy
import io
import json
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest import mock

import tests
from mahler import config, platforms, router, scheduler, usage
from mahler.ledger import Ledger

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)


class VerifyingUsageTests(unittest.TestCase):
    def test_verifying_item_marks_review_platforms_wanted(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["routing"]["review"] = ["agy-claude"]
        cfg["projects"]["x"] = {"path": "/tmp/x", "repo": "x/y"}
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        led.upsert_item("x", 1, state="verifying", priority=2)
        ctx = scheduler.Ctx(cfg, led, dry_run=True)
        with mock.patch.object(usage, "_usage_needs_refresh", return_value=False) as needs, \
                mock.patch.object(platforms, "probe_agy", return_value={}), \
                mock.patch.object(router, "usage_state", return_value=("ok", "")):
            usage.refresh_usage(ctx, [config.project_policy(cfg, "x")])
        self.assertIn("agy-claude", {c.args[1] for c in needs.call_args_list})

    def test_pinned_opt_in_platform_is_probed_only_when_pinned(self):
        for state in ("inbox", "ready", "verifying"):
            for pin in ("kiro", None):
                with self.subTest(state=state, pin=pin):
                    cfg = copy.deepcopy(config.DEFAULTS)
                    cfg["platforms"]["kiro"]["enabled"] = True
                    for role in cfg["routing"]:
                        cfg["routing"][role] = [n for n in cfg["routing"][role] if n != "kiro"]
                    cfg["projects"]["x"] = {"path": "/tmp/x", "repo": "x/y"}
                    led = Ledger(":memory:", clock=lambda: NOW)
                    self.addCleanup(led.close)
                    led.upsert_item("x", 1, state=state, priority=2, pin=pin)
                    ctx = scheduler.Ctx(cfg, led, dry_run=True)
                    with mock.patch.object(usage, "_usage_needs_refresh",
                                           side_effect=lambda led, name, conf: name == "kiro"), \
                            mock.patch.object(platforms, "probe_agy", return_value={}), \
                            mock.patch.object(platforms, "probe_kiro", return_value=[]) as probe:
                        usage.refresh_usage(ctx, [config.project_policy(cfg, "x")])
                    if pin == "kiro":
                        probe.assert_called_once()
                    else:
                        probe.assert_not_called()

    def test_priority_project_route_platform_is_probed(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["platforms"]["kiro"]["enabled"] = True
        for role in cfg["routing"]:
            cfg["routing"][role] = [n for n in cfg["routing"][role] if n != "kiro"]
        cfg.setdefault("groups", {})["custom"] = ["kiro"]
        cfg["projects"]["x"] = {
            "path": "/tmp/x",
            "repo": "x/y",
            "account_mode": "priority",
            "accounts": ["personal"],
            "routing": {"build": ["@custom"]},
        }
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        led.upsert_item("x", 1, state="ready", priority=2)
        ctx = scheduler.Ctx(cfg, led, dry_run=True)
        with mock.patch.object(usage, "_usage_needs_refresh",
                               side_effect=lambda led, name, conf: name == "kiro"), \
                mock.patch.object(platforms, "probe_agy", return_value={}), \
                mock.patch.object(platforms, "probe_kiro", return_value=[]) as probe:
            usage.refresh_usage(ctx, [config.project_policy(cfg, "x")])
        probe.assert_called_once()

    def test_non_priority_project_without_project_route_is_not_probed(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["platforms"]["kiro"]["enabled"] = True
        for role in cfg["routing"]:
            cfg["routing"][role] = [n for n in cfg["routing"][role] if n != "kiro"]
        cfg["projects"]["x"] = {
            "path": "/tmp/x",
            "repo": "x/y",
            "account_mode": "order",
            "accounts": ["personal"],
        }
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        led.upsert_item("x", 1, state="ready", priority=2)
        ctx = scheduler.Ctx(cfg, led, dry_run=True)
        with mock.patch.object(usage, "_usage_needs_refresh",
                               side_effect=lambda led, name, conf: name == "kiro"), \
                mock.patch.object(platforms, "probe_agy", return_value={}), \
                mock.patch.object(platforms, "probe_kiro", return_value=[]) as probe:
            usage.refresh_usage(ctx, [config.project_policy(cfg, "x")])
        probe.assert_not_called()

    def test_priority_project_route_other_account_platform_is_not_probed(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["platforms"]["kiro"]["enabled"] = True
        cfg["platforms"]["kiro"]["account"] = "work"
        for role in cfg["routing"]:
            cfg["routing"][role] = [n for n in cfg["routing"][role] if n != "kiro"]
        cfg["projects"]["x"] = {
            "path": "/tmp/x",
            "repo": "x/y",
            "account_mode": "priority",
            "accounts": ["personal"],
            "routing": {"build": ["kiro"]},
        }
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        led.upsert_item("x", 1, state="ready", priority=2)
        ctx = scheduler.Ctx(cfg, led, dry_run=True)
        with mock.patch.object(usage, "_usage_needs_refresh",
                               side_effect=lambda led, name, conf: name == "kiro"), \
                mock.patch.object(platforms, "probe_agy", return_value={}), \
                mock.patch.object(platforms, "probe_kiro", return_value=[]) as probe:
            usage.refresh_usage(ctx, [config.project_policy(cfg, "x")])
        probe.assert_not_called()

class QuotaContractAlertTests(unittest.TestCase):
    """mahler#2347: the scheduled read alerts on a changed Claude or Kiro reply.
    Replies are synthetic and go through the production readers."""

    GOOD_CLAUDE = {"five_hour": {"utilization": 10, "resets_at": None},
                   "seven_day": {"utilization": 20, "resets_at": None}}
    GOOD_KIRO = "Credits (5 of 50 covered in plan)"
    SECRET = "sensitive-reply-content"

    def setUp(self):
        self.now = NOW
        self.led = Ledger(":memory:", clock=lambda: self.now)
        self.addCleanup(self.led.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["platforms"]["kiro"]["enabled"] = True
        self.cfg["projects"]["x"] = {"path": "/tmp/x", "repo": "x/y"}
        self.led.upsert_item("x", 1, state="ready", priority=2)
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=True)
        self.projects = [config.project_policy(self.cfg, "x")]
        self.send = self.enterContext(mock.patch.object(usage.notify, "send"))
        self.enterContext(mock.patch.object(usage, "refresh_cline_holds"))
        self.enterContext(mock.patch("mahler.api_credits.refresh"))
        self.enterContext(mock.patch.object(router, "peak_state", return_value=(False, None)))
        self.enterContext(mock.patch.object(platforms, "probe_agy",
                                            return_value=platforms.AgyUsage()))
        self.enterContext(mock.patch.object(platforms, "claude_oauth_status", return_value="ok"))
        self.token = self.enterContext(
            mock.patch.object(platforms, "claude_oauth_token", return_value="tok"))
        self.probe_claude = self.enterContext(
            mock.patch.object(platforms, "probe_claude", return_value=[]))
        self.kiro_exe = self.enterContext(
            mock.patch.object(platforms, "kiro_exe", return_value="/app/kiro-cli"))

    def refresh(self, names, reply=None, error=None, returncode=0):
        """One scheduled read of `names` only, past Kiro's 6-hour throttle."""
        self.now += timedelta(minutes=361)
        self.cfg["routing"] = {role: list(names) for role in self.cfg["routing"]}
        if names[0] == "kiro":
            stdout = json.dumps({"type": "runFinished", "data": {"finalText": reply}})
            patch = mock.patch.object(
                platforms.subprocess, "run", side_effect=error,
                return_value=mock.Mock(returncode=returncode, stdout=stdout))
        else:
            # a fresh response per request: peers of one login each read
            patch = mock.patch(
                "urllib.request.urlopen",
                side_effect=error or (lambda *a, **k: io.BytesIO(json.dumps(reply).encode())))
        with patch:
            usage.refresh_usage(self.ctx, self.projects)

    def drift_reply(self, service):
        if service == "claude":
            return {"five_hour": {"utilization": self.SECRET}}
        return f"Plan changed: {self.SECRET}"

    def check_latch(self, service, good):
        names = [service]
        bad = self.drift_reply(service)
        status = lambda: self.led.get_kv(f"{service}:contract:status:personal")
        self.refresh(names, bad)
        self.assertEqual(status(), "drift")
        self.send.assert_not_called()
        self.refresh(names, bad)
        self.send.assert_called_once()
        self.refresh(names, bad)
        self.send.assert_called_once()
        self.refresh(names, good)
        self.assertEqual(status(), "ok")
        self.refresh(names, bad)
        self.assertEqual(self.send.call_count, 1)
        self.refresh(names, bad)
        self.assertEqual(self.send.call_count, 2)
        for call in self.send.call_args_list:
            self.assertEqual(call.kwargs.get("priority", "default"), "default")
            self.assertIn("personal", call.args[1])
            self.assertIn(service, call.args[1].lower())
            self.assertNotIn(self.SECRET, repr(call))
            self.assertNotIn("utilization", repr(call))

    def test_claude_alerts_on_second_drift_once_and_again_after_recovery(self):
        self.check_latch("claude", self.GOOD_CLAUDE)

    def test_kiro_alerts_on_second_drift_once_and_again_after_recovery(self):
        self.check_latch("kiro", self.GOOD_KIRO)

    def test_peers_sharing_a_login_count_one_drift_per_read(self):
        peers = [n for n in usage.quota_peers(self.cfg, "claude")
                 if self.cfg["platforms"][n].get("kind") == "claude"]
        self.assertGreater(len(peers), 1)
        self.refresh(peers, self.drift_reply("claude"))
        self.send.assert_not_called()
        self.refresh(peers, self.drift_reply("claude"))
        self.send.assert_called_once()

    def test_unavailable_neither_alerts_nor_resets(self):
        down = urllib.error.URLError("down")
        http = urllib.error.HTTPError("u", 401, "x", {}, io.BytesIO(b""))
        self.addCleanup(http.close)
        for _ in range(2):
            self.refresh(["claude"], error=down)
            self.refresh(["claude"], error=http)
            self.refresh(["kiro"], self.GOOD_KIRO, returncode=1)
            self.refresh(["kiro"], "Not logged in")
        self.token.return_value = None
        self.refresh(["claude"], self.GOOD_CLAUDE)
        self.kiro_exe.return_value = None
        self.refresh(["kiro"], self.GOOD_KIRO)
        self.send.assert_not_called()
        for service in ("claude", "kiro"):
            self.assertEqual(
                self.led.get_kv(f"{service}:contract:status:personal"), "unavailable")
        self.token.return_value, self.kiro_exe.return_value = "tok", "/app/kiro-cli"
        self.refresh(["claude"], self.drift_reply("claude"))
        self.refresh(["claude"], error=down)
        self.send.assert_not_called()
        self.refresh(["claude"], self.drift_reply("claude"))
        self.send.assert_called_once()

    def test_drifted_readings_are_never_recorded(self):
        self.refresh(["claude"], {"five_hour": {"utilization": True},
                                  "seven_day": {"utilization": 20}})
        self.assertEqual(self.led.usage("claude"), {})
        self.probe_claude.assert_called_once()      # the existing fallback
        self.refresh(["kiro"], "Credits (99 of 50 covered in plan)")
        self.assertEqual(self.led.usage("kiro"), {})

    def test_claude_drift_falls_back_to_the_probe_reading(self):
        self.probe_claude.return_value = [("5h", 33.0, None)]
        self.refresh(["claude"], self.drift_reply("claude"))
        self.assertEqual(self.led.usage("claude")["5h"]["used_pct"], 33.0)
        self.assertEqual(self.led.get_kv("claude:contract:status:personal"), "drift")


if __name__ == "__main__":
    unittest.main()
