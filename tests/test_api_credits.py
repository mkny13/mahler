"""Team-plan Claude API credits (DESIGN D41, mahler#903).

No real keychain, network or ~/.mahler: subprocess and urllib are faked, the
ledger is in memory and config comes from a temporary TOML file.
"""
import functools
import http.client
import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

import tests
from mahler import api_credits, config, finalize, model_availability, platforms, redact, router, runner
from mahler.ledger import Ledger, iso

UTC = timezone.utc


def _no_real_calls(*a, **k):
    raise AssertionError("tests must never use the real keychain, network or gateway")


_GUARDS = []


def setUpModule():
    # Belt and braces: anything not explicitly faked fails instead of reaching
    # the real login keychain or api.anthropic.com, or starting a real gateway.
    for target in (mock.patch.object(api_credits.subprocess, "run", _no_real_calls),
                   mock.patch.object(api_credits, "_spawn_gateway", _no_real_calls),
                   mock.patch.object(api_credits.urllib.request, "urlopen", _no_real_calls)):
        target.start()
        _GUARDS.append(target)


def tearDownModule():
    while _GUARDS:
        _GUARDS.pop().stop()

BASE_TOML = """
[accounts.work]
env = {}
routing = { build = ["work-claude-api", "work-cline"] }

[platforms.work-claude-api]
from = "claude-api"
account = "work"
enabled = true

[platforms.work-cline]
from = "cline-free"
account = "work"

[api_credits]
enabled = true
pool_usd = 260
allowance_usd = 20
cycle_anchor_day = 15
safety_margin_usd = 10
run_reserve_usd = 5
workspace_id = "wrkspc_mahler"
api_key_expires = "2027-10-16"
admin_key_expires = "2027-10-16"

[[api_credits.grants]]
granted_at = "2026-09-15"
expires_at = "2026-10-15T00:00:00Z"
pool_usd = 260

[[api_credits.grants]]
granted_at = "2026-10-15"
expires_at = "2026-11-15T00:00:00Z"
pool_usd = 260

[[api_credits.grants]]
granted_at = "2026-11-15"
expires_at = "2026-12-15T00:00:00Z"
pool_usd = 260

[projects.personal-only]
enabled = false

[projects.work-only]
enabled = false
account = "work"
"""


def load(extra="", base=BASE_TOML):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "config.toml")
        with open(path, "w") as fh:
            fh.write(base + extra)
        return config.load(path)


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Ctx:
    def __init__(self, cfg, led):
        self.cfg, self.led, self.dry_run = cfg, led, False
        self.lines, self.pings = [], []
        self.burst_lines = None

    def say(self, msg):
        self.lines.append(msg)

    def ping(self, title, message="", project=None, number=None, priority="default",
             tags="", console=False):
        self.pings.append((title, message, priority))

    def policy(self, project):
        return config.project_policy(self.cfg, project)


def security(stdout="", stderr="", code=0):
    """A fake `security` subprocess.run that records its argv."""
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        assert kw.get("stdin") == subprocess.DEVNULL     # never waits on a prompt
        return subprocess.CompletedProcess(argv, code, stdout, stderr)
    run.calls = calls
    return run


def keys(api="sk-ant-api03-WORKSPACEKEYxxxxxxxxxxxx", admin="sk-ant-admin01-ADMINKEYxxxxxxxxxxxx"):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        service = argv[argv.index("-s") + 1]
        secret = admin if "admin" in service else api
        return subprocess.CompletedProcess(argv, 0, secret + "\n", "")
    run.calls = calls
    return run


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def opener_for(pages, record=None):
    """Serve cost_report pages in order (and 200 for /v1/models)."""
    pages = list(pages)

    def opener(req, timeout=None):
        if record is not None:
            record.append(req)
        if req.full_url.startswith(api_credits.MODELS_URL):
            return FakeResponse(b'{"data": []}')
        page = pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return FakeResponse(json.dumps(page).encode())
    return opener


def page(amounts, has_more=False, next_page=None, ws="wrkspc_mahler"):
    return {"data": [{"starting_at": "2026-10-15T00:00:00Z", "ending_at": "2026-10-16T00:00:00Z",
                      "results": [{"currency": "USD", "amount": a, "workspace_id": w}
                                  for a, w in amounts]}],
            "has_more": has_more, "next_page": next_page}


class Base(unittest.TestCase):
    NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)   # cycle 10-15 → 11-15

    def setUp(self):
        self.cfg = load()
        self.clock = Clock(self.NOW)
        self.led = Ledger(":memory:", clock=self.clock)
        self.addCleanup(self.led.close)
        self.ctx = Ctx(self.cfg, self.led)
        self.name = "work-claude-api"
        self.pconf = self.cfg["platforms"][self.name]
        self.group = self.pconf["credit_pool"]["group"]

    def key_ok(self):
        self.led.set_kv(f"api_credits:key:{self.group}",
                        json.dumps({"status": "ok", "at": iso(self.led.now())}))

    def org(self, org_usd, ws_usd=0.0, age=timedelta(minutes=1), start=None):
        start = start or api_credits.cycle_bounds(self.led.now(), 15)[0]
        self.led.set_kv(f"api_credits:cost:{self.group}", json.dumps({
            "fetched_at": iso(self.led.now() - age), "cycle_start": iso(start),
            "org_usd": org_usd, "workspace_usd": ws_usd}))

    def spent(self, cost, started=None, status="ended", outcome="DONE"):
        rid = self.led.create_run(project="work-only", number=1, role="build",
                                  platform=self.name, status=status, epoch=0,
                                  started_at=iso(started or self.led.now() - timedelta(hours=1)))
        self.led.update_run(rid, cost_usd=cost, outcome=outcome)
        return rid

    def state(self):
        return router.usage_state(self.led, self.name, self.pconf)


class GrantModelTests(unittest.TestCase):
    """Confirmed grants (D41 step 3): spending is authorized only inside a
    grant Mike has actually seen in Console — never inferred from
    cycle_anchor_day/time, which are forecast-only."""

    def test_current_grant_picks_the_window_containing_now(self):
        pol = {"pool_usd": 100.0, "grants": [
            {"granted_at": "2026-10-09", "expires_at": "2026-10-15T00:00:00Z"},
            {"granted_at": "2026-10-15", "expires_at": "2026-11-15T00:00:00Z", "pool_usd": 300.0}]}
        g = api_credits.current_grant(pol, datetime(2026, 10, 20, tzinfo=UTC))
        self.assertEqual(g["id"], "2026-10-15")
        self.assertEqual(g["pool_usd"], 300.0)
        self.assertEqual(g["start"], datetime(2026, 10, 15, tzinfo=UTC))

    def test_an_unlisted_date_gets_a_synthesized_grant(self):
        pol = {"pool_usd": 100.0, "grants": [
            {"granted_at": "2026-10-09", "expires_at": "2026-10-15T00:00:00Z"}]}
        g = api_credits.current_grant(pol, datetime(2026, 12, 1, tzinfo=UTC))
        self.assertEqual((g["source"], g["id"]), ("synthesized", "2026-11-15"))
        g = api_credits.current_grant({"pool_usd": 1.0, "grants": []},
                                      datetime(2026, 10, 10, tzinfo=UTC))
        self.assertEqual((g["source"], g["pool_usd"]), ("synthesized", 300.0))

    def test_grant_falls_back_to_the_pool_default_price(self):
        pol = {"pool_usd": 260.0, "grants": [
            {"granted_at": "2026-10-09", "expires_at": "2026-10-15T00:00:00Z"}]}
        g = api_credits.current_grant(pol, datetime(2026, 10, 10, tzinfo=UTC))
        self.assertEqual(g["pool_usd"], 260.0)

    def test_date_only_boundaries_floor_to_utc_midnight(self):
        self.assertEqual(api_credits.parse_grant_dt("2026-10-09"),
                         datetime(2026, 10, 9, tzinfo=UTC))
        self.assertEqual(api_credits.parse_grant_dt("2026-10-09T20:00:00Z"),
                         datetime(2026, 10, 9, 20, tzinfo=UTC))

    def test_validate_grants_requires_a_list_of_tables(self):
        with self.assertRaisesRegex(ValueError, "must be a list"):
            api_credits.validate_grants({"granted_at": "x"})
        with self.assertRaisesRegex(ValueError, "must be tables"):
            api_credits.validate_grants(["not-a-table"])

    def test_validate_grants_requires_both_dates(self):
        with self.assertRaisesRegex(ValueError, "need granted_at and expires_at"):
            api_credits.validate_grants([{"granted_at": "2026-10-09"}])

    def test_validate_grants_rejects_bad_ordering(self):
        with self.assertRaisesRegex(ValueError, "expires_at must be after granted_at"):
            api_credits.validate_grants([{"granted_at": "2026-10-15", "expires_at": "2026-10-09"}])

    def test_validate_grants_rejects_overlap(self):
        with self.assertRaisesRegex(ValueError, "must not overlap"):
            api_credits.validate_grants([
                {"granted_at": "2026-10-09", "expires_at": "2026-10-20T00:00:00Z"},
                {"granted_at": "2026-10-15", "expires_at": "2026-11-15T00:00:00Z"}])

    def test_validate_grants_accepts_back_to_back_non_overlapping_windows(self):
        self.assertIsNone(api_credits.validate_grants([
            {"granted_at": "2026-10-09", "expires_at": "2026-10-15T00:00:00Z"},
            {"granted_at": "2026-10-15", "expires_at": "2026-11-15T00:00:00Z"}]))

    def test_validate_grants_rejects_unknown_fields_and_bad_pool(self):
        with self.assertRaisesRegex(ValueError, "unknown fields"):
            api_credits.validate_grants([{"granted_at": "2026-10-09", "expires_at": "2026-10-15",
                                          "extra": 1}])
        with self.assertRaisesRegex(ValueError, "positive number"):
            api_credits.validate_grants([{"granted_at": "2026-10-09", "expires_at": "2026-10-15",
                                          "pool_usd": -5}])


