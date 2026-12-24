"""Ending a claim without shipping puts the item back where it was (mahler#2322)."""

import contextlib
import copy
import io
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import tests
from mahler import cli, config, presence, scheduler, sync, tick, waits
from mahler.ledger import Ledger
from mahler.mcp import serve

HELD_STATES = ("inbox", "ready", "plan-check", "parked", "needs_you", "waiting",
               "failed", "verifying")


class Clock:
    def __init__(self):
        self.t = datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


class ClaimCase(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ("MAHLER_RUN_ID", "MAHLER_PROJECT", "MAHLER_ISSUE", "MAHLER_EPOCH"):
            os.environ.pop(name, None)
        self.clock = Clock()
        self.led = Ledger(":memory:", clock=self.clock)
        self.addCleanup(self.led.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"] = {"p": {"enabled": True, "repo": "o/r", "max_parallel": 50}}

    # -- helpers ----------------------------------------------------------

    def held_item(self, n, state):
        """An item in `state` carrying the data a claim must not disturb."""
        self.led.upsert_item("p", n, title="t")
        fields = {"attempts": 2, "question": "Which one?",
                  "options": json.dumps(["a", "b"])}
        if state == "verifying":
            fields.update(pr=41, sorted_at="2026-09-01T00:00:00Z")
        self.led.upsert_item("p", n, **fields)
        self.clock.advance(seconds=1)
        self.led.set_state("p", n, state, "setup")
        self.clock.advance(minutes=1)
        return dict(self.led.item("p", n))

    def cli_claim(self, n, holder="you", steal=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.cmd_claim(SimpleNamespace(item=("p", n), holder=holder, steal=steal),
                                 self.cfg, self.led)
        return code, out.getvalue()

    def cli_release(self, n, holder="you"):
        with contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_release(SimpleNamespace(target=f"p#{n}", holder=holder),
                            self.cfg, self.led)

    def mcp_call(self, tool, **arguments):
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": tool, "arguments": arguments}}
        stdout = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(request) + "\n")), \
                patch.object(sys, "stdout", stdout):
            serve(self.cfg, self.led)
        return json.loads(stdout.getvalue())["result"]["content"][0]

    def expire(self):
        self.clock.advance(days=1)
        with patch.object(presence, "last_claude_activity", return_value=None):
            tick.expire(scheduler.Ctx(self.cfg, self.led))

    def orphan(self, n):
        lease = self.led.lease("p", n, live_only=False)
        self.led.release("p", n, holder=lease["holder"], epoch=lease["epoch"], to_state=None)
        tick.sweep_orphans(scheduler.Ctx(self.cfg, self.led))

    def assert_restored(self, n, before):
        item = self.led.item("p", n)
        self.assertIsNone(self.led.lease("p", n, live_only=False))
        for field in ("state", "question", "options", "attempts", "pr", "sorted_at"):
            self.assertEqual(item[field], before[field], field)
        self.assertIsNone(item["claim_prev_state"])


class EndingAClaimTests(ClaimCase):
    def assert_end_restores_each_state(self, end):
        for n, state in enumerate(HELD_STATES, start=1):
            with self.subTest(state=state):
                before = self.held_item(n, state)
                self.assertEqual(self.cli_claim(n)[0], 0)
                self.assertEqual(self.led.item("p", n)["state"], "working")
                end(n)
                self.assert_restored(n, before)

    def test_cli_release_restores_the_state(self):
        self.assert_end_restores_each_state(self.cli_release)

    def test_mcp_claim_and_release_restore_the_state(self):
        for n, state in enumerate(HELD_STATES, start=1):
            with self.subTest(state=state):
                before = self.held_item(n, state)
                self.mcp_call("claim", project="p", number=n, holder="agy")
                self.assertEqual(self.led.item("p", n)["state"], "working")
                self.mcp_call("release", project="p", number=n, holder="agy")
                self.assert_restored(n, before)

    def test_interactive_expiry_restores_the_state(self):
        self.assert_end_restores_each_state(lambda n: self.expire())

    def test_orphan_sweep_restores_the_state(self):
        self.assert_end_restores_each_state(self.orphan)

    def test_orphan_sweep_reports_the_state_it_set(self):
        self.held_item(1, "parked")
        self.cli_claim(1)
        lease = self.led.lease("p", 1)
        self.led.release("p", 1, holder=lease["holder"], to_state=None)
        ctx = scheduler.Ctx(self.cfg, self.led)
        tick.sweep_orphans(ctx)
        self.assertRegex("\n".join(ctx.lines), r"p#1: .*returned to parked")

    def test_wait_record_still_applies_after_release(self):
        self.held_item(1, "ready")
        waits.hold(self.led, "p", 1, "github", "outage", resume="verifying", wake={"pr": 4})
        record = waits.load(self.led, "p", 1)
        self.clock.advance(minutes=1)
        self.cli_claim(1)
        self.clock.advance(minutes=1)
        self.cli_release(1)
        self.assertEqual(waits.load(self.led, "p", 1), record)
        self.clock.advance(hours=1)
        tick_ctx = scheduler.Ctx(self.cfg, self.led)
        waits._recheck_item(tick_ctx, "p", self.led.item("p", 1))
        self.assertEqual(self.led.item("p", 1)["state"], "verifying")


class NothingSavedTests(ClaimCase):
    """A displaced autonomous build, or a claim made before the column existed."""

    def check(self, expected, **fields):
        self.led.upsert_item("p", 1, state="working", **fields)
        self.cli_claim(1)
        self.cli_release(1)
        self.assertEqual(self.led.item("p", 1)["state"], expected)

    def test_with_a_pr_resumes_verifying(self):
        self.check("verifying", pr=9, sorted_at="2026-09-01T00:00:00Z")

    def test_sorted_resumes_ready(self):
        self.check("ready", sorted_at="2026-09-01T00:00:00Z")

    def test_unsorted_resumes_inbox(self):
        self.check("inbox")

    def test_displaced_auto_run(self):
        self.led.upsert_item("p", 1, state="working", sorted_at="2026-09-01T00:00:00Z")
        self.led.claim("p", 1, "run:1", "auto", 10)
        code, out = self.cli_claim(1)
        self.assertEqual(code, 0)
        self.assertIn("step aside", out)
        self.cli_release(1)
        self.assertEqual(self.led.item("p", 1)["state"], "ready")

    def test_auto_expiry_still_gives_ready(self):
        self.led.upsert_item("p", 1, state="working")
        self.led.claim("p", 1, "run:1", "auto", 10)
        self.expire()
        self.assertEqual(self.led.item("p", 1)["state"], "ready")


class SavedStateTests(ClaimCase):
    def test_reclaim_and_steal_keep_the_saved_state(self):
        before = self.held_item(1, "needs_you")
        self.cli_claim(1)
        self.cli_claim(1)
        self.cli_claim(1, holder="other", steal=True)
        self.cli_release(1, holder="other")
        self.assert_restored(1, before)

    def test_claim_after_an_unswept_expiry_keeps_the_saved_state(self):
        before = self.held_item(1, "parked")
        self.cli_claim(1)
        self.clock.advance(days=1)
        self.cli_claim(1, holder="later")
        self.cli_release(1, holder="later")
        self.assert_restored(1, before)

    def test_owner_command_during_the_claim_wins(self):
        self.held_item(1, "ready")
        self.cli_claim(1)
        sync._apply_instruction(scheduler.Ctx(self.cfg, self.led), "p",
                                self.led.item("p", 1), "park", None, is_owner=True)
        self.cli_release(1)
        self.assertEqual(self.led.item("p", 1)["state"], "parked")

    def test_any_transition_out_of_working_clears_the_saved_state(self):
        for n, state in enumerate(("verifying", "done", "shipped", "ready", "inbox"), start=1):
            with self.subTest(state=state):
                self.held_item(n, "parked")
                self.cli_claim(n)
                self.assertEqual(self.led.item("p", n)["claim_prev_state"], "parked")
                self.led.set_state("p", n, state, "moved on")
                self.assertIsNone(self.led.item("p", n)["claim_prev_state"])


class FinishedWorkTests(ClaimCase):
    def setup_finished(self, n, state):
        self.led.upsert_item("p", n, state=state)
        events = self.led.q1("SELECT COUNT(*) AS c FROM events")["c"]
        return dict(self.led.item("p", n)), events

    def assert_untouched(self, n, before, events):
        self.assertIsNone(self.led.lease("p", n, live_only=False))
        self.assertEqual(dict(self.led.item("p", n)), before)
        self.assertEqual(self.led.q1("SELECT COUNT(*) AS c FROM events")["c"], events)

    def test_cli_claim_refused(self):
        for n, state in enumerate(("shipped", "done"), start=1):
            with self.subTest(state=state):
                before, events = self.setup_finished(n, state)
                for steal in (False, True):
                    code, out = self.cli_claim(n, steal=steal)
                    self.assertEqual(code, 1)
                    self.assertIn(state, out)
                    self.assertIn("mahler add p", out)
                self.assert_untouched(n, before, events)

    def test_mcp_claim_refused(self):
        for n, state in enumerate(("shipped", "done"), start=1):
            with self.subTest(state=state):
                before, events = self.setup_finished(n, state)
                content = self.mcp_call("claim", project="p", number=n, holder="agy",
                                        steal=True)
                self.assertTrue(content["isError"])
                self.assertIn(state, content["text"])
                self.assert_untouched(n, before, events)

    def test_reopened_item_is_claimable(self):
        self.led.upsert_item("p", 1, state="shipped")
        self.led.set_state("p", 1, "ready", "reopened")
        self.assertEqual(self.cli_claim(1)[0], 0)


class MigrationTests(unittest.TestCase):
    def test_existing_database_gains_the_columns(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.db")
            led = Ledger(path)
            led.upsert_item("p", 1, state="parked")
            for column in ("claim_prev_state", "claim_prev_changed_at"):
                led.con.execute(f"ALTER TABLE items DROP COLUMN {column}")
            led.close()
            led = Ledger(path)
            self.addCleanup(led.close)
            led.claim_working("p", 1, "claimed")
            self.assertEqual(led.item("p", 1)["claim_prev_state"], "parked")


if __name__ == "__main__":
    unittest.main()
