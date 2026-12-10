"""Owner-facing console text: cached model output, template fallback (mahler#2047)."""
import io
import json
import threading
import unittest
from datetime import datetime, timezone
from unittest import mock

from mahler import api_credits, config, redact
from mahler.console import live_text, page, state
from mahler.ledger import Ledger
from tests.test_serve import make_cfg

SECRET = "sk-ant-api03-SEEDEDSECRETVALUE1234567890"
TRANSCRIPT = "RAW-TRANSCRIPT-LINE assistant said hello"


def make_led():
    led = Ledger(":memory:", thread_safe=True)
    led.upsert_item("mahler", 9, title="Needs you item", state="needs_you",
                    issue_body=TRANSCRIPT, priority=1)
    led.set_kv("console-comment:mahler#9", TRANSCRIPT)
    return led


def facts_of(led, cfg=None):
    s = state.build(cfg or make_cfg(), led)
    return s, live_text.collect(s)


class TemplateTests(unittest.TestCase):
    def test_every_kind_has_deterministic_template(self):
        samples = {
            live_text.RUNNING_HEADLINE: {"runs": [{"ref": "a#1"}], "idle": None},
            live_text.CAPACITY_HEADLINE: {"line": "2 of 3 platforms available."},
            live_text.NEEDS_WHAT: {"title": "T"},
            live_text.NEEDS_WHY: {"question": "Which?"},
            live_text.BOTTLENECK: {"text": "Paused."},
        }
        self.assertEqual(set(samples), set(live_text.KINDS))
        for kind, facts in samples.items():
            self.assertTrue(live_text.template(kind, facts))
            self.assertEqual(live_text.template(kind, facts), live_text.template(kind, dict(facts)))

    def test_valid_text_rejects_malformed(self):
        for bad in ("", None, "x" * 500, "<b>hi</b>", "**bold**", "key " + SECRET, 7):
            self.assertIsNone(live_text.valid_text(bad), bad)
        self.assertEqual(live_text.valid_text("  A plain\nsentence. "), "A plain sentence.")


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.led = make_led()
        self.addCleanup(self.led.close)

    def test_render_uses_templates_and_never_calls_provider(self):
        gen = mock.Mock()
        s = state.build(make_cfg(), self.led)
        gen.assert_not_called()
        self.assertTrue(s["running_headline"])
        self.assertTrue(s["capacity_headline"])
        self.assertEqual(s["needs"][0]["what"], "\u201cNeeds you item\u201d is waiting for your answer.")
        self.assertTrue(s["needs"][0]["why"])

    def test_cached_text_is_used_and_changed_facts_miss(self):
        s, slots = facts_of(self.led)
        kind, facts, _ = next(x for x in slots if x[0] == live_text.NEEDS_WHY)
        self.assertTrue(live_text.store(self.led, kind, facts, "It needs a decision."))
        self.assertEqual(state.build(make_cfg(), self.led)["needs"][0]["why"],
                         "It needs a decision.")
        self.assertNotEqual(live_text.input_hash(kind, facts),
                            live_text.input_hash(kind, dict(facts, question="Other?")))

    def test_cached_copy_reaches_owner_in_both_layouts(self):
        self.led.set_kv("paused", "1")
        _, slots = facts_of(self.led)
        copy = {kind: f"Generated {kind.replace('_', ' ')}." for kind in live_text.KINDS}
        self.assertEqual({kind for kind, _, _ in slots}, set(live_text.KINDS))
        for kind, facts, _ in slots:
            self.assertTrue(live_text.store(self.led, kind, facts, copy[kind]))
        for scope in (None, "mahler"):
            s = state.build(make_cfg(), self.led, project_scope=scope)
            routes = (
                [("desktop", "needs"), ("phone", "needs"),
                 ("desktop", "overview"), ("phone", "overview")]
                if scope else
                [("desktop", "needs"), ("phone", "needs"),
                 ("desktop", "capacity"), ("phone", "capacity"),
                 ("desktop", "running"), ("phone", "running")]
            )
            for layout, section in routes:
                kinds = ([live_text.NEEDS_WHAT, live_text.NEEDS_WHY]
                         if section in ("needs", "overview") else
                         [live_text.CAPACITY_HEADLINE] if section in ("capacity",) else
                         [live_text.RUNNING_HEADLINE, live_text.BOTTLENECK])
                with self.subTest(scope=scope, layout=layout, section=section):
                    rendered = page.app(s, layout, view=section, tab=section)
                    for kind in kinds:
                        self.assertIn(copy[kind], rendered)

    def test_template_why_remains_visible_without_cached_copy(self):
        s = state.build(make_cfg(), self.led)
        s["needs"][0]["question"] = "Which option should we use?"
        live_text.apply(s, self.led)
        for layout, section in (("desktop", "needs"), ("phone", "needs")):
            with self.subTest(layout=layout):
                rendered = page.app(s, layout, view=section, tab=section)
                self.assertIn("Needs you item", rendered)
                self.assertIn("Which option should we use?", rendered)

    def test_bottleneck_copy_keeps_reason_controls_and_details(self):
        s = state.build(make_cfg(), self.led)
        s["idle"] = {"headline": "Paused.", "reasons": [{
            "text": "Original reason.", "countdown": "5m", "act": "resume",
            "action": "Resume", "items": [
                {"ref": "mahler#9", "title": "Held item", "url": "https://example.test/9"}],
        }]}
        live_text.apply(s, self.led)
        s["bottlenecks"][0]["text"] = "Generated bottleneck & explanation."
        for phone in (False, True):
            with self.subTest(phone=phone):
                rendered = page._idle(s, phone)
                self.assertIn("Generated bottleneck &amp; explanation.", rendered)
                self.assertNotIn("Original reason.", rendered)
                for detail in ('data-act="resume"', "5m", "Held item", "https://example.test/9"):
                    self.assertIn(detail, rendered)

    def test_running_headline_is_visible_during_active_runs(self):
        self.led.upsert_item("mahler", 5, title="Working", state="working")
        self.led.create_run(project="mahler", number=5, role="build",
                            platform="cline-free", epoch=1)
        s, slots = facts_of(self.led)
        kind, facts, _ = next(x for x in slots if x[0] == live_text.RUNNING_HEADLINE)
        self.assertTrue(live_text.store(self.led, kind, facts, "Work is in progress."))
        s = state.build(make_cfg(), self.led)
        self.assertIsNone(s["idle"])
        for layout in ("desktop", "phone"):
            with self.subTest(layout=layout):
                self.assertIn("Work is in progress.",
                              page.app(s, layout, view="running", tab="running"))

    def test_redaction_keeps_secrets_and_transcripts_out(self):
        self.led.upsert_item("mahler", 10, title=f"Fix {SECRET}", state="needs_you", priority=1)
        s, slots = facts_of(self.led)
        for kind, facts, _ in slots:
            blob = live_text.canonical(kind, facts) + live_text.prompt(kind, facts)
            self.assertNotIn(SECRET, blob)
            self.assertNotIn("SEEDEDSECRETVALUE", blob)
            self.assertNotIn("RAW-TRANSCRIPT", blob)
            self.assertNotIn(SECRET, live_text.cache_key(kind, live_text.input_hash(kind, facts)))


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.led = make_led()
        self.addCleanup(self.led.close)
        self.cfg = make_cfg()

    def worker(self, generate):
        return live_text.Worker(self.led, lambda: self.cfg, generate, state.build)

    def test_blocked_generation_does_not_block_render_then_caches(self):
        gate, entered, calls = threading.Event(), threading.Event(), []

        def generate(prompt):
            calls.append(prompt)
            entered.set()
            gate.wait(10)
            return "A model sentence."
        w = self.worker(generate)
        t = threading.Thread(target=w.run_once)
        t.start()
        self.assertTrue(entered.wait(5))
        n = len(calls)
        s = state.build(self.cfg, self.led)             # returns while provider blocked
        self.assertEqual(s["needs"][0]["what"], "\u201cNeeds you item\u201d is waiting for your answer.")
        self.assertEqual(len(calls), n)
        gate.set()
        t.join(10)
        self.assertEqual(state.build(self.cfg, self.led)["capacity_headline"], "A model sentence.")
        before = len(calls)
        self.assertEqual(w.run_once(), 0)               # unchanged hashes: no second call
        self.assertEqual(len(calls), before)

    def test_unchanged_facts_one_call_per_hash(self):
        calls = []
        w = self.worker(lambda p: calls.append(p) or "Fine.")
        w.run_once()
        first = len(calls)
        w.run_once()
        self.assertEqual(len(calls), first)

    def test_failures_leave_templates_and_back_off(self):
        calls = []

        def boom(p):
            calls.append(p)
            raise RuntimeError("HTTP 500")
        w = self.worker(boom)
        self.assertEqual(w.run_once(), 0)
        n = len(calls)
        w.run_once()
        self.assertEqual(len(calls), n)                 # backed off
        self.assertEqual(state.build(self.cfg, self.led)["needs"][0]["what"], "\u201cNeeds you item\u201d is waiting for your answer.")

    def test_unavailable_stops_the_pass(self):
        calls = []

        def spent(p):
            calls.append(p)
            raise live_text.Unavailable("spent")
        self.assertEqual(self.worker(spent).run_once(), 0)
        self.assertEqual(len(calls), 1)

    def test_malformed_output_is_not_stored(self):
        w = self.worker(lambda p: "<script>x</script>")
        self.assertEqual(w.run_once(), 0)
        self.assertEqual(self.led.q("SELECT 1 FROM kv WHERE key LIKE 'console-text:%'"), [])

    def test_stored_text_and_logs_exclude_secret(self):
        w = self.worker(lambda p: f"Use {SECRET} now")
        self.assertEqual(w.run_once(), 0)

    def test_shutdown_joins_thread_and_closes_generator(self):
        closed = []
        gen = mock.Mock(side_effect=live_text.Unavailable("x"))
        gen.close = lambda: closed.append(1)
        w = live_text.Worker(self.led, lambda: self.cfg, gen, state.build,
                             interval=0.01, initial_delay=0)
        w.start()
        w.close()
        self.assertFalse(w.thread.is_alive())
        self.assertEqual(closed, [1])