class PricingTests(unittest.TestCase):
    MESSAGE = {"model": "claude-sonnet-5-5", "max_tokens": 100,
              "messages": [{"role": "user", "content": "hi there"}]}

    def test_estimate_scales_with_model_and_max_tokens(self):
        cheap = api_credits.estimate_request_cost(self.MESSAGE, api_credits.MODEL_PRICING, 8192)
        pricier = api_credits.estimate_request_cost(
            {**self.MESSAGE, "model": "claude-opus-5"}, api_credits.MODEL_PRICING, 8192)
        bigger = api_credits.estimate_request_cost(
            {**self.MESSAGE, "max_tokens": 10000}, api_credits.MODEL_PRICING, 20000)
        self.assertGreater(pricier, cheap)
        self.assertGreater(bigger, cheap)

    def test_estimate_counts_tools_and_tool_results_not_just_text(self):
        # The Agent SDK sends ~76 KB of tool schemas, and tool results carry
        # file contents: a text-only estimate under-reserved them (mahler#918).
        base = api_credits.estimate_request_cost(self.MESSAGE, api_credits.MODEL_PRICING, 8192)
        blob = "x" * 50_000
        with_tools = {**self.MESSAGE, "tools": [{"name": "Read", "description": blob,
                                                 "input_schema": {"type": "object"}}]}
        with_result = {**self.MESSAGE, "messages": self.MESSAGE["messages"] + [
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                          "content": [{"type": "text", "text": blob}]}]}]}
        floor = 50_000 * api_credits.MODEL_PRICING["claude-sonnet-5-5"]["input"] / 1_000_000
        for body in (with_tools, with_result):
            with self.subTest(keys=sorted(body)):
                self.assertGreaterEqual(
                    api_credits.estimate_request_cost(body, api_credits.MODEL_PRICING, 8192)
                    - base, floor * 0.99)

    def test_estimate_rejects_missing_model(self):
        bad = {k: v for k, v in self.MESSAGE.items() if k != "model"}
        with self.assertRaises(ValueError):
            api_credits.estimate_request_cost(bad, api_credits.MODEL_PRICING, 8192)

    def test_estimate_rejects_missing_or_non_positive_max_tokens(self):
        for bad in ({k: v for k, v in self.MESSAGE.items() if k != "max_tokens"},
                   {**self.MESSAGE, "max_tokens": 0}, {**self.MESSAGE, "max_tokens": -1},
                   {**self.MESSAGE, "max_tokens": True}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                api_credits.estimate_request_cost(bad, api_credits.MODEL_PRICING, 8192)

    def test_estimate_rejects_max_tokens_over_the_ceiling(self):
        with self.assertRaisesRegex(ValueError, "exceeds the approved ceiling"):
            api_credits.estimate_request_cost({**self.MESSAGE, "max_tokens": 9000},
                                              api_credits.MODEL_PRICING, 8192)

    def test_price_usage_matches_hand_computed_cost(self):
        price = api_credits.MODEL_PRICING["claude-sonnet-5-5"]
        usage = {"input_tokens": 1_000_000, "output_tokens": 1_000_000,
                "cache_creation_input_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000}
        cost = api_credits.price_usage(usage, api_credits.MODEL_PRICING, "claude-sonnet-5-5")
        self.assertEqual(cost, round(price["input"] + price["output"] + price["cache_write"]
                                     + price["cache_read"], 6))

    def test_price_usage_rejects_malformed_usage(self):
        with self.assertRaises(ValueError):
            api_credits.price_usage("nope", api_credits.MODEL_PRICING, "claude-sonnet-5-5")

    def test_model_pricing_override_merges_with_builtin(self):
        merged = api_credits.model_pricing({"model_pricing": {"claude-sonnet-5-5": {"output": 1.0}}})
        self.assertEqual(merged["claude-sonnet-5-5"]["output"], 1.0)
        self.assertEqual(merged["claude-sonnet-5-5"]["input"],
                         api_credits.MODEL_PRICING["claude-sonnet-5-5"]["input"])

    def test_stream_usage_takes_the_max_per_field_across_events(self):
        raw = (b'data: {"usage": {"output_tokens": 5}}\n'
              b'data: {"usage": {"output_tokens": 40, "input_tokens": 100}}\n'
              b'data: [DONE]\n')
        self.assertEqual(api_credits.parse_stream_usage(raw),
                         {"output_tokens": 40, "input_tokens": 100})

    def test_stream_usage_reads_usage_nested_under_message(self):
        raw = b'data: {"type":"message_start","message":{"usage":{"input_tokens":500}}}\n'
        self.assertEqual(api_credits.parse_stream_usage(raw), {"input_tokens": 500})

    def test_stream_usage_with_no_usage_event_is_none(self):
        self.assertIsNone(api_credits.parse_stream_usage(b'data: {"type":"ping"}\n'))
        self.assertIsNone(api_credits.parse_stream_usage(b'not even sse\n'))


class FakeUpstream:
    """A stand-in for http.client.HTTPSConnection, scripted per test."""

    def __init__(self, status, body, headers=None, raises=None):
        self.status, self.body, self.headers, self.raises = status, body, headers or {}, raises
        self.sent = None

    def request(self, method, path, body=None, headers=None):
        if self.raises:
            raise self.raises
        self.sent = {"method": method, "path": path, "body": body, "headers": headers}

    def getresponse(self):
        return self

    def read(self):
        return self.body

    def getheaders(self):
        return list(self.headers.items())

    def close(self):
        pass


MESSAGE = {"model": "claude-sonnet-5-5", "max_tokens": 100,
          "messages": [{"role": "user", "content": "hi there"}]}


def make_gateway(led, grant=None, upstream=None, allowed_models=("claude-sonnet-5-5",),
                 max_output_tokens=8192, pricing=None, real_key="sk-ant-api03-REALKEYxxxxxxxx",
                 group="g"):
    conn = upstream if upstream is not None else FakeUpstream(
        200, json.dumps({"usage": {"input_tokens": 100, "output_tokens": 50}}).encode())
    gw = api_credits.Gateway(led, group, lambda: grant, pricing or api_credits.MODEL_PRICING,
                             allowed_models, max_output_tokens, real_key,
                             connect=lambda: conn, ping=lambda *a, **k: gw.pings.append((a, k)))
    gw.pings = []
    gw.upstream = conn
    return gw


class GatewayTests(unittest.TestCase):
    """The harness's enforceable hook (D41 step 2): the only thing that ever
    holds the real workspace key, reserving before forwarding."""

    def setUp(self):
        self.led = Ledger(":memory:", clock=Clock(datetime(2026, 10, 20, tzinfo=UTC)))
        self.addCleanup(self.led.close)
        self.grant = {"id": "grant-a", "ceiling_usd": 20.0,
                     "end": datetime(2026, 11, 15, tzinfo=UTC)}

    def test_concurrent_handlers_share_one_ledger_connection_safely(self):
        """Handler threads share one connection: unserialised, two at once
        hit "cannot start a transaction within a transaction" (mahler#918)."""
        import threading
        led = Ledger(":memory:", thread_safe=True, clock=self.led.now)
        self.addCleanup(led.close)
        gw = make_gateway(led, self.grant)
        token = gw.register(1)
        start, errors, statuses = threading.Barrier(8), [], []

        def call():
            start.wait()
            try:
                statuses.append(gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                          json.dumps(MESSAGE).encode())[0])
            except Exception as e:      # noqa: BLE001 - the failure under test
                errors.append(e)
        threads = [threading.Thread(target=call) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(statuses, [200] * 8)
        rows = led.q("SELECT status FROM credit_reservations")
        self.assertEqual([r["status"] for r in rows], ["settled"] * 8)

    def test_denies_unsupported_methods_and_paths(self):
        gw = make_gateway(self.led, self.grant)
        self.assertEqual(gw.handle("GET", "/v1/messages", {}, b"")[0], 404)
        self.assertEqual(gw.handle("POST", "/v1/models", {}, b"{}")[0], 404)
        self.assertEqual(gw.handle("POST", "/", {}, b"")[0], 404)

    def test_denies_an_unrecognized_local_token(self):
        gw = make_gateway(self.led, self.grant)
        status, _, _ = gw.handle("POST", "/v1/messages", {"x-api-key": "wrong"},
                                 json.dumps(MESSAGE).encode())
        self.assertEqual(status, 401)

    def test_revoked_token_is_refused(self):
        gw = make_gateway(self.led, self.grant)
        token = gw.register(1)
        gw.revoke(1)
        status, _, _ = gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                 json.dumps(MESSAGE).encode())
        self.assertEqual(status, 401)

    def test_denies_a_model_outside_the_allow_list(self):
        gw = make_gateway(self.led, self.grant)
        token = gw.register(1)
        status, _, body = gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                    json.dumps({**MESSAGE, "model": "claude-opus-5"}).encode())
        self.assertEqual(status, 400)
        self.assertIn(b"not an approved", body)
        self.assertEqual(self.led.q("SELECT * FROM credit_reservations"), [])

    def test_denies_max_tokens_over_the_ceiling(self):
        gw = make_gateway(self.led, self.grant, max_output_tokens=50)
        token = gw.register(1)
        status, _, _ = gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                 json.dumps(MESSAGE).encode())
        self.assertEqual(status, 400)

    def test_denies_malformed_json(self):
        gw = make_gateway(self.led, self.grant)
        token = gw.register(1)
        status, _, _ = gw.handle("POST", "/v1/messages", {"x-api-key": token}, b"{not json")
        self.assertEqual(status, 400)

    def test_agent_sdk_beta_path_and_header_passthrough(self):
        upstream = FakeUpstream(200, json.dumps(
            {"usage": {"input_tokens": 10, "output_tokens": 5}}).encode())
        gw = make_gateway(self.led, self.grant, upstream=upstream, real_key="sk-ant-REAL")
        token = gw.register(7)
        hdrs = {"X-Api-Key": token, "Authorization": "Bearer " + token,
                "Anthropic-Beta": "claude-code-20250219", "Anthropic-Version": "2099-01-01",
                "user-agent": "claude-agent-sdk/9.9"}
        status, _, _ = gw.handle("POST", "/v1/messages?beta=true", hdrs,
                                 json.dumps(MESSAGE).encode())
        self.assertEqual(status, 200)
        sent = upstream.sent
        self.assertEqual(sent["path"], "/v1/messages?beta=true")
        self.assertEqual(sent["headers"]["anthropic-beta"], "claude-code-20250219")
        self.assertEqual(sent["headers"]["anthropic-version"], "2099-01-01")
        self.assertEqual(sent["headers"]["User-Agent"], "claude-agent-sdk/9.9")
        self.assertEqual(sent["headers"]["x-api-key"], "sk-ant-REAL")
        self.assertNotIn(token, json.dumps(sent["headers"]))
        self.assertFalse({k.lower() for k in sent["headers"]} & {"authorization"})

    def test_default_version_and_plain_path_upstream(self):
        upstream = FakeUpstream(200, json.dumps({"usage": {"input_tokens": 1, "output_tokens": 1}}).encode())
        gw = make_gateway(self.led, self.grant, upstream=upstream)
        token = gw.register(7)
        gw.handle("POST", "/v1/messages", {"x-api-key": token}, json.dumps(MESSAGE).encode())
        self.assertEqual(upstream.sent["path"], "/v1/messages")
        self.assertEqual(upstream.sent["headers"]["anthropic-version"], api_credits.ANTHROPIC_VERSION)
        self.assertNotIn("anthropic-beta", upstream.sent["headers"])

    def test_unknown_query_string_is_404(self):
        gw = make_gateway(self.led, self.grant)
        token = gw.register(7)
        for path in ("/v1/messages?beta=false", "/v1/messages?beta=true&x=1", "/v1/messages?"):
            self.assertEqual(gw.handle("POST", path, {"x-api-key": token},
                                       json.dumps(MESSAGE).encode())[0], 404)

    def test_reserves_forwards_with_the_real_key_and_settles(self):
        upstream = FakeUpstream(200, json.dumps(
            {"usage": {"input_tokens": 1000, "output_tokens": 50}}).encode())
        gw = make_gateway(self.led, self.grant, upstream=upstream,
                          real_key="sk-ant-api03-REALWORKSPACExxxx")
        token = gw.register(42)
        status, _, _ = gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                 json.dumps(MESSAGE).encode())
        self.assertEqual(status, 200)
        self.assertEqual(upstream.sent["headers"]["x-api-key"], "sk-ant-api03-REALWORKSPACExxxx")
        self.assertNotEqual(token, "sk-ant-api03-REALWORKSPACExxxx")
        rows = self.led.q("SELECT * FROM credit_reservations")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "settled")
        self.assertEqual(rows[0]["run_id"], 42)
        expected = api_credits.price_usage({"input_tokens": 1000, "output_tokens": 50},
                                           api_credits.MODEL_PRICING, "claude-sonnet-5-5")
        self.assertEqual(rows[0]["settled_usd"], expected)

    def test_grant_expiring_after_lookup_is_not_forwarded(self):
        gw = make_gateway(self.led, self.grant)
        token = gw.register(1)

        def expiring_grant():
            # Snapshot found a valid grant, then time crossed its cutoff.
            self.led.clock.now = self.grant["end"]
            return self.grant

        gw.grant_fn = expiring_grant
        status, _, body = gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                    json.dumps(MESSAGE).encode())
        self.assertEqual(status, 402)
        self.assertIn(b"credit balance is too low", body)
        self.assertIsNone(gw.upstream.sent)
        self.assertEqual(self.led.q("SELECT * FROM credit_reservations"), [])

    def test_refuses_when_headroom_is_exhausted(self):
        self.led.reserve_credit("g", "grant-a", "already-spent", 20.0, 20.0)
        gw = make_gateway(self.led, self.grant)
        token = gw.register(1)
        status, _, body = gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                    json.dumps(MESSAGE).encode())
        self.assertEqual(status, 402)
        self.assertIn(b"credit balance is too low", body)

    def test_refuses_when_no_grant_is_active(self):    # grant_fn gives None on hard/no_credit
        gw = make_gateway(self.led, grant=None)
        token = gw.register(1)
        status, _, body = gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                    json.dumps(MESSAGE).encode())
        self.assertEqual(status, 402)
        self.assertIn(b"no confirmed grant", body)

    def test_uncertain_transport_failure_keeps_the_reservation(self):
        gw = make_gateway(self.led, self.grant, upstream=FakeUpstream(0, b"", raises=OSError("down")))
        token = gw.register(1)
        status, _, _ = gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                 json.dumps(MESSAGE).encode())
        self.assertEqual(status, 502)
        self.assertGreater(self.led.credit_exposure("g", "grant-a"), 0.0)

    def test_credit_exhausted_response_releases_and_parks_the_pool(self):
        body = json.dumps({"type": "error", "error": {
            "message": "Your credit balance is too low to access the Anthropic API."}}).encode()
        gw = make_gateway(self.led, self.grant, upstream=FakeUpstream(400, body))
        token = gw.register(1)
        status, _, _ = gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                 json.dumps(MESSAGE).encode())
        self.assertEqual(status, 400)
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 0.0)
        self.assertEqual(json.loads(self.led.get_kv("api_credits:exhausted:g"))["grant_id"], "grant-a")
        self.assertEqual(len(gw.pings), 1)
        gw.handle("POST", "/v1/messages", {"x-api-key": token}, json.dumps(MESSAGE).encode())
        self.assertEqual(len(gw.pings), 1)     # pings once, not on every subsequent hit

    def test_auth_error_response_releases_and_parks_the_pool(self):
        body = json.dumps({"type": "error", "error": {"type": "authentication_error",
                           "message": "invalid x-api-key"}}).encode()
        gw = make_gateway(self.led, self.grant, upstream=FakeUpstream(401, body))
        token = gw.register(1)
        gw.handle("POST", "/v1/messages", {"x-api-key": token}, json.dumps(MESSAGE).encode())
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 0.0)
        self.assertTrue(json.loads(self.led.get_kv("api_credits:auth:g")).get("since"))

    def test_generic_upstream_error_releases_without_parking(self):
        gw = make_gateway(self.led, self.grant, upstream=FakeUpstream(529, b'{"type":"error"}'))
        token = gw.register(1)
        gw.handle("POST", "/v1/messages", {"x-api-key": token}, json.dumps(MESSAGE).encode())
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 0.0)
        self.assertIsNone(self.led.get_kv("api_credits:exhausted:g"))
        self.assertIsNone(self.led.get_kv("api_credits:auth:g"))

    def test_ambiguous_2xx_with_no_usage_retains_exposure(self):
        gw = make_gateway(self.led, self.grant, upstream=FakeUpstream(200, b'{}'))
        token = gw.register(1)
        gw.handle("POST", "/v1/messages", {"x-api-key": token}, json.dumps(MESSAGE).encode())
        self.assertGreater(self.led.credit_exposure("g", "grant-a"), 0.0)
        row = self.led.q1("SELECT * FROM credit_reservations")
        self.assertEqual(row["status"], "reserved")

    def test_streaming_usage_is_accumulated_from_sse_events(self):
        sse = (b'data: {"type":"message_start","message":{"usage":{"input_tokens":500,'
              b'"cache_read_input_tokens":200}}}\n\n'
              b'data: {"type":"message_delta","usage":{"output_tokens":10}}\n\n'
              b'data: {"type":"message_delta","usage":{"output_tokens":42}}\n\n'
              b'data: {"type":"message_stop"}\n\n')
        gw = make_gateway(self.led, self.grant, upstream=FakeUpstream(200, sse))
        token = gw.register(1)
        gw.handle("POST", "/v1/messages", {"x-api-key": token},
                 json.dumps({**MESSAGE, "stream": True}).encode())
        row = self.led.q1("SELECT * FROM credit_reservations")
        self.assertEqual(row["status"], "settled")
        expected = api_credits.price_usage(
            {"input_tokens": 500, "cache_read_input_tokens": 200, "output_tokens": 42},
            api_credits.MODEL_PRICING, "claude-sonnet-5-5")
        self.assertEqual(row["settled_usd"], expected)

    def test_retry_reserves_separately_not_sharing_one_budget(self):
        gw = make_gateway(self.led, self.grant)
        token = gw.register(1)
        gw.handle("POST", "/v1/messages", {"x-api-key": token}, json.dumps(MESSAGE).encode())
        gw.handle("POST", "/v1/messages", {"x-api-key": token}, json.dumps(MESSAGE).encode())
        rows = self.led.q("SELECT * FROM credit_reservations")
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0]["attempt_key"], rows[1]["attempt_key"])

    def test_real_key_only_ever_goes_in_the_upstream_request_header(self):
        secret = "sk-ant-api03-SUPERSECRETxxxxxxxxxxxxxxx"
        for upstream in (FakeUpstream(200, json.dumps({"usage": {"output_tokens": 1}}).encode()),
                        FakeUpstream(400, b'{"type":"error","error":{"message":"bad request"}}'),
                        FakeUpstream(529, b'{"type":"error"}')):
            with self.subTest(status=upstream.status):
                led = Ledger(":memory:", clock=self.led.now)
                gw = make_gateway(led, self.grant, real_key=secret, upstream=upstream)
                token = gw.register(1)
                status, headers, body = gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                                  json.dumps(MESSAGE).encode())
                self.assertEqual(upstream.sent["headers"]["x-api-key"], secret)
                self.assertNotIn(secret.encode(), body)
                self.assertNotIn(secret, json.dumps(headers))
                led.close()

    def test_start_stop_serves_real_http_and_enforces_the_token(self):
        """One true socket-level test: the handler wiring (not just handle())
        actually denies an unrecognized token over real HTTP."""
        led = Ledger(":memory:", thread_safe=True, clock=self.led.now)
        self.addCleanup(led.close)
        gw = api_credits.Gateway(led, "g2", lambda: None, api_credits.MODEL_PRICING,
                                 ["claude-sonnet-5-5"], 8192, "sk-ant-api03-x")
        gw.start()
        self.addCleanup(gw.stop)
        # http.client, not urllib.request.urlopen: the module guard above
        # patches urlopen itself (api_credits.urllib.request IS urllib.request),
        # and this test wants a real loopback socket, not a faked one.
        conn = http.client.HTTPConnection("127.0.0.1", gw.port, timeout=5)
        try:
            conn.request("POST", "/v1/messages", body=json.dumps(MESSAGE).encode(),
                        headers={"x-api-key": "wrong"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 401)
            resp.read()
        finally:
            conn.close()


    def test_a_second_connection_is_served_while_the_first_stays_open(self):
        """The Agent SDK keeps one connection idle and opens another: a
        single-threaded server never accepted the second (mahler#918)."""
        led = Ledger(":memory:", thread_safe=True, clock=self.led.now)
        self.addCleanup(led.close)
        gw = api_credits.Gateway(led, "g3", lambda: None, api_credits.MODEL_PRICING,
                                 ["claude-sonnet-5-5"], 8192, "sk-ant-api03-x")
        gw.start()
        self.addCleanup(gw.stop)
        idle = http.client.HTTPConnection("127.0.0.1", gw.port, timeout=5)
        second = http.client.HTTPConnection("127.0.0.1", gw.port, timeout=5)
        try:
            for conn in (idle, second):
                conn.request("POST", "/v1/messages", body=json.dumps(MESSAGE).encode(),
                            headers={"x-api-key": "wrong"})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 401)
                resp.read()
        finally:
            idle.close()
            second.close()

