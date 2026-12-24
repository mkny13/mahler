"""Synthetic-only tests for outbound Trello intake."""
import copy
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch
from datetime import datetime, timezone

import tests
from mahler import config, scheduler
from mahler.ledger import Ledger
from tests.test_trello import settings


def action(number, text="yes"):
    return {"id": f"a{number:05}", "date": f"2026-12-08T12:{number // 60:02}:{number % 60:02}Z",
            "type": "commentCard", "data": {"board": {"id": "board1"},
            "card": {"id": "card1"}, "text": text}}


class PollTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"] = {"x": {"repo": "x/y", "path": "/unused", "enabled": True}}
        cfg["trello"] = settings()
        self.ctx = scheduler.Ctx(cfg, self.led)
        self.ctx.gh = Mock(return_value=Mock())
        self.led.upsert_item("x", 1, state="needs_you")
        self.led.remember_trello_card("x", 1, "card1")
        self.client = Mock()
        self.client.resolve.return_value = {"board_id": "board1", "lists": settings()["lists"]}
        self.client.lists = settings()["lists"]

    def poll(self):
        from mahler import trello_poll
        with patch("mahler.trello.Client", return_value=self.client):
            trello_poll.poll(self.ctx)

    def test_tick_fallback_does_not_poll_concurrently_with_standalone_poll(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(config, "TRELLO_POLL_LOCK_PATH", os.path.join(directory, "poll.lock")):
            self.client.board_actions.return_value = [action(0)]
            lock = scheduler.take_trello_poll_lock()
            self.assertIsNotNone(lock)
            try:
                with patch("mahler.trello.Client", return_value=self.client):
                    scheduler.trello_poll_fallback(self.ctx)
                self.client.board_actions.assert_not_called()
                self.assertIsNone(self.led.get_kv("trello_poll_cursor:board1"))
            finally:
                lock.close()
            self.poll()
            self.assertIsNotNone(self.led.get_kv("trello_poll_cursor:board1"))

    def test_baseline_then_chronological_routing_and_deduplication(self):
        self.client.board_actions.return_value = [action(0)]
        self.poll()
        self.assertEqual(self.led.q("SELECT * FROM board_events"), [])
        self.assertEqual(self.led.due_actions(), [])
        self.client.board_actions.return_value = [action(2), action(1), action(1), action(0)]
        self.poll()
        self.assertEqual([r["action_id"] for r in self.led.q(
            "SELECT action_id FROM board_events ORDER BY action_date")], ["a00001", "a00002"])
        self.assertEqual([c.args[1] for c in self.ctx.gh.return_value.comment.call_args_list],
                         ["yes", "yes"])
        self.poll()
        self.assertEqual(len(self.led.q("SELECT * FROM board_events")), 2)
        self.assertEqual(self.ctx.gh.return_value.comment.call_count, 2)

    def test_baseline_excludes_older_same_second_but_accepts_later_id(self):
        baseline = action(0)
        baseline["id"] = "b"
        self.client.board_actions.return_value = [baseline]
        self.poll()
        older, newer = action(0), action(0)
        older["id"], newer["id"] = "a", "c"
        self.client.board_actions.return_value = [newer, baseline, older]
        self.poll()
        self.assertEqual([r["action_id"] for r in self.led.q("SELECT action_id FROM board_events")],
                         ["c"])

    def test_full_tenth_page_does_not_insert_or_advance(self):
        self.client.board_actions.return_value = [action(0)]
        self.poll()
        old = self.led.get_kv("trello_poll_cursor:board1")
        page = [action(1)] * 1000
        self.client.board_actions.return_value = page
        with self.assertRaisesRegex(Exception, "10 pages"):
            self.poll()
        self.assertEqual(self.led.get_kv("trello_poll_cursor:board1"), old)
        self.assertEqual(self.led.q("SELECT * FROM board_events"), [])

    def test_overlap_between_pages_and_failed_second_page(self):
        self.client.board_actions.return_value = [action(0)]
        self.poll()
        old = self.led.get_kv("trello_poll_cursor:board1")
        page = [action(2)] * 999 + [action(1)]
        self.client.board_actions.side_effect = [page, RuntimeError("synthetic-token")]
        with self.assertRaises(Exception) as caught:
            self.poll()
        self.assertNotIn("synthetic-token", str(caught.exception))
        self.assertEqual(self.led.get_kv("trello_poll_cursor:board1"), old)
        self.assertEqual(self.led.q("SELECT * FROM board_events"), [])
        self.client.board_actions.side_effect = [page, [action(1)]]
        self.poll()
        self.assertEqual(len(self.led.q("SELECT * FROM board_events")), 2)
        self.assertEqual(self.client.board_actions.call_args.kwargs["before"], "a00001")

    def test_empty_board_baseline_uses_time_before_request(self):
        now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        with patch.object(self.led, "now", return_value=now):
            self.client.board_actions.return_value = []
            self.poll()
        self.assertEqual(self.led.get_kv("trello_poll_cursor:board1"), now.isoformat())
        self.client.board_actions.return_value = [action(1)]
        self.poll()
        self.ctx.gh.return_value.comment.assert_called_once()

    def test_failed_page_and_invalid_foreign_action_do_not_change_cursor(self):
        self.client.board_actions.return_value = [action(0)]
        self.poll()
        old = self.led.get_kv("trello_poll_cursor:board1")
        foreign = action(1)
        foreign["data"]["board"]["id"] = "foreign"
        self.client.board_actions.return_value = [foreign]
        with self.assertRaises(Exception):
            self.poll()
        self.assertEqual(self.led.get_kv("trello_poll_cursor:board1"), old)
        self.assertEqual(self.led.q("SELECT * FROM board_events"), [])

    def test_only_answers_are_drained_and_no_scheduler_or_runner(self):
        self.led.queue_action("capture", "x", payload={"text": "not for poll"})
        self.client.board_actions.return_value = [action(0)]
        self.poll()
        self.client.board_actions.return_value = [action(1, "answer")]
        with patch("mahler.scheduler.schedule") as schedule, \
             patch("mahler.scheduler.main_tick") as tick, \
             patch("mahler.runner.launch") as launch:
            self.poll()
        schedule.assert_not_called()
        tick.assert_not_called()
        launch.assert_not_called()
        self.ctx.gh.return_value.comment.assert_called_once_with(1, "answer", agent=False)
        self.assertEqual(self.led.pending_actions()[0]["kind"], "capture")
        self.assertEqual(json.loads(self.led.q1(
            "SELECT payload FROM console_actions WHERE kind='answer'")[0])["trello_action_id"],
                         "a00001")