class GeneratorTests(unittest.TestCase):
    """GatewayGenerator against the real metered gateway with a stubbed upstream."""

    def test_no_platform_or_no_key_is_unavailable(self):
        gen = live_text.GatewayGenerator(make_cfg, ":memory:", lambda: datetime.now(timezone.utc))
        with self.assertRaises(live_text.Unavailable):
            gen("hi")

    def test_console_token_reserves_and_settles_and_personal_is_refused(self):
        from tests.test_api_credits import FakeUpstream, make_gateway, MESSAGE, Clock
        led = Ledger(":memory:", thread_safe=True,
                     clock=Clock(datetime(2026, 10, 20, tzinfo=timezone.utc)))
        self.addCleanup(led.close)
        grant = {"id": "g1", "ceiling_usd": 20.0, "end": datetime(2026, 11, 15, tzinfo=timezone.utc)}
        gw = make_gateway(led, grant)
        gw.discussion_ready = lambda auth: auth["account"] == "work"
        with self.assertRaises(ValueError):
            gw.tokens.register_console_text("personal")
        token = gw.tokens.register_console_text("work")
        status, _, _ = gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                 json.dumps(MESSAGE).encode())
        self.assertEqual(status, 200)
        rows = led.q("SELECT status, attempt_key FROM credit_reservations")
        self.assertEqual([r["status"] for r in rows], ["settled"])
        self.assertTrue(rows[0]["attempt_key"].startswith("console-text:"))
        gw.tokens.revoke_discussion(token)
        self.assertEqual(gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                   json.dumps(MESSAGE).encode())[0], 401)

    def test_spent_pool_releases_nothing_and_refuses(self):
        from tests.test_api_credits import make_gateway, MESSAGE, Clock
        led = Ledger(":memory:", thread_safe=True,
                     clock=Clock(datetime(2026, 10, 20, tzinfo=timezone.utc)))
        self.addCleanup(led.close)
        gw = make_gateway(led, None)
        gw.discussion_ready = lambda auth: True
        token = gw.tokens.register_console_text("work")
        self.assertEqual(gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                   json.dumps(MESSAGE).encode())[0], 402)
        self.assertEqual(led.q("SELECT 1 FROM credit_reservations"), [])


if __name__ == "__main__":
    unittest.main()