class CycleTests(unittest.TestCase):
    def test_mid_cycle(self):
        start, end = api_credits.cycle_bounds(datetime(2026, 10, 20, tzinfo=UTC), 15)
        self.assertEqual((start, end), (datetime(2026, 10, 15, tzinfo=UTC),
                                        datetime(2026, 11, 15, tzinfo=UTC)))

    def test_before_anchor_rolls_back_a_month_and_year(self):
        start, end = api_credits.cycle_bounds(datetime(2026, 1, 3, tzinfo=UTC), 15)
        self.assertEqual(start, datetime(2025, 12, 15, tzinfo=UTC))
        self.assertEqual(end, datetime(2026, 1, 15, tzinfo=UTC))

    def test_exact_boundary_starts_the_new_cycle(self):
        at = datetime(2026, 11, 15, tzinfo=UTC)
        self.assertEqual(api_credits.cycle_bounds(at, 15)[0], at)
        self.assertEqual(api_credits.cycle_bounds(at - timedelta(seconds=1), 15)[1], at)

    def test_short_months_clamp(self):
        # day 31: Jan 31 → Feb 28 (2027) → Mar 31; leap 2028 → Feb 29; Apr 30
        self.assertEqual(api_credits.cycle_bounds(datetime(2027, 2, 10, tzinfo=UTC), 31),
                         (datetime(2027, 1, 31, tzinfo=UTC), datetime(2027, 2, 28, tzinfo=UTC)))
        self.assertEqual(api_credits.cycle_bounds(datetime(2027, 3, 1, tzinfo=UTC), 31),
                         (datetime(2027, 2, 28, tzinfo=UTC), datetime(2027, 3, 31, tzinfo=UTC)))
        self.assertEqual(api_credits.cycle_bounds(datetime(2028, 2, 29, 12, tzinfo=UTC), 30)[0],
                         datetime(2028, 2, 29, tzinfo=UTC))
        self.assertEqual(api_credits.cycle_bounds(datetime(2027, 4, 30, 1, tzinfo=UTC), 31),
                         (datetime(2027, 4, 30, tzinfo=UTC), datetime(2027, 5, 31, tzinfo=UTC)))

    def test_anchor_time(self):
        start, end = api_credits.cycle_bounds(datetime(2026, 10, 15, 3, tzinfo=UTC), 15, "04:30")
        self.assertEqual(end, datetime(2026, 10, 15, 4, 30, tzinfo=UTC))


