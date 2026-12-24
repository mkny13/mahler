"""cline-free runs only on Cline's published free models (mahler#1507)."""

import copy
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import tests
from mahler import cline_free, config, finalize, router, scheduler
from mahler.ledger import Ledger, iso

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
URL = config.DEFAULTS["platforms"]["cline-free"]["free_models_url"]


class _Res(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def opener_for(free):
    return lambda req, timeout=None: _Res(json.dumps({"free": free}).encode())


def broken(req, timeout=None):
    raise OSError("offline")


class Base(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.clock = [NOW]
        self.led = Ledger(":memory:", clock=lambda: self.clock[0])
        self.addCleanup(self.led.close)

    def choose(self, opener, **kw):
        kw.setdefault("probe", lambda pconf, model: True)
        return cline_free.choose(self.cfg, self.led, refresh_list=True, opener=opener, **kw)


class FreeListTests(Base):
    def test_default_is_a_current_free_model_with_a_list_url(self):
        pconf = self.cfg["platforms"]["cline-free"]
        self.assertEqual(pconf["model"], "cline-free/solar-mini4")
        self.assertTrue(pconf["free_models_url"].startswith("https://api.cline.bot/"))

    def test_fetch_parses_ids_and_returns_none_when_unreachable(self):
        self.assertEqual(cline_free.fetch_free_models(URL, opener=opener_for(
            [{"id": "a/free"}, {"name": "no id"}, "b/free"])), ["a/free", "b/free"])
        self.assertIsNone(cline_free.fetch_free_models(URL, opener=broken))

    def test_list_change_switches_away_from_a_model_that_left(self):
        self.assertEqual(self.choose(opener_for([{"id": "a/free"}, {"id": "b/free"}])), "a/free")
        self.clock[0] += timedelta(hours=1)           # cache stale
        self.assertEqual(self.choose(opener_for([{"id": "b/free"}, {"id": "c/free"}])), "b/free")

    def test_unreachable_list_keeps_last_known_good_model(self):
        self.assertEqual(self.choose(opener_for([{"id": "a/free"}])), "a/free")
        self.clock[0] += timedelta(hours=1)
        self.assertEqual(self.choose(broken), "a/free")

    def test_unreachable_with_no_history_uses_configured_default(self):
        self.assertEqual(self.choose(broken), "cline-free/solar-mini4")

    def test_measurements_prefer_proven_models(self):
        rows = [{"role": "build", "size": "s", "platform": "cline-free", "model": "b/free", "effort": "",
                 "status": "good", "cost_per_success": 0.0},
                {"role": "build", "size": "s", "platform": "cline-free", "model": "a/free", "effort": "",
                 "status": "below", "cost_per_success": 0.0}]
        with mock.patch.object(cline_free.scorecard, "table", return_value=rows):
            self.assertEqual(self.choose(opener_for([{"id": "a/free"}, {"id": "b/free"},
                                                     {"id": "c/free"}])), "b/free")


class ValidationTests(Base):
    def test_new_candidate_is_probed_before_use_and_billing_one_is_rejected(self):
        seen = []

        def probe(pconf, model):
            seen.append(model)
            return model != "a/free"
        got = self.choose(opener_for([{"id": "a/free"}, {"id": "b/free"}]), probe=probe)
        self.assertEqual((got, seen), ("b/free", ["a/free", "b/free"]))
        self.assertIn("a/free", json.loads(self.led.get_kv(cline_free.REJECTED_KEY)))

    def test_validated_candidate_is_reprobed_before_each_launch(self):
        seen = []
        verdicts = {"a/free": [True, False], "b/free": [True]}

        def probe(pconf, model):
            seen.append(model)
            return verdicts[model].pop(0)

        free = opener_for([{"id": "a/free"}, {"id": "b/free"}])
        self.assertEqual(self.choose(free, probe=probe), "a/free")
        self.assertEqual(self.choose(free, probe=probe), "b/free")
        self.assertEqual(seen, ["a/free", "a/free", "b/free"])
        self.assertIn("a/free", json.loads(self.led.get_kv(cline_free.REJECTED_KEY)))

    def test_unproven_model_is_not_launched_when_probe_cannot_tell(self):
        self.assertIsNone(self.choose(opener_for([{"id": "a/free"}]), probe=lambda p, m: None))
        self.assertIsNone(cline_free.choose(self.cfg, self.led))      # no probe, no trust

    def test_failed_probe_round_is_cached_so_a_backlog_is_not_probed_per_item(self):
        calls = []

        def probe(pconf, model):
            calls.append(model)
            return None
        free = opener_for([{"id": "a/free"}, {"id": "b/free"}])
        self.assertIsNone(self.choose(free, probe=probe))
        self.assertEqual(len(calls), 2)
        for _ in range(5):                       # the rest of the backlog: no probing
            self.assertIsNone(self.choose(free, probe=probe))
        self.assertEqual(len(calls), 2)
        pconf = self.cfg["platforms"]["cline-free"]
        self.assertEqual(router.usage_state(self.led, "cline-free", pconf)[0], "hard")
        self.clock[0] += timedelta(minutes=cline_free.UNUSABLE_MINUTES + 1)
        self.assertEqual(self.choose(free, probe=lambda p, m: True), "a/free")
        self.assertNotEqual(router.usage_state(self.led, "cline-free", pconf)[0], "hard")

    def test_probe_time_per_choose_is_capped(self):
        ticks = iter([0, 0, cline_free.PROBE_BUDGET_SECONDS + 1])
        calls = []
        with mock.patch("mahler.cline_free.time.monotonic", lambda: next(ticks, 10**6)):
            got = self.choose(opener_for([{"id": "a/free"}, {"id": "b/free"}, {"id": "c/free"}]),
                              probe=lambda p, m: calls.append(m))
        self.assertIsNone(got)
        self.assertEqual(len(calls), 1)

    def probe_argv(self, pconf, stdout='{"type":"run_result"}', code=0):
        from mahler import platforms
        result = mock.Mock(stdout=stdout, stderr="", returncode=code)
        with mock.patch.object(platforms, "cline_exe", return_value="/bin/cline"), \
                mock.patch("subprocess.run", return_value=result) as run:
            verdict = platforms.probe_cline_model(pconf, "a/free")
        return run.call_args.args[0], verdict

    def test_model_probe_uses_the_configured_provider(self):
        pconf = dict(self.cfg["platforms"]["cline-free"], provider="cline")   # as live config pins it
        argv, verdict = self.probe_argv(pconf)
        self.assertIs(verdict, True)
        self.assertEqual(argv[argv.index("-P") + 1], "cline")
        self.assertEqual(argv[argv.index("-m") + 1], "a/free")
        argv, _ = self.probe_argv({k: v for k, v in pconf.items() if k != "provider"})
        self.assertNotIn("-P", argv)

    def test_login_probe_uses_the_configured_provider(self):
        from mahler import platforms
        result = mock.Mock(stdout='{"type":"run_result"}', stderr="", returncode=0)
        with mock.patch.object(platforms, "cline_exe", return_value="/bin/cline"), \
                mock.patch("subprocess.run", return_value=result) as run:
            platforms.probe_cline({"provider": "cline", "model": "a/free"})
            with_provider = run.call_args.args[0]
            platforms.probe_cline({"model": "a/free"})
            without = run.call_args.args[0]
        self.assertEqual(with_provider[with_provider.index("-P") + 1], "cline")
        self.assertNotIn("-P", without)

    def test_broken_install_is_reported_apart_from_no_free_model(self):
        from mahler import platforms
        pconf = self.cfg["platforms"]["cline-free"]
        _, verdict = self.probe_argv(pconf, "Error: Could not find the Cline CLI binary.", 1)
        self.assertEqual(verdict, platforms.CLINE_BROKEN_INSTALL)
        calls = []

        def probe(p, model):
            calls.append(model)
            return platforms.CLINE_BROKEN_INSTALL
        free = opener_for([{"id": "a/free"}, {"id": "b/free"}])
        self.assertIsNone(self.choose(free, probe=probe))
        self.assertEqual(calls, ["a/free"])           # one broken probe settles the round
        self.assertEqual(cline_free.candidates(self.led, pconf), ["a/free", "b/free"])
        self.assertTrue(cline_free.broken_install(self.led))
        state, detail = router.usage_state(self.led, "cline-free", pconf)
        self.assertEqual(state, "hard")
        self.assertIn("install is broken", detail)
        self.clock[0] += timedelta(minutes=cline_free.UNUSABLE_MINUTES + 1)
        self.assertIsNone(self.choose(free, probe=lambda p, m: None))
        self.assertFalse(cline_free.broken_install(self.led))
        self.assertIn("no free model passed",
                      router.usage_state(self.led, "cline-free", pconf)[1])

    def test_probe_detects_billing_in_json_cost(self):
        from mahler import platforms
        self.assertTrue(platforms._billed([{"usage": {"totalCost": 0.002}}]))
        self.assertFalse(platforms._billed([{"usage": {"totalCost": 0, "tokens": 5}}]))

    def test_successful_cline_log_reports_total_cost(self):
        from mahler import platforms
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "cline.jsonl")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "run_result", "finishReason": "completed",
                                     "text": "STATUS: DONE built", "totalCost": 0.25}) + "\n")
            log = platforms.read_log(path, "cline", model="a/free")
        self.assertTrue(log["ok"])
        self.assertEqual(log["cost_usd"], 0.25)


