from contextlib import closing
"""Scorecard CLI contract, using only an isolated ledger."""
from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import json
import unittest
from unittest.mock import Mock, patch

import tests
from mahler.cli import build_parser
from mahler.ledger import Ledger


class TrelloPollCliTests(unittest.TestCase):
    def test_command_routes_and_drains_without_scheduler_or_runner(self):
        from mahler import config
        from tests.test_trello import settings
        from tests.test_trello_poll import action
        import copy
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["trello"] = settings()
        cfg["projects"] = {"x": {"repo": "x/y", "path": "/unused", "enabled": True}}
        with closing(Ledger(":memory:")) as led:
            led.upsert_item("x", 1, state="needs_you")
            led.remember_trello_card("x", 1, "card1")
            led.set_kv("trello_poll_cursor:board1", "2026-12-08T12:00:00+00:00")
            client = Mock()
            client.resolve.return_value = {"board_id": "board1", "lists": settings()["lists"]}
            client.lists = settings()["lists"]
            client.board_actions.return_value = [action(1, "synthetic answer")]
            gh = Mock()
            lock = Mock()
            args = build_parser(cfg).parse_args(["trello-poll"])
            with patch("mahler.scheduler.take_trello_poll_lock", return_value=lock), \
                 patch("mahler.trello.Client", return_value=client), \
                 patch("mahler.scheduler.Ctx.gh", return_value=gh), \
                 patch("mahler.scheduler.main_tick") as tick, \
                 patch("mahler.scheduler.schedule") as schedule, \
                 patch("mahler.runner.launch") as launch:
                self.assertIsNone(args.fn(args, cfg, led))
            gh.comment.assert_called_once_with(1, "synthetic answer", agent=False)
            tick.assert_not_called()
            schedule.assert_not_called()
            launch.assert_not_called()
            lock.close.assert_called_once()

    def test_poll_runs_while_tick_lock_held_and_serializes_polls(self):
        from mahler import config, scheduler
        from tests.test_trello import settings
        from tests.test_trello_poll import action
        import copy
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["trello"] = settings()
        cfg["projects"] = {"x": {"repo": "x/y", "path": "/unused", "enabled": True}}
        tick = scheduler.take_lock()
        self.assertIsNotNone(tick)
        self.addCleanup(tick.close)
        seen = {}
        with closing(Ledger(":memory:")) as led:
            led.upsert_item("x", 1, state="needs_you")
            led.remember_trello_card("x", 1, "card1")
            led.set_kv("trello_poll_cursor:board1", "2026-12-08T12:00:00+00:00")
            client = Mock()
            client.resolve.return_value = {"board_id": "board1", "lists": settings()["lists"]}
            client.lists = settings()["lists"]

            def actions(*a, **k):
                seen["second"] = scheduler.take_trello_poll_lock()
                return [action(1, "synthetic answer")]
            client.board_actions.side_effect = actions
            gh = Mock()
            args = build_parser(cfg).parse_args(["trello-poll"])
            out = io.StringIO()
            with patch("mahler.trello.Client", return_value=client), \
                 patch("mahler.scheduler.Ctx.gh", return_value=gh), \
                 redirect_stdout(out):
                args.fn(args, cfg, led)
            self.assertNotIn("another", out.getvalue())
            gh.comment.assert_called_once_with(1, "synthetic answer", agent=False)
            self.assertIsNone(seen["second"])
            after = scheduler.take_trello_poll_lock()
            self.assertIsNotNone(after)
            after.close()
            # replaying the same action must not duplicate the comment
            with patch("mahler.trello.Client", return_value=client), \
                 patch("mahler.scheduler.Ctx.gh", return_value=gh), \
                 redirect_stdout(io.StringIO()):
                args.fn(args, cfg, led)
            gh.comment.assert_called_once()
            if seen["second"]:
                seen["second"].close()