class ConfigTests(unittest.TestCase):
    def test_defaults_are_disabled_and_unrouted(self):
        cfg = config.load("/nonexistent/config.toml")
        self.assertFalse(cfg["platforms"]["claude-api"]["enabled"])
        self.assertFalse(cfg["api_credits"]["enabled"] if "api_credits" in cfg
                         else api_credits.policy(cfg)["enabled"])
        self.assertNotIn("claude-api", json.dumps(config.DEFAULTS["routing"]))
        self.assertEqual(cfg["platforms"]["claude-api"]["kind"], "agent-sdk")
        self.assertNotIn("provider", cfg["platforms"]["claude-api"])

    def test_work_platform_gets_its_own_quota_group_and_pool(self):
        cfg = load()
        pc = cfg["platforms"]["work-claude-api"]
        self.assertEqual(pc["quota_group"], "claude-api@work")
        self.assertEqual(pc["credit_pool"]["peers"], ["work-claude-api"])

    def test_enabling_on_personal_is_refused(self):
        with self.assertRaisesRegex(ValueError, "must spend account 'work'"):
            load('\n[platforms.claude-api]\nenabled = true\n')

    def test_personal_pool_account_refused(self):
        with self.assertRaisesRegex(ValueError, "non-personal"):
            load(base=BASE_TOML.replace('[api_credits]\n', '[api_credits]\naccount = "personal"\n'))

    def test_bad_money_and_fields(self):
        for bad, msg in (('pool_usd = -1', "non-negative"),
                         ('cycle_anchor_day = 32', "1 to 31"),
                         ('cycle_anchor_time = "25:00"', "HH:MM"),
                         ('api_key_expires = "soon"', "YYYY-MM-DD"),
                         ('api_key = "sk-ant-x"', "unknown fields"),
                         ('allowed_models = []', "non-empty list"),
                         ('allowed_models = [1]', "non-empty list"),
                         ('max_output_tokens = 0', "positive integer"),
                         ('max_output_tokens = 1.5', "positive integer"),
                         ('gateway_host = "0.0.0.0"', "must be loopback"),
                         ('base_url_env = ""', "non-empty string")):
            key = bad.split(" =")[0]
            text = "\n".join(line for line in BASE_TOML.splitlines()
                             if not line.startswith(key + " "))
            text = text.replace("[api_credits]", "[api_credits]\n" + bad)
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, msg):
                load(base=text)

    def test_legacy_burst_lead_hours_loads_and_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.toml")
            with open(path, "w") as fh:
                fh.write(AUTO_TOML + "\nburst_lead_hours = 48\n")
            cfg = config.load(path)

        self.assertEqual(cfg["api_credits"]["burst_lead_hours"], 48)
        clock = Clock(datetime(2026, 12, 20, 12, tzinfo=UTC))
        led = Ledger(":memory:", clock=clock)
        self.addCleanup(led.close)
        name = "work-claude-api"
        pconf = cfg["platforms"][name]
        group = pconf["credit_pool"]["group"]
        led.set_kv(f"api_credits:key:{group}",
                   json.dumps({"status": "ok", "at": iso(led.now())}))
        run_id = led.create_run(project="work-only", number=1, role="build", platform=name,
                                status="ended", epoch=0,
                                started_at=iso(led.now() - timedelta(hours=1)))
        led.update_run(run_id, cost_usd=50.0, outcome="DONE")

        def snapshot(at):
            clock.now = at
            start = api_credits.current_grant(pconf["credit_pool"], at)["start"]
            led.set_kv(f"api_credits:cost:{group}", json.dumps({
                "fetched_at": iso(at - timedelta(minutes=1)), "cycle_start": iso(start),
                "org_usd": 100.0, "workspace_usd": 50.0}))
            return api_credits.snapshot(led, name, pconf)

        before = snapshot(datetime(2026, 12, 20, 12, tzinfo=UTC))
        during = snapshot(datetime(2027, 1, 14, 6, tzinfo=UTC))
        self.assertEqual((before["remaining_usd"], during["remaining_usd"]), (190.0, 190.0))
        self.assertEqual((before["state"], during["state"]), ("ok", "ok"))
        self.assertNotIn("burst", during)
        self.assertNotIn("burst_window", during)

    def test_allowance_above_legacy_pool_is_valid_for_larger_active_grant(self):
        cfg = load(base=BASE_TOML.replace(
            "allowance_usd = 20", "allowance_usd = 280\npresumed_monthly_usd = 300"))
        self.assertEqual(cfg["api_credits"]["allowance_usd"], 280)

    def test_bad_model_pricing(self):
        with self.assertRaisesRegex(ValueError, "unknown fields"):
            load(extra='\n[api_credits.model_pricing.claude-sonnet-5-5]\nbogus = 1\n')
        with self.assertRaisesRegex(ValueError, "non-negative number"):
            load(extra='\n[api_credits.model_pricing.claude-sonnet-5-5]\ninput = -1\n')

    def test_enabled_default_models_load_with_builtin_prices(self):
        cfg = load()
        platform = cfg["platforms"]["work-claude-api"]
        pricing = api_credits.model_pricing(platform["credit_pool"])
        for field in ("model", "plan_model"):
            self.assertTrue(api_credits.is_priced(pricing, platform[field]))
        self.assertNotIn("claude-opus-5-5", api_credits.policy(cfg)["allowed_models"])

    def test_enabled_unpriced_models_are_rejected_before_attach(self):
        for field in ("model", "plan_model"):
            base = BASE_TOML.replace(
                'from = "claude-api"\naccount = "work"\nenabled = true',
                f'from = "claude-api"\naccount = "work"\nenabled = true\n'
                f'{field} = "claude-opus-5-5"')
            with self.subTest(field=field), \
                    mock.patch.object(api_credits, "attach") as attach, \
                    mock.patch.object(api_credits, "_build_gateway") as gateway:
                with self.assertRaises(ValueError) as error:
                    load(base=base)
                self.assertIn("work-claude-api", str(error.exception))
                self.assertIn("claude-opus-5-5", str(error.exception))
                attach.assert_not_called()
                gateway.assert_not_called()

    def test_disabled_platform_may_have_unpriced_models(self):
        base = BASE_TOML.replace(
            'from = "claude-api"\naccount = "work"\nenabled = true',
            'from = "claude-api"\naccount = "work"\nenabled = false\n'
            'model = "claude-opus-5-5"\nplan_model = "claude-opus-5-5"')
        self.assertFalse(load(base=base)["platforms"]["work-claude-api"]["enabled"])

    def test_model_pricing_overrides_at_load(self):
        rates = {"input": 5.0, "output": 25.0, "cache_write": 6.25, "cache_read": 0.5}
        for field in ("model", "plan_model"):
            base = BASE_TOML.replace(
                'from = "claude-api"\naccount = "work"\nenabled = true',
                f'from = "claude-api"\naccount = "work"\nenabled = true\n'
                f'{field} = "claude-opus-5-5"')
            for missing in (*rates, None):
                override = '\n[api_credits.model_pricing."claude-opus-5-5"]\n'
                override += "".join(f"{key} = {value}\n" for key, value in rates.items()
                                    if key != missing)
                with self.subTest(field=field, missing=missing):
                    if missing is None:
                        cfg = load(extra=override, base=base)
                        pricing = api_credits.model_pricing(
                            cfg["platforms"]["work-claude-api"]["credit_pool"])
                        self.assertEqual(pricing["claude-opus-5-5"], rates)
                    else:
                        with self.assertRaises(ValueError) as error:
                            load(extra=override, base=base)
                        self.assertIn("work-claude-api", str(error.exception))
                        self.assertIn("claude-opus-5-5", str(error.exception))

        cfg = load(extra='\n[api_credits.model_pricing."claude-sonnet-5-6"]\noutput = 1\n')
        pricing = api_credits.model_pricing(cfg["platforms"]["work-claude-api"]["credit_pool"])
        self.assertTrue(api_credits.is_priced(pricing, "claude-sonnet-5-6"))
        self.assertEqual(pricing["claude-sonnet-5-6"]["output"], 1)

    def test_grants_validation(self):
        with self.assertRaisesRegex(ValueError, "expires_at must be after granted_at"):
            load(extra='\n[[api_credits.grants]]\ngranted_at = "2026-12-20"\n'
                 'expires_at = "2026-12-01"\n')
        with self.assertRaisesRegex(ValueError, "must not overlap"):
            load(extra='\n[[api_credits.grants]]\ngranted_at = "2026-10-20"\n'
                 'expires_at = "2026-11-20T00:00:00Z"\n')
        with self.assertRaisesRegex(ValueError, "unknown fields"):
            load(extra='\n[[api_credits.grants]]\ngranted_at = "2026-12-20"\n'
                 'expires_at = "2026-12-25"\nbogus = 1\n')
        with self.assertRaisesRegex(ValueError, "positive number"):
            load(extra='\n[[api_credits.grants]]\ngranted_at = "2026-12-20"\n'
                 'expires_at = "2026-12-25"\npool_usd = 0\n')

    def test_credits_need_the_agent_sdk_harness(self):
        with self.assertRaisesRegex(ValueError, "Claude Code is not covered"):
            load('\n[platforms.work-claude-api2]\nfrom = "claude"\naccount = "work"\n'
                 'api_credits = true\n')

    def test_example_config_still_loads(self):
        cfg = config.load(os.path.join(config.REPO_ROOT, "config.example.toml"))
        self.assertFalse(api_credits.policy(cfg)["enabled"])


class RoutingBoundaryTests(Base):
    def test_never_routes_to_a_personal_project(self):
        self.assertNotIn(self.name, router.candidates(self.cfg, "build"))
        self.assertEqual(router.candidates(self.cfg, "build", pin=self.name), [])
        personal = config.project_policy(self.cfg, "personal-only")
        name, reasons = router.pick_for_project(self.cfg, self.led, personal, "build", pin=self.name)
        self.assertIsNone(name)
        self.assertTrue(any("spends the work account" in r for r in reasons))

    def test_work_project_can_use_it(self):
        self.key_ok()
        work = config.project_policy(self.cfg, "work-only")
        name, _ = router.pick_for_project(self.cfg, self.led, work, "build", size="s")
        self.assertEqual(name, self.name)


class LineTests(Base):
    def test_unchecked_key_is_unknown(self):
        self.assertEqual(self.state()[0], "stale")

    def test_disabled_pool_is_hard(self):
        self.pconf["credit_pool"]["enabled"] = False
        self.key_ok()
        self.assertEqual(self.state()[0], "hard")

    def test_allowance_line(self):
        self.key_ok()
        self.assertEqual(self.state()[0], "ok")
        self.spent(14.0)
        self.assertEqual(self.state()[0], "ok")       # $6 left ≥ $5 reserve
        self.spent(2.0)
        state, detail = self.state()
        self.assertEqual(state, "soft")               # $4 left: no new run
        self.assertIn("$16.00 of $20.00 allowance", detail)
        self.spent(4.0)
        self.assertEqual(self.state()[0], "hard")     # line reached: running work yields

    def test_live_runs_hold_their_reserve(self):
        self.key_ok()
        self.spent(8.0)
        self.spent(None, status="running", outcome=None)    # $12 left − $5 live
        self.assertEqual(self.state()[0], "ok")
        self.spent(None, status="running", outcome=None)    # − $10 live
        self.assertEqual(self.state()[0], "soft")

    def test_unpriced_runs_count_as_the_reserve(self):
        self.key_ok()
        for _ in range(3):
            self.spent(None)
        snap = api_credits.snapshot(self.led, self.name, self.pconf)
        self.assertEqual(snap["unpriced_runs"], 3)
        self.assertEqual(snap["mahler_spend_usd"], 15.0)
        self.spent(None, outcome="launch failed: no key")   # never ran: not counted
        self.assertEqual(api_credits.snapshot(self.led, self.name, self.pconf)["unpriced_runs"], 3)

    def test_unpriced_run_with_reservations_uses_their_sum_not_the_reserve(self):
        """mahler#2045: a run that exited with no result event has no
        cost_usd, but the gateway already recorded its real per-request spend."""
        self.key_ok()
        self._snap = lambda: api_credits.snapshot(self.led, self.name, self.pconf)
        gid = self._snap()["grant_id"]
        rid = self.spent(None, outcome="no status line")
        self.led.reserve_credit(self.group, gid, "a1", 1.0, 100.0, run_id=rid)
        self.led.reserve_credit(self.group, gid, "a2", 1.0, 100.0, run_id=rid)
        self.led.reserve_credit(self.group, gid, "a3", 1.0, 100.0, run_id=rid)
        self.led.settle_credit(self.group, gid, "a1", 0.25)
        self.led.settle_credit(self.group, gid, "a2", 0.5)
        self.led.release_credit(self.group, gid, "a3")
        snap = self._snap()
        self.assertEqual(snap["ledger_spend_usd"], 0.75)
        self.assertEqual(snap["unpriced_runs"], 0)
        # an unresolved reservation stays fail-closed at its amount
        rid2 = self.spent(None, outcome="no status line")
        self.led.reserve_credit(self.group, gid, "b1", 2.0, 100.0, run_id=rid2)
        self.assertEqual(self._snap()["ledger_spend_usd"], 2.75)
        # no reservation rows at all: still the run reserve
        self.spent(None, outcome="no status line")
        snap = self._snap()
        self.assertEqual(snap["ledger_spend_usd"], 7.75)
        self.assertEqual(snap["unpriced_runs"], 1)

    def test_price_usage_prices_cache_tokens_at_their_own_rates(self):
        p = api_credits.MODEL_PRICING["claude-sonnet-5-5"]
        self.assertNotEqual(p["cache_read"], p["input"])
        self.assertNotEqual(p["cache_write"], p["input"])
        price = lambda u: api_credits.price_usage(u, api_credits.MODEL_PRICING, "claude-sonnet-5-5")
        self.assertEqual(price({"cache_read_input_tokens": 1_000_000}), round(p["cache_read"], 6))
        self.assertEqual(price({"cache_creation_input_tokens": 1_000_000}), round(p["cache_write"], 6))
        self.assertEqual(price({"input_tokens": 1_000_000}), round(p["input"], 6))

    def test_previous_cycle_spend_does_not_count(self):
        self.key_ok()
        self.spent(19.0, started=datetime(2026, 10, 14, 23, tzinfo=UTC))
        self.assertEqual(api_credits.snapshot(self.led, self.name, self.pconf)["mahler_spend_usd"], 0)

    def test_workspace_cost_is_used_when_higher_than_the_ledger(self):
        self.key_ok()
        self.spent(2.0)
        self.org(50.0, ws_usd=17.5)
        snap = api_credits.snapshot(self.led, self.name, self.pconf)
        self.assertEqual(snap["mahler_spend_usd"], 17.5)
        self.assertEqual(self.state()[0], "soft")

    def test_fresh_org_reading_of_an_empty_pool_blocks_the_allowance(self):
        self.key_ok()
        self.org(255.0)            # 260 − 255 − 10 margin < 0
        self.assertEqual(self.state()[0], "hard")

    def test_pool_headroom_is_unchanged_in_the_former_lead_window(self):
        self.clock.now = datetime(2026, 11, 14, 6, tzinfo=UTC)   # 18h before the reset
        self.pconf["credit_pool"]["allowance_usd"] = None
        self.key_ok()
        self.spent(20.0)
        self.org(100.0, ws_usd=20.0)
        snap = api_credits.snapshot(self.led, self.name, self.pconf)
        self.assertNotIn("burst", snap)
        self.assertNotIn("burst_window", snap)
        self.assertEqual(snap["remaining_usd"], 150.0)
        self.assertEqual(snap["line_usd"], 250.0)
        self.assertEqual(self.state()[0], "ok")
        self.assertIn("$20.00 of $260.00 allowance", self.state()[1])
        self.assertIn("org $100.00 of $260", self.state()[1])
        self.org(247.0)
        self.assertEqual(self.state()[0], "soft")     # $3 left, under the $5 reserve
        self.org(251.0)
        self.assertEqual(self.state()[0], "hard")

    def test_stale_or_unknown_org_reading_does_not_change_the_allowance_cap(self):
        self.clock.now = datetime(2026, 11, 14, 6, tzinfo=UTC)
        self.key_ok()
        self.spent(20.0)
        for setup in (lambda: None,                                   # unknown
                      lambda: self.org(10.0, age=timedelta(hours=2)),  # stale
                      lambda: self.org(10.0, start=datetime(2026, 9, 15, tzinfo=UTC))):  # old cycle
            with self.subTest(setup=setup):
                setup()
                snap = api_credits.snapshot(self.led, self.name, self.pconf)
                self.assertNotIn("burst_window", snap)
                self.assertNotIn("burst", snap)
                self.assertEqual(self.state()[0], "hard")     # allowance only
                self.assertIn("$20.00 of $20.00 allowance", self.state()[1])

    def test_refresh_gauge_uses_mahler_spend_during_the_former_lead_window(self):
        self.clock.now = datetime(2026, 11, 14, 6, tzinfo=UTC)
        self.key_ok()
        self.spent(10.0)
        self.org(100.0)

        api_credits.refresh(self.ctx)

        self.assertEqual(self.led.usage(self.name)[api_credits.WINDOW]["used_pct"], 50.0)

    def test_cycle_rollover_resets_the_allowance(self):
        self.key_ok()
        self.spent(20.0)
        self.assertEqual(self.state()[0], "hard")
        self.clock.now = datetime(2026, 11, 15, 0, 1, tzinfo=UTC)
        self.key_ok()
        self.assertEqual(self.state()[0], "ok")