class RejectionPersistenceTests(Base):
    def test_rejection_outlasts_any_delay_while_model_stays_listed(self):
        free = opener_for([{"id": "a/free"}])
        self.choose(free)
        cline_free.reject(self.led, "a/free")
        self.clock[0] += timedelta(days=30)
        self.assertIsNone(self.choose(free))

    def test_model_that_leaves_and_returns_is_tested_afresh(self):
        self.choose(opener_for([{"id": "a/free"}]))
        cline_free.reject(self.led, "a/free")
        self.clock[0] += timedelta(hours=1)
        self.choose(opener_for([{"id": "b/free"}]))
        self.clock[0] += timedelta(hours=1)
        self.assertEqual(self.choose(opener_for([{"id": "a/free"}, {"id": "b/free"}])), "a/free")

    def test_empty_free_list_is_authoritative(self):
        self.assertIsNone(self.choose(opener_for([])))


class BilledTests(Base):
    def test_rejected_model_is_skipped_and_none_left_means_no_model(self):
        self.choose(opener_for([{"id": "a/free"}, {"id": "b/free"}]))
        cline_free.reject(self.led, "a/free")
        self.assertEqual(self.choose(opener_for([{"id": "a/free"}, {"id": "b/free"}])), "b/free")
        cline_free.reject(self.led, "b/free")
        self.assertIsNone(self.choose(opener_for([{"id": "a/free"}, {"id": "b/free"}])))

    def test_router_holds_platform_when_no_free_model_remains(self):
        pconf = self.cfg["platforms"]["cline-free"]
        self.choose(opener_for([{"id": "a/free"}]))
        self.assertEqual(router.usage_state(self.led, "cline-free", pconf)[0], "ok")
        cline_free.reject(self.led, "a/free")
        self.assertEqual(router.usage_state(self.led, "cline-free", pconf)[0], "hard")