class ScorecardTests(unittest.TestCase):
    def test_by_recipe_filters_and_default_output_stays_unchanged(self):
        led = Ledger(':memory:', clock=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.addCleanup(led.close)
        led.upsert_item('p', 1)
        rid = led.create_run(project='p', number=1, role='build', platform='slot',
                             size='s', epoch=1, status='ended', outcome='DONE',
                             pid=1, exit_code=0, cost_usd=2, actual_mins=3)
        def invoke(*flags):
            args = build_parser({}).parse_args(['scorecard', '--project', 'p', *flags])
            out = io.StringIO()
            with redirect_stdout(out):
                args.fn(args, {}, led)
            return out.getvalue()
        before = [invoke(*flags) for flags in ((), ('--json',), ('--raw',))]
        led.update_run(rid, recipe_sha='123456abcdef')
        self.assertEqual(before, [invoke(*flags) for flags in ((), ('--json',), ('--raw',))])
        rows = json.loads(invoke('--by-recipe', '--json', '--role', 'build', '--size', 's'))
        self.assertEqual(rows[0]['recipe_sha'], '123456abcdef')
        self.assertEqual(json.loads(invoke('--by-recipe', '--raw')), rows)
        self.assertEqual(json.loads(invoke('--by-recipe', '--json', '--role', 'fix')), [])
        self.assertIn('123456abcdef', invoke('--by-recipe'))

    def test_text_json_and_legacy_raw(self):
        led = Ledger(':memory:', clock=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.addCleanup(led.close)
        led.upsert_item('p', 1)
        led.set_state('p', 1, 'working')
        led.set_state('p', 1, 'done')
        led.upsert_item('p', 2, state='done')
        def invoke(*flags):
            args = build_parser({}).parse_args(['scorecard', '--project', 'p', '--since', '30d', *flags])
            out = io.StringIO()
            with redirect_stdout(out):
                args.fn(args, {}, led)
            return out.getvalue()
        payload = json.loads(invoke('--json'))
        self.assertEqual(payload['completion']['autonomous'], 1)
        self.assertEqual(payload['completion']['unknown'], 1)
        self.assertEqual(payload['completion']['percentage'], 100)
        self.assertEqual(payload['attempts'], json.loads(invoke('--raw')))
        text = invoke()
        self.assertIn('1/1 (100.0%)', text)
        self.assertIn('1 autonomous · 0 human-assisted · 1 unknown', text)
        self.assertIn(payload['completion']['limitation'], text)
        self.assertIn('No attempts in this window.', text)


class UnstickTests(unittest.TestCase):
    def test_recognized_waits_only_and_blocker_is_respected(self):
        with closing(Ledger(":memory:")) as led:
            led.upsert_item("p", 1, state="needs_you", pr=10,
                question="PR #10: waiting for failed-job rerun attempt after 60 min")
            led.upsert_item("p", 2, state="needs_you", question="Which account?")
            led.upsert_item("p", 3, state="parked", depends="[4]")
            led.upsert_item("p", 4, state="ready")
            led.set_kv("blocked-deps:p#3", "[4]")
            led.set_kv("ci_blocker:p", '{"number": 4}')
            args = build_parser({}).parse_args(["unstick", "p"])
            cfg = {"projects": {"p": {"repo": "p/r", "path": "/unused"}}}
            with redirect_stdout(io.StringIO()):
                args.fn(args, cfg, led)
            self.assertEqual(led.item("p", 1)["state"], "verifying")
            self.assertEqual(led.item("p", 2)["state"], "needs_you")
            self.assertEqual(led.item("p", 3)["state"], "parked")
            led.set_state("p", 4, "done")
            with redirect_stdout(io.StringIO()):
                args.fn(args, cfg, led)
            self.assertEqual(led.item("p", 3)["state"], "ready")


class PrioritizeTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(":memory:", clock=lambda: datetime(
            2026, 10, 1, tzinfo=timezone.utc))
        self.addCleanup(self.led.close)
        self.cfg = {"defaults": {}, "projects": {
            "enabled": {"enabled": True}, "disabled": {"enabled": False}}}

    def invoke(self, project, duration):
        args = build_parser(self.cfg).parse_args(["prioritize", project, duration])
        out = io.StringIO()
        with redirect_stdout(out):
            args.fn(args, self.cfg, self.led)
        return out.getvalue()

    def test_start_and_stop_use_shared_ledger_state(self):
        out = self.invoke("enabled", "1d")
        self.assertIn("enabled: prioritized until 2026-10-02T00:00:00+00:00", out)
        self.assertEqual(self.led.priority_boost()["project"], "enabled")
        self.assertEqual(self.invoke("enabled", "off").strip(),
                         "enabled: priority boost stopped")
        self.assertIsNone(self.led.priority_boost())

    def test_rejects_disabled_unknown_invalid_and_nonmatching_stop(self):
        for project in ("disabled", "unknown"):
            with self.subTest(project=project), self.assertRaisesRegex(ValueError, "not enabled"):
                self.invoke(project, "1h")
        with self.assertRaises(SystemExit):
            build_parser(self.cfg).parse_args(["prioritize", "enabled", "2h"])
        with self.assertRaisesRegex(ValueError, "no matching priority boost"):
            self.invoke("enabled", "off")