class EndingTests(Base):
    def run_row(self, text=""):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        log = os.path.join(tmp, "agent.log")
        with open(log, "w") as fh:
            fh.write(text)
        rid = self.led.create_run(project="work-only", number=1, role="build",
                                  platform=self.name, log_path=log, epoch=0)
        return self.led.run(rid), log

    def test_credit_balance_too_low_exhausts_until_the_cycle_resets(self):
        self.key_ok()
        msg = "Your credit balance is too low to access the Anthropic API."
        self.assertTrue(platforms.is_credit_exhausted(msg))
        run, path = self.run_row(json.dumps({"type": "error", "message": msg}) + "\n")
        log = platforms.read_log(path, "cline")
        self.assertTrue(log["credit_exhausted"])
        api_credits.after_run(self.ctx, run, self.pconf, log)
        api_credits.after_run(self.ctx, run, self.pconf, log)
        self.assertEqual(len(self.ctx.pings), 1)
        self.assertEqual(self.state()[0], "no_credit")
        self.clock.now = datetime(2026, 11, 15, 1, tzinfo=UTC)
        self.key_ok()
        self.assertEqual(self.state()[0], "ok")

    def test_auth_error_parks_and_pings_once(self):
        self.key_ok()
        err = {"type": "error", "error": {"type": "authentication_error",
                                          "message": "invalid x-api-key"}}
        run, path = self.run_row(json.dumps(err) + "\n")
        log = platforms.read_log(path, "cline")
        api_credits.after_run(self.ctx, run, self.pconf, log)
        self.assertTrue(log["auth_failed"])
        api_credits.after_run(self.ctx, run, self.pconf, dict(log))
        self.assertEqual(len(self.ctx.pings), 1)
        self.assertIn("rejected", self.ctx.pings[0][0])
        state, detail = self.state()
        self.assertEqual(state, "hard")
        self.assertIn("parked", detail)

    def test_parked_key_rechecks_for_free_and_never_loops(self):
        self.key_ok()
        self.led.set_kv(f"api_credits:auth:{self.group}",
                        json.dumps({"since": iso(self.led.now())}))
        calls = []
        api_credits.refresh(self.ctx, run=keys(), opener=opener_for([page([])], calls))
        self.assertFalse([c for c in calls if c.full_url == api_credits.MODELS_URL])
        self.clock.now += timedelta(hours=6, minutes=1)
        api_credits.refresh(self.ctx, run=keys(), opener=opener_for([page([])] * 3, calls))
        self.assertEqual(len([c for c in calls if c.full_url == api_credits.MODELS_URL]), 1)
        self.assertEqual(self.state()[0], "ok")

    def test_finalize_treats_auth_failure_as_no_attempt_and_skips_the_nudge(self):
        self.assertIn("no_credit", finalize.NO_ATTEMPT)
        self.key_ok()
        self.spent(20.0)
        run, _ = self.run_row("")
        with mock.patch.object(finalize.runner, "exit_code", return_value=0), \
                mock.patch.object(finalize.runner, "spawn") as spawn:
            self.assertFalse(finalize._try_cline_nudge(self.ctx, run, "cline", {"ok": True},
                                                       {"run_timeout_minutes": 60}))
            spawn.assert_not_called()


class KeychainTests(Base):
    def test_read_key_classifies_failures(self):
        self.assertEqual(api_credits.read_key("s", "a", run=security("sk-ant-x\n")),
                         ("sk-ant-x", api_credits.KEY_OK))
        locked = security(stderr="security: SecKeychainSearchCopyNext: User interaction is "
                                 "not allowed.", code=36)
        self.assertEqual(api_credits.read_key("s", "a", run=locked), (None, api_credits.KEY_LOCKED))
        self.assertEqual(api_credits.read_key("s", "a", run=security(stderr="(-25308)", code=1))[1],
                         api_credits.KEY_LOCKED)
        missing = security(stderr="The specified item could not be found in the keychain.",
                           code=44)
        self.assertEqual(api_credits.read_key("s", "a", run=missing)[1], api_credits.KEY_MISSING)

        def boom(*a, **k):
            raise subprocess.TimeoutExpired("security", 10)
        self.assertEqual(api_credits.read_key("s", "a", run=boom)[1], api_credits.KEY_ERROR)

    def test_locked_keychain_parks_the_platform_and_says_so_once(self):
        locked = security(stderr="User interaction is not allowed.", code=36)
        api_credits.refresh(self.ctx, run=locked, opener=opener_for([]))
        state, detail = self.state()
        self.assertEqual(state, "hard")
        self.assertIn("login keychain is locked", detail)
        titles = [p[0] + p[1] for p in self.ctx.pings]
        self.assertTrue(any("keychain is locked" in t for t in titles))
        self.assertFalse(any("rejected" in t or "missing" in t for t in titles))
        before = len(self.ctx.pings)
        self.clock.now += timedelta(minutes=20)      # one recheck, same state: no new ping
        api_credits.refresh(self.ctx, run=locked, opener=opener_for([]))
        self.assertEqual(len(self.ctx.pings), before)
        # one key check per 15 minutes plus one admin read per minute at most
        self.assertLessEqual(len(locked.calls), 4)

    def launch_boundary(self, child):
        """Replace only the detached process: `child(name, state_path)` runs where
        `mahler gateway` would start. The launch's state file, health check and
        token registration stay real, in a throwaway state directory."""
        self.ctx.cfg["projects"]["work-only"]["path"] = "/tmp/x"
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(config, "STATE", state))
        self.enterContext(mock.patch.object(runner, "fence_hooks", return_value="/tmp/hooks"))
        state_path, _ = api_credits._gateway_files(self.group)
        self.enterContext(mock.patch.object(api_credits, "_spawn_gateway",
                                            lambda name, _log: child(name, state_path)))
        return state_path

    def own_gateway(self):
        """The Gateways a launch started; this test owns and stops them."""
        started = []

        def child(name, state_path):
            gw = api_credits._build_gateway(self.led, name, self.pconf, self.ctx.ping)
            self.addCleanup(gw.stop)
            port = gw.start(self.pconf["credit_pool"]["gateway_host"])
            started.append(gw)
            with open(state_path, "w") as fh:
                json.dump({"port": port, "started": f"test-{len(started)}"}, fh)
        self.launch_boundary(child)
        return started

    def test_run_env_injects_only_a_local_token_never_the_real_key(self):
        started = self.own_gateway()
        reader = keys()
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-api03-DAEMONLEAKxxxxxxxx"}), \
                mock.patch.object(api_credits.subprocess, "run", reader):
            env = runner.run_env(self.ctx, "work-only", 1, self.name, 7, 1)
            other = runner.run_env(self.ctx, "work-only", 1, "work-cline", 8, 1)
        # D41 step 2: the real workspace key never reaches a run's environment
        # — only the gateway holds it. The run gets a fresh local token good
        # only for the gateway, plus its base URL.
        [gw] = started
        self.assertEqual(gw.real_key, "sk-ant-api03-WORKSPACEKEYxxxxxxxxxxxx")
        self.assertNotEqual(env["ANTHROPIC_API_KEY"], gw.real_key)
        self.assertEqual(gw._run_for_token(env["ANTHROPIC_API_KEY"]), 7)
        self.assertEqual(env["ANTHROPIC_BASE_URL"], f"http://127.0.0.1:{gw.port}")
        self.assertNotIn("ANTHROPIC_API_KEY", other)
        self.assertNotIn("ANTHROPIC_BASE_URL", other)
        for leak in ("WORKSPACEKEY", "ADMINKEY", "DAEMONLEAK"):
            self.assertNotIn(leak, json.dumps(env))
        self.assertTrue(all("mahler-anthropic-admin" not in c for c in reader.calls))

    def test_run_env_each_run_gets_a_distinct_token_and_gateway_knows_the_run_id(self):
        started = self.own_gateway()
        with mock.patch.object(api_credits.subprocess, "run", keys()):
            env1 = runner.run_env(self.ctx, "work-only", 1, self.name, 7, 1)
            env2 = runner.run_env(self.ctx, "work-only", 1, self.name, 8, 1)
        self.assertNotEqual(env1["ANTHROPIC_API_KEY"], env2["ANTHROPIC_API_KEY"])
        [gw] = started                     # the second launch reused the running gateway
        self.assertEqual(env1["ANTHROPIC_BASE_URL"], env2["ANTHROPIC_BASE_URL"])
        self.assertEqual(gw._run_for_token(env1["ANTHROPIC_API_KEY"]), 7)
        self.assertEqual(gw._run_for_token(env2["ANTHROPIC_API_KEY"]), 8)
        api_credits.revoke_run_token(self.pconf, 7, self.led)
        self.assertIsNone(gw._run_for_token(env1["ANTHROPIC_API_KEY"]))
        self.assertEqual(gw._run_for_token(env2["ANTHROPIC_API_KEY"]), 8)

    def test_run_env_fails_closed_when_the_key_is_unreadable(self):
        failures = []

        def child(name, _state_path):
            # The real process body: it reads the key first, so it dies before
            # it publishes a port, and the launch never finds a gateway.
            try:
                api_credits.run_gateway_process(self.cfg, name, open_ledger=lambda: self.led)
            except RuntimeError as e:
                failures.append(str(e))
        state_path = self.launch_boundary(child)
        impatient = functools.partial(api_credits.ensure_gateway_process, timeout=0.01,
                                      sleep=lambda _s: None)
        with mock.patch.object(api_credits, "ensure_gateway_process", impatient), \
                mock.patch.object(api_credits.subprocess, "run",
                                  security(stderr="User interaction is not allowed.", code=36)):
            with self.assertRaisesRegex(RuntimeError, "did not start"):
                runner.run_env(self.ctx, "work-only", 1, self.name, 7, 1)
        self.assertEqual(len(failures), 1)
        self.assertIn("keychain is locked", failures[0])
        self.assertFalse(os.path.exists(state_path))
        self.assertEqual(self.led.q("SELECT key FROM kv WHERE key LIKE 'api_credits:gw-%'"), [])

    def test_agent_sdk_argv_never_carries_the_key(self):
        with mock.patch.object(platforms, "sdk_run_exe", return_value="/x/mahler-sdk-run"):
            argv = platforms.argv_for(self.pconf, "do it", "/wt", "build", 60, run_dir="/r")
        self.assertEqual(argv[argv.index("--model") + 1], "claude-sonnet-5-6")
        self.assertNotIn("-k", argv)
        self.assertFalse(any("sk-ant" in a for a in argv))