class InsufficientBalanceTests(Base):
    def run_ended(self, free):
        self.cfg["projects"]["x"] = {"path": "/tmp", "repo": "x/y"}
        self.led.upsert_item("x", 5, state="working", priority=2, sorted_at=iso(NOW))
        self.choose(opener_for([{"id": m} for m in free]))
        rid = self.led.create_run(project="x", number=5, role="build", platform="cline-free",
                                  epoch=1, status="running", model="a/free")
        ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        return ctx, self.led.run(rid)

    def test_billing_model_is_rejected_without_a_platform_hold(self):
        ctx, run = self.run_ended(["a/free", "b/free"])
        with mock.patch.object(ctx, "ping") as ping:
            finalize._model_billed(ctx, run)
        self.assertEqual(cline_free.candidates(self.led, self.cfg["platforms"]["cline-free"]), ["b/free"])
        self.assertNotIn(router.HOLD, self.led.usage("cline-free"))
        ping.assert_not_called()

    def test_last_free_model_billing_holds_platform_and_pings(self):
        ctx, run = self.run_ended(["a/free"])
        with mock.patch.object(ctx, "ping") as ping:
            finalize._model_billed(ctx, run)
        self.assertIn(router.HOLD, self.led.usage("cline-free"))
        self.assertEqual(self.led.get_kv("hold_reason:cline-free"), "no_free_models")
        ping.assert_called_once()

    def test_audit_probes_the_list_itself_on_a_fresh_ledger(self):
        from mahler import platform_audit
        self.cfg["platforms"]["cline-free"]["enabled"] = True
        with mock.patch.object(cline_free, "fetch_free_models",
                               return_value=["other/free"]) as fetch:
            body = platform_audit.build_body(self.cfg, self.led,
                                             config.platform_audit_policy(self.cfg))
        fetch.assert_called()
        section = body.split("### Configured models flagged by availability evidence", 1)[1]
        self.assertIn("| `cline-free` | `cline-free/solar-mini4` |", section)

    def test_audit_flags_model_absent_from_free_list(self):
        from mahler import platform_audit
        self.cfg["platforms"]["cline-free"]["enabled"] = True
        self.choose(opener_for([{"id": "other/free"}]))
        body = platform_audit.build_body(self.cfg, self.led, config.platform_audit_policy(self.cfg))
        section = body.split("### Configured models flagged by availability evidence", 1)[1]
        self.assertIn("| `cline-free` | `cline-free/solar-mini4` |", section)
        self.assertIn("free list", section)


if __name__ == "__main__":
    unittest.main()