class CostReportTests(Base):
    def test_cents_are_parsed_exactly(self):
        org, ws = api_credits.parse_cost_page(page([("1234.5", "wrkspc_mahler"),
                                                    ("100", None), ("0.25", "other")]),
                                              "wrkspc_mahler")
        self.assertEqual(org, Decimal("1334.75"))
        self.assertEqual(ws, Decimal("1234.5"))

    def test_malformed_pages_raise(self):
        for body in ({}, {"data": "x"}, {"data": [{"results": [{"currency": "USD"}]}]},
                     {"data": [{"results": [{"amount": "NaN"}]}]},
                     {"data": [{"results": [{"amount": "1", "currency": "EUR"}]}]},
                     {"data": [{"results": [{"amount": "abc"}]}]}):
            with self.subTest(body=body), self.assertRaises(api_credits.CostError):
                api_credits.parse_cost_page(body)

    def test_pagination_and_headers(self):
        calls = []
        opener = opener_for([page([("1000", "wrkspc_mahler")], True, "p2"),
                             page([("550", None)])], calls)
        reading = api_credits.fetch_cost("sk-ant-admin01-k", datetime(2026, 10, 15, 6, tzinfo=UTC),
                                         "wrkspc_mahler", opener=opener)
        self.assertEqual(reading, {"org_usd": 15.5, "workspace_usd": 10.0})
        self.assertEqual(len(calls), 2)
        self.assertIn("starting_at=2026-10-15T00%3A00%3A00Z", calls[0].full_url)
        self.assertIn("group_by%5B%5D=workspace_id", calls[0].full_url)
        self.assertIn("page=p2", calls[1].full_url)
        self.assertEqual(calls[0].get_header("X-api-key"), "sk-ant-admin01-k")
        self.assertEqual(calls[0].get_header("Anthropic-version"), "2023-06-01")

    def test_errors(self):
        with self.assertRaises(api_credits.CostError):
            api_credits.fetch_cost("k", self.NOW, opener=opener_for([page([], True, None)]))
        auth = urllib.error.HTTPError(api_credits.COST_URL, 401, "no", {}, io.BytesIO(b""))
        with self.assertRaises(api_credits.CostAuthError):
            api_credits.fetch_cost("k", self.NOW, opener=opener_for([auth]))
        with self.assertRaises(api_credits.CostError):
            api_credits.fetch_cost("k", self.NOW,
                                   opener=opener_for([urllib.error.URLError("down")]))
        with self.assertRaises(api_credits.CostError):
            api_credits.fetch_cost("k", self.NOW, max_pages=2,
                                   opener=opener_for([page([], True, "a"), page([], True, "b")]))

    def test_default_page_bound_covers_31_pages(self):
        pages = [page([("100", None)], True, f"p{i}") for i in range(30)] + [page([("100", None)])]
        calls = []
        reading = api_credits.fetch_cost("k", self.NOW, opener=opener_for(pages, calls))
        self.assertEqual(len(calls), 31)
        self.assertEqual(reading["org_usd"], 31.0)
        with self.assertRaises(api_credits.CostError):
            api_credits.fetch_cost("k", self.NOW, opener=opener_for(
                [page([], True, f"p{i}") for i in range(32)]))

    def test_refresh_caches_and_rate_limits(self):
        calls = []
        api_credits.refresh(self.ctx, run=keys(), opener=opener_for([page([("2000", "wrkspc_mahler")])], calls))
        snap = api_credits.snapshot(self.led, self.name, self.pconf)
        self.assertEqual(snap["org_spend_usd"], 20.0)
        self.assertEqual(snap["workspace_spend_usd"], 20.0)
        self.assertEqual(self.led.usage(self.name)[api_credits.WINDOW]["used_pct"], 100.0)
        self.clock.now += timedelta(minutes=10)
        api_credits.refresh(self.ctx, run=keys(), opener=opener_for([], calls))
        self.assertEqual(len(calls), 1)                # cached for 15 minutes
        self.clock.now += timedelta(minutes=6)
        failing = opener_for([urllib.error.URLError("down")] * 5, calls)
        api_credits.refresh(self.ctx, run=keys(), opener=failing)
        api_credits.refresh(self.ctx, run=keys(), opener=failing)   # same minute: no retry
        self.assertEqual(len(calls), 2)
        self.assertEqual(api_credits.snapshot(self.led, self.name, self.pconf)["org_spend_usd"], 20.0)

    def test_admin_key_never_logged_or_persisted(self):
        api_credits.refresh(self.ctx, run=keys(), opener=opener_for([page([("1", None)])]))
        dump = json.dumps([dict(r) for r in self.led.q("SELECT * FROM kv")]) + "".join(self.ctx.lines)
        self.assertNotIn("ADMINKEY", dump)
        self.assertNotIn("WORKSPACEKEY", dump)


class ExpiryTests(Base):
    def test_cadence(self):
        due = api_credits.expiry_notice_due
        self.assertIsNone(due(15, {}))
        self.assertEqual(due(14, {}), "14d")
        self.assertIsNone(due(10, {"stage": "14d"}))
        self.assertEqual(due(3, {"stage": "14d"}), "daily")
        self.assertEqual(due(-1, {}), "daily")
        self.assertIsNone(due(None, {}))

    def test_refresh_pings_14_days_out_then_daily_from_3(self):
        def expiry_pings():
            return [p for p in self.ctx.pings if "key expires" in p[0] or "key has expired" in p[0]]
        start = datetime(2027, 9, 30, 12, tzinfo=UTC)          # 16 days before 2027-10-16
        for day in range(20):
            self.clock.now = start + timedelta(days=day)
            for hour in (0, 6):                                # two ticks a day
                self.clock.now += timedelta(hours=hour)
                api_credits.refresh(self.ctx, run=keys(), opener=opener_for([page([])] * 10))
        days = [p[0] for p in expiry_pings() if p[0].startswith("Mahler: Anthropic API")]
        # 14 days out once, then 3, 2, 1, today, then daily once expired
        self.assertEqual(days[0], "Mahler: Anthropic API key expires in 14 days")
        self.assertEqual(days[1:5], ["Mahler: Anthropic API key expires in 3 days",
                                     "Mahler: Anthropic API key expires in 2 days",
                                     "Mahler: Anthropic API key expires in 1 days",
                                     "Mahler: Anthropic API key expires today"])
        self.assertTrue(all("has expired" in d for d in days[5:]))
        self.assertEqual(len(days), 5 + 3)                     # 10-17, 10-18, 10-19
        self.assertTrue(any(p[0].startswith("Mahler: Anthropic admin") for p in expiry_pings()))

    def test_status_shows_expiry_within_30_days(self):
        self.key_ok()
        self.clock.now = datetime(2027, 10, 1, tzinfo=UTC)
        self.key_ok()
        self.assertIn("API key expires 2027-10-16 (in 15d)", self.state()[1])


class RedactTests(unittest.TestCase):
    def test_anthropic_keys_are_masked(self):
        for key in ("sk-ant-api03-AbCdEf0123456789_-xyzXYZ", "sk-ant-admin01-AbCdEf0123456789_-xyz"):
            with self.subTest(key=key):
                out = redact.redact(f"error with key {key} in it")
                self.assertNotIn(key, out)
                self.assertIn(redact.MARK, out)
        self.assertNotIn("sk-ant", redact.redact("ANTHROPIC_API_KEY=sk-ant-api03-zzzzzzzzzzzzzzzzzz"))


class DocsContractTests(unittest.TestCase):
    """The workspace spend limit is unverified for credit-covered spend (mahler#981)."""

    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def read(self, *parts):
        with open(os.path.join(self.ROOT, *parts), encoding="utf-8") as f:
            return " ".join(f.read().split())

    def test_d41_supersedes_fixed_allowance_and_confirmed_only_policy(self):
        design = self.read("DESIGN.md")
        d41 = design.split("### D41 ", 1)[1].split("### D43 ", 1)[0]
        self.assertIn("Superseded 2026-12-04", d41)
        self.assertIn("confirmed grants only", d41)
        self.assertIn("fixed $20", d41)
        self.assertIn("synthesized", d41)
        self.assertIn("hand-entered", d41)

    def test_no_hard_workspace_ceiling_claim(self):
        setup = self.read("docs", "team-api-credits.md")
        design = self.read("DESIGN.md")
        self.assertNotIn("is a hard server-side ceiling", setup)
        self.assertNotIn("server-side backstop behind", setup)
        self.assertIn("unverified", setup)
        self.assertIn("belt-and-braces", setup)
        self.assertIn("workspace spend limit is *not* counted among the enforced bounds", design)
        self.assertIn("belt-and-braces", design)

    def test_bootstrap_script_no_backstop_claim(self):
        script = self.read("sdk_runner", "bootstrap", "run-918.sh")
        self.assertNotIn("server-side backstop", script)
        self.assertIn("unverified", script)

    def test_workspace_limit_guidance_retains_admin_cost_api_context(self):
        setup = self.read("docs", "team-api-credits.md")
        self.assertIn("Admin Cost API", setup)
        self.assertIn("workspace limit", setup)
        self.assertNotIn("burst", setup.lower())

    def test_example_config_documents_workspace_id(self):
        cfg = self.read("config.example.toml")
        self.assertIn("workspace_id", cfg)
        self.assertIn("Cost API attribution", cfg)


AUTO_TOML = """
[accounts.work]
env = {}
routing = { build = ["work-claude-api", "work-cline"] }

[platforms.work-claude-api]
from = "claude-api"
account = "work"
enabled = true

[platforms.work-cline]
from = "cline-free"
account = "work"

[api_credits]
enabled = true
workspace_id = "wrkspc_mahler"
"""

OPUS = "claude-opus-5-5"          # deliberately has no built-in price row
OPUS_56 = "claude-opus-5-6"
SONNET_56 = "claude-sonnet-5-6"


class SynthesizedGrantTests(unittest.TestCase):
    def test_hand_entered_grant_wins_and_is_labelled(self):
        pol = {"pool_usd": 260.0, "presumed_monthly_usd": 300.0, "grants": [
            {"granted_at": "2026-10-15", "expires_at": "2026-10-20T00:00:00Z", "pool_usd": 100.0}]}
        g = api_credits.current_grant(pol, datetime(2026, 10, 16, tzinfo=UTC))
        self.assertEqual((g["source"], g["pool_usd"], g["id"]), ("hand-entered", 100.0, "2026-10-15"))

    def test_gap_is_synthesized_from_the_containing_cycle(self):
        pol = {"pool_usd": 260.0, "presumed_monthly_usd": 300.0, "grants": [],
               "cycle_anchor_day": 15, "cycle_anchor_time": "00:00"}
        g = api_credits.current_grant(pol, datetime(2026, 12, 20, 5, tzinfo=UTC))
        self.assertEqual(g["source"], "synthesized")
        self.assertEqual(g["id"], "2026-12-15")
        self.assertEqual((g["start"], g["end"]), (datetime(2026, 12, 15, tzinfo=UTC),
                                                   datetime(2027, 1, 15, tzinfo=UTC)))
        self.assertEqual(g["pool_usd"], 300.0)

    def test_exact_rollover_short_month_and_non_midnight_anchor(self):
        pol = {"presumed_monthly_usd": 300.0, "grants": [], "pool_usd": 260.0,
               "cycle_anchor_day": 15, "cycle_anchor_time": "00:00"}
        at = api_credits.current_grant(pol, datetime(2026, 12, 15, tzinfo=UTC))
        self.assertEqual(at["id"], "2026-12-15")
        before = api_credits.current_grant(pol, datetime(2026, 12, 14, 23, 59, 59, tzinfo=UTC))
        self.assertEqual(before["id"], "2026-11-15")
        short = api_credits.current_grant({**pol, "cycle_anchor_day": 31},
                                          datetime(2027, 2, 28, 12, tzinfo=UTC))
        self.assertEqual(short["start"], datetime(2027, 2, 28, tzinfo=UTC))
        timed = api_credits.current_grant({**pol, "cycle_anchor_time": "06:30"},
                                          datetime(2026, 12, 15, 6, 29, tzinfo=UTC))
        self.assertEqual(timed["start"], datetime(2026, 11, 15, 6, 30, tzinfo=UTC))
        self.assertEqual(timed["end"], datetime(2026, 12, 15, 6, 30, tzinfo=UTC))

    def test_larger_historical_pool_is_inherited_but_future_is_not(self):
        pol = {"pool_usd": 260.0, "presumed_monthly_usd": 300.0,
               "grants": [{"granted_at": "2026-08-15", "expires_at": "2026-09-15T00:00:00Z",
                           "pool_usd": 450.0},
                          {"granted_at": "2026-12-15", "expires_at": "2027-01-15T00:00:00Z",
                           "pool_usd": 900.0}]}
        now = datetime(2026, 10, 20, tzinfo=UTC)
        self.assertEqual(api_credits.current_grant(pol, now)["pool_usd"], 450.0)
        small = {**pol, "grants": [{"granted_at": "2026-08-15", "expires_at": "2026-09-15",
                                    "pool_usd": 100.0}]}
        self.assertEqual(api_credits.current_grant(small, now)["pool_usd"], 300.0)
        only_future = {**pol, "grants": pol["grants"][1:]}
        self.assertEqual(api_credits.current_grant(only_future, now)["pool_usd"], 300.0)

    def test_historical_entry_without_amount_uses_legacy_pool(self):
        pol = {"pool_usd": 350.0, "presumed_monthly_usd": 300.0,
               "grants": [{"granted_at": "2026-08-15", "expires_at": "2026-09-15"}]}
        self.assertEqual(api_credits.current_grant(pol, datetime(2026, 10, 20, tzinfo=UTC))["pool_usd"],
                         350.0)

    def test_does_not_mutate_the_policy(self):
        pol = {"pool_usd": 260.0, "presumed_monthly_usd": 300.0, "grants": []}
        api_credits.current_grant(pol, datetime(2026, 10, 20, tzinfo=UTC))
        self.assertEqual(pol["grants"], [])


class AutoBase(unittest.TestCase):
    NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)

    def build(self, extra=""):
        self.cfg = load(extra, base=AUTO_TOML)
        self.clock = Clock(self.NOW)
        self.led = Ledger(":memory:", clock=self.clock)
        self.addCleanup(self.led.close)
        self.name = "work-claude-api"
        self.pconf = self.cfg["platforms"][self.name]
        self.group = self.pconf["credit_pool"]["group"]
        self.key_ok()

    def key_ok(self):
        self.led.set_kv(f"api_credits:key:{self.group}",
                        json.dumps({"status": "ok", "at": iso(self.led.now())}))

    def org(self, usd, ws=0.0, age=timedelta(minutes=1)):
        start = api_credits.current_grant(self.pconf["credit_pool"], self.led.now())["start"]
        self.led.set_kv(f"api_credits:cost:{self.group}", json.dumps({
            "fetched_at": iso(self.led.now() - age), "cycle_start": iso(start),
            "org_usd": usd, "workspace_usd": ws}))

    def snap(self):
        return api_credits.snapshot(self.led, self.name, self.pconf)

    def gateway(self):
        with mock.patch.object(api_credits.subprocess, "run", keys()):
            return api_credits._build_gateway(self.led, self.name, self.pconf,
                                              lambda *a, **k: None)


class GrantSourceTextTests(unittest.TestCase):
    def test_only_the_two_known_sources_are_named(self):
        for source in ("synthesized", "hand-entered"):
            self.assertEqual(api_credits.grant_source_text({"grant_source": source}), source)
        for snap in (None, {}, {"grant_source": None}, {"grant_source": "guessed"}):
            with self.subTest(snap=snap):
                self.assertIsNone(api_credits.grant_source_text(snap))


class AutomaticGrantLineTests(AutoBase):
    def test_no_configuration_is_ok_with_the_presumed_pool(self):
        self.build()
        s = self.snap()
        self.assertEqual(s["state"], "ok")
        self.assertEqual((s["pool_usd"], s["allowance_usd"]), (300.0, 300.0))
        self.assertEqual(s["grant_source"], "synthesized")
        self.assertFalse(s["grant_confirmed"])
        self.assertEqual((s["cycle_start"], s["cycle_end"]),
                         ("2026-12-15T00:00:00+00:00", "2027-01-15T00:00:00+00:00"))
        self.assertEqual(s["remaining_usd"], 290.0)
        self.assertIn("synthesized", api_credits.describe(s, self.led.now()))

    def test_fresh_stale_and_missing_org_readings(self):
        self.build()
        self.org(100.0)
        self.assertEqual(self.snap()["remaining_usd"], 190.0)
        self.org(100.0, age=timedelta(hours=3))          # stale: Mahler spend only
        self.assertEqual(self.snap()["remaining_usd"], 290.0)
        self.led.set_kv(f"api_credits:cost:{self.group}", "{}")  # missing
        self.assertEqual(self.snap()["remaining_usd"], 290.0)

    def test_explicit_cap_is_a_lower_hard_cap_near_cycle_end(self):
        self.build("allowance_usd = 40\n")
        self.assertEqual(self.snap()["remaining_usd"], 40.0)
        self.assertEqual(self.snap()["allowance_usd"], 40.0)
        self.clock.now = datetime(2027, 1, 14, 6, tzinfo=UTC)
        self.key_ok()
        self.org(10.0)
        s = self.snap()
        self.assertNotIn("burst", s)
        self.assertNotIn("burst_window", s)
        self.assertEqual(s["remaining_usd"], 40.0)
        self.assertEqual(s["reservation_ceiling_usd"], 40.0)

    def test_zero_cap_is_a_stop(self):
        self.build("allowance_usd = 0\n")
        self.assertEqual(self.snap()["state"], "hard")

    def test_cap_above_the_active_pool_clamps_to_it(self):
        self.build("pool_usd = 100\nallowance_usd = 100\npresumed_monthly_usd = 50\n")
        self.assertEqual(self.snap()["allowance_usd"], 50.0)    # the synthesized pool
        self.build("pool_usd = 260\nallowance_usd = 260\npresumed_monthly_usd = 200\n"
                   "[[api_credits.grants]]\ngranted_at = \"2026-12-15\"\n"
                   "expires_at = \"2027-01-15T00:00:00Z\"\npool_usd = 150\n")
        self.assertEqual(self.snap()["allowance_usd"], 150.0)

    def test_ceiling_counts_existing_reservations(self):
        self.build()
        gid = self.snap()["grant_id"]
        self.led.reserve_credit(self.group, gid, "a", 100.0, 290.0)
        s = self.snap()
        self.assertEqual(s["reservation_ceiling_usd"], 290.0)
        self.assertEqual(s["remaining_usd"], 190.0)
        self.org(150.0)
        s = self.snap()
        self.assertEqual(s["remaining_usd"], 140.0)
        self.assertEqual(s["reservation_ceiling_usd"], 240.0)

    def test_lagging_org_reading_keeps_the_safety_margin(self):
        self.build()
        gid = self.snap()["grant_id"]
        self.led.reserve_credit(self.group, gid, "a", 295.0, 300.0)
        self.org(0.0)
        s = self.snap()
        self.assertEqual(s["remaining_usd"], -5.0)
        self.assertEqual(s["state"], "hard")
        self.assertEqual(s["reservation_ceiling_usd"], 290.0)
        self.assertIsNone(self.gateway().grant_fn())

    def test_gateway_refuses_at_the_computed_ceiling(self):
        self.build("allowance_usd = 1\n")
        gw = self.gateway()
        conn = FakeUpstream(200, json.dumps({"usage": {}}).encode())
        gw.connect = lambda: conn
        token = gw.register(1)
        big = {**MESSAGE, "max_tokens": 8000}                # ~$0.08
        self.led.reserve_credit(self.group, self.snap()["grant_id"], "pad", 0.95, 1.0)
        status, _, _ = gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                 json.dumps(big).encode())
        self.assertEqual(status, 402)
        self.assertIsNone(conn.sent)

    def test_synthesized_grant_opens_the_gateway(self):
        self.build()
        grant = self.gateway().grant_fn()
        self.assertEqual(grant["id"], "2026-12-15")
        self.assertEqual(grant["ceiling_usd"], 290.0)

    def test_balance_too_low_blocks_the_cycle_and_the_next_one_proceeds(self):
        self.build()
        gid = self.snap()["grant_id"]
        self.led.set_kv(f"api_credits:exhausted:{self.group}", json.dumps({"grant_id": gid}))
        self.assertEqual(self.snap()["state"], "no_credit")
        self.assertIsNone(self.gateway().grant_fn())
        self.clock.now = datetime(2027, 1, 15, 0, 1, tzinfo=UTC)
        self.key_ok()
        self.assertEqual(self.snap()["state"], "ok")

    def test_validation_of_presumed_monthly_usd(self):
        self.assertEqual(api_credits.DEFAULT_API_CREDITS["presumed_monthly_usd"], 300.0)
        for bad in ("-1", "inf", "nan", '"x"'):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "presumed_monthly_usd"):
                load(f"presumed_monthly_usd = {bad}\n", base=AUTO_TOML)


class PlanModelTests(AutoBase):
    def argv(self, role):
        with mock.patch.object(platforms, "sdk_run_exe", return_value="/x/mahler-sdk-run"):
            a = platforms.agent_sdk_argv(self.pconf, "p", "/wt", role, run_dir="/r")
        return a[a.index("--model") + 1]

    def test_defaults_allow_opus_and_plan_model(self):
        allowed = api_credits.DEFAULT_API_CREDITS["allowed_models"]
        for model in (SONNET_56, OPUS_56, "claude-sonnet-5-5"):
            self.assertIn(model, allowed)
        self.assertNotIn(OPUS, allowed)
        base = config.DEFAULTS["platforms"]["claude-api"]
        self.assertEqual((base["model"], base["plan_model"]), (SONNET_56, OPUS_56))

    def test_built_in_prices_cover_the_5_6_models(self):
        rates = api_credits.MODEL_PRICING
        self.assertEqual(rates[SONNET_56], {"input": 2.0, "output": 10.0,
                                            "cache_write": 2.5, "cache_read": 0.10})
        self.assertEqual(rates[OPUS_56], {"input": 4.0, "output": 20.0,
                                          "cache_write": 5.0, "cache_read": 0.20})
        self.assertIn("claude-sonnet-5-5", rates)

    def test_argv_uses_opus_for_plan_and_design_only(self):
        self.build()
        for role in ("plan", "design"):
            self.assertEqual(self.argv(role), OPUS_56)
        for role in ("sort", "build", "fix", "review"):
            self.assertEqual(self.argv(role), SONNET_56)

    def test_default_models_are_usable_for_every_role(self):
        self.build()
        for role in ("plan", "design", "build", "sort", "fix", "review"):
            self.assertEqual(router.usage_state(self.led, self.name, self.pconf, role=role)[0], "ok")

    def test_rejected_plan_model_blocks_plan_but_not_build(self):
        # A rejection is recorded from the run that hit it; routing asks by role.
        self.build()
        model_availability.reject(self.led, self.name, self.pconf,
                                  {"role": "sort", "configured_model": OPUS_56},
                                  {"model_diagnostic": "data retention enabled"})
        for role in ("plan", "design"):
            record = model_availability.blocked(self.led, self.name, self.pconf, role)
            self.assertEqual(record["diagnostic"], "data retention enabled")
        for role in ("sort", "build", "fix", "review"):
            self.assertIsNone(model_availability.blocked(self.led, self.name, self.pconf, role))

    def test_non_credit_sdk_platform_ignores_plan_model(self):
        with mock.patch.object(platforms, "sdk_run_exe", return_value="/x"):
            a = platforms.agent_sdk_argv({"model": "m", "plan_model": "p"}, "x", "/wt", "plan")
        self.assertEqual(a[a.index("--model") + 1], "m")

    def test_unpriced_opus_blocks_plan_design_only(self):
        self.build('allowed_models = ["claude-sonnet-5-6", "claude-opus-5-5"]\n')
        self.pconf["plan_model"] = OPUS
        self.assertNotIn(OPUS, api_credits.model_pricing(self.pconf["credit_pool"]))
        for role in ("plan", "design"):
            state, detail = router.usage_state(self.led, self.name, self.pconf, role=role)
            self.assertEqual(state, "hard")
            self.assertIn(OPUS, detail)
        for role in ("build", "sort", "fix", "review", None):
            self.assertEqual(router.usage_state(self.led, self.name, self.pconf, role=role)[0], "ok")

    def test_partial_pricing_is_not_pricing(self):
        self.build('allowed_models = ["claude-sonnet-5-6", "claude-opus-5-5"]\n'
                   '[api_credits.model_pricing."claude-opus-5-5"]\ninput = 5.0\noutput = 25.0\n')
        self.pconf["plan_model"] = OPUS
        self.assertNotIn(OPUS, api_credits.model_pricing(self.pconf["credit_pool"]))
        self.assertEqual(router.usage_state(self.led, self.name, self.pconf, role="plan")[0], "hard")
        self.assertEqual(router.usage_state(self.led, self.name, self.pconf, role="build")[0], "ok")

    def test_complete_pricing_enables_plan_design(self):
        self.build('allowed_models = ["claude-sonnet-5-6", "claude-opus-5-5"]\n'
                   '[api_credits.model_pricing."claude-opus-5-5"]\ninput = 5.0\noutput = 25.0\n'
                   'cache_write = 6.25\ncache_read = 0.5\n')
        self.pconf["plan_model"] = OPUS
        for role in ("plan", "design"):
            self.assertEqual(router.usage_state(self.led, self.name, self.pconf, role=role)[0], "ok")

    def test_gateway_rejects_unpriced_request_without_forwarding(self):
        self.build()
        upstream = FakeUpstream(200, b"{}")
        gw = make_gateway(self.led, {"id": "g1", "ceiling_usd": 100.0,
                                     "end": datetime(2027, 1, 15, tzinfo=UTC)},
                          upstream=upstream, allowed_models=(OPUS,),
                          pricing=api_credits.model_pricing(self.pconf["credit_pool"]))
        token = gw.register(1)
        status, _, _ = gw.handle("POST", "/v1/messages", {"x-api-key": token},
                                 json.dumps({**MESSAGE, "model": OPUS}).encode())
        self.assertEqual(status, 400)
        self.assertIsNone(upstream.sent)

    def test_estimate_and_price_usage_reject_unpriced_models(self):
        with self.assertRaises(ValueError):
            api_credits.estimate_request_cost({**MESSAGE, "model": OPUS},
                                              api_credits.MODEL_PRICING, 8192)
        with self.assertRaises(ValueError):
            api_credits.price_usage({"input_tokens": 1}, api_credits.MODEL_PRICING, OPUS)

    def test_partial_override_of_a_priced_model_still_merges(self):
        self.build('[api_credits.model_pricing."claude-sonnet-5-5"]\noutput = 1.0\n')
        merged = api_credits.model_pricing(self.pconf["credit_pool"])["claude-sonnet-5-5"]
        self.assertEqual((merged["input"], merged["output"]), (2.0, 1.0))

    def test_runner_launch_uses_opus_for_design_and_planned_sort(self):
        self.build()
        ctx = mock.MagicMock()
        ctx.cfg = self.cfg
        ctx.led = self.led
        with tempfile.TemporaryDirectory() as run_dir:
            ctx.policy.return_value = {"run_timeout_minutes": 60, "path": run_dir}
            prep = {"worktree": run_dir, "run_dir": run_dir,
                    "branch": "mahler/1-x", "base_ref": "main"}
            cases = [
                ("design", {"number": 1, "labels": "[]"}, None, OPUS_56),
                ("sort", {"number": 2, "labels": '["type:goal"]'}, "plan", OPUS_56),
                ("sort", {"number": 3, "labels": '["type:goal"]'}, None, OPUS_56),
                ("sort", {"number": 4, "labels": '["size:s"]'}, "sort", SONNET_56),
                ("build", {"number": 5, "labels": "[]"}, "build", SONNET_56),
            ]
            for role, item, routing_role, expected_model in cases:
                with self.subTest(role=role, number=item["number"], routing_role=routing_role):
                    run_id = self.led.create_run(
                        project="x", number=item["number"], role=role,
                        platform=self.name, size="m", model="m",
                        configured_model="m", effort="default", explore=0,
                        routing_role=routing_role, epoch=0, status="running", est_mins=1.0,
                    )
                    with mock.patch.object(platforms, "sdk_run_exe", return_value="/x/mahler-sdk-run"), \
                            mock.patch.object(runner, "run_env", return_value={}), \
                            mock.patch.object(runner, "spawn", return_value=123) as spawn:
                        runner.launch(ctx, "x", item, role, self.name, run_id, 1, "prompt", prep)
                    argv = spawn.call_args.args[0]
                    self.assertEqual(argv[argv.index("--model") + 1], expected_model)


SPEND_LIMIT_MSG = (
    "API Error: 400 You have reached your specified workspace API usage limits. "
    "You will regain access on 2027-01-01 at 00:00 UTC."
)


class WorkspaceSpendLimitTests(AutoBase):
    NOW = datetime(2026, 12, 27, 1, 37, tzinfo=UTC)

    def test_platforms_detects_and_parses_workspace_spend_limit(self):
        self.assertTrue(platforms.is_workspace_spend_limit(SPEND_LIMIT_MSG))
        self.assertEqual(
            platforms.regain_access_at(SPEND_LIMIT_MSG),
            datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
        )
        self.assertIsNone(platforms.regain_access_at("You have reached your specified workspace API usage limits."))
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "run.log")
            with open(log_path, "w") as fh:
                fh.write(json.dumps({
                    "type": "result",
                    "is_error": True,
                    "errors": [SPEND_LIMIT_MSG],
                    "total_cost_usd": 0.0,
                }) + "\n")
            log = platforms.read_log(log_path, "agent-sdk")
        self.assertTrue(log["spend_limit"])
        self.assertEqual(log["spend_limit_until"], "2027-01-01T00:00:00+00:00")
        self.assertTrue(log["quota_hit"])

    def test_gateway_and_after_run_park_until_named_date_ping_once_and_expire(self):
        from mahler.console import state as console_state
        self.build()
        upstream = FakeUpstream(400, json.dumps({
            "type": "error",
            "error": {"type": "invalid_request_error", "message": SPEND_LIMIT_MSG},
        }).encode())
        gw = make_gateway(
            self.led,
            {"id": "2026-12-15", "ceiling_usd": 100.0, "end": datetime(2027, 1, 15, tzinfo=UTC)},
            upstream=upstream,
            allowed_models=(SONNET_56,),
            pricing=api_credits.model_pricing(self.pconf["credit_pool"]),
            group=self.group,
        )
        token = gw.register(1)
        status, _, _ = gw.handle(
            "POST", "/v1/messages", {"x-api-key": token},
            json.dumps({**MESSAGE, "model": SONNET_56}).encode(),
        )
        self.assertEqual(status, 400)
        self.assertEqual(len(gw.pings), 1)
        self.assertIn("2027-01-01 00:00 UTC", gw.pings[0][0][1])

        # after_run on the same error does not send a duplicate ping
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "run.log")
            with open(log_path, "w") as fh:
                fh.write(json.dumps({
                    "type": "result", "is_error": True,
                    "errors": [SPEND_LIMIT_MSG], "total_cost_usd": 0.0,
                }) + "\n")
            log = platforms.read_log(log_path, "agent-sdk")
            ctx = mock.MagicMock(led=self.led, cfg=self.cfg)
            ctx.ping = lambda *a, **kw: gw.pings.append((a, kw))
            api_credits.after_run(ctx, {"id": 1, "platform": self.name, "log_path": log_path},
                                  self.pconf, log)
        self.assertEqual(len(gw.pings), 1)

        snap = self.snap()
        self.assertEqual(snap["state"], "no_credit")
        self.assertEqual(snap["spend_limit_until"], "2027-01-01T00:00:00+00:00")
        desc = api_credits.describe(snap, self.led.now())
        self.assertIn("2027-01-01 00:00 UTC", desc)
        self.assertEqual(router.usage_state(self.led, self.name, self.pconf)[0], "no_credit")

        # Console quota card surfaces the spend-limit end time and reason
        row = console_state._quota_row(self.cfg, self.led, None, self.name, [self.name], [self.name], {})
        self.assertEqual(row["state"], "no_credit")
        self.assertEqual(row["until"], datetime(2027, 1, 1, 0, 0, tzinfo=UTC))
        self.assertIn("2027-01-01 00:00 UTC", row["detail"])

        # Hold lifts automatically at 2027-01-01 00:00 UTC
        self.clock.now = datetime(2027, 1, 1, 0, 0, tzinfo=UTC)
        self.assertEqual(self.snap()["state"], "ok")
        self.assertEqual(router.usage_state(self.led, self.name, self.pconf)[0], "ok")

    def test_missing_date_uses_bounded_backoff_and_single_ping(self):
        self.build()
        pings = []
        msg = "API Error: 400 You have reached your specified workspace API usage limits."
        ctx = mock.MagicMock(led=self.led, cfg=self.cfg)
        ctx.ping = lambda title, body, **kw: pings.append((title, body, kw))
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "run.log")
            with open(log_path, "w") as fh:
                fh.write(json.dumps({
                    "type": "result", "is_error": True,
                    "errors": [msg], "total_cost_usd": 0.0,
                }) + "\n")
            log = platforms.read_log(log_path, "agent-sdk")
            api_credits.after_run(ctx, {"id": 1, "platform": self.name, "log_path": log_path},
                                  self.pconf, log)
            self.assertEqual(self.snap()["state"], "no_credit")
            first_until = api_credits.parse(self.snap()["spend_limit_until"])
            self.assertEqual(first_until, self.NOW + timedelta(minutes=60))
            self.assertEqual(len(pings), 1)

            # After 60m expires, another failure backs off 120m without re-pinging
            self.clock.now = first_until
            self.assertEqual(self.snap()["state"], "ok")
            api_credits.after_run(ctx, {"id": 2, "platform": self.name, "log_path": log_path},
                                  self.pconf, log)
            second_until = api_credits.parse(self.snap()["spend_limit_until"])
            self.assertEqual(second_until, first_until + timedelta(minutes=120))
            self.assertEqual(len(pings), 1)


if __name__ == "__main__":
    unittest.main()
