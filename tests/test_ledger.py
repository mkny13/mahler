"""Lease semantics (DESIGN D6) — the part of the kernel that must be right."""

import copy
from contextlib import closing
import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import tomllib
import unittest
from datetime import datetime, timedelta, timezone

import tests
from mahler import config, router
from mahler.ledger import (ESTIMATE_SAMPLE_SQL, Ledger, RoutedLedger, SCHEMA, iso,
                           outcome_not_started, remote_lease_operation)


class Clock:
    def __init__(self):
        self.t = datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


class RecipeVersionMigrationTests(unittest.TestCase):
    def test_old_runs_upgrade_and_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.db")
            old_schema = SCHEMA.replace("    recipe_sha  TEXT,\n", "")
            with closing(sqlite3.connect(path)) as con:
                con.executescript(old_schema)
                con.execute("INSERT INTO runs (project, number, role, platform, epoch, status, started_at) "
                            "VALUES ('p', 1, 'build', 'slot', 1, 'ended', '2026-01-01')")
                con.commit()
            with closing(Ledger(path)) as led:
                self.assertIsNone(led.q1("SELECT recipe_sha FROM runs WHERE id=1")["recipe_sha"])
                led.update_run(1, recipe_sha="123456abcdef")
            with closing(Ledger(path)) as led:
                self.assertEqual(led.q1("SELECT recipe_sha FROM runs WHERE id=1")["recipe_sha"],
                                 "123456abcdef")


class TickHealthLedgerTests(unittest.TestCase):
    @staticmethod
    def stored(led):
        return led.q1("SELECT COUNT(*) AS n FROM tick_health")["n"]

    def test_retention_and_state_survive_migration_and_reopen(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.db")
            with closing(Ledger(path, clock=clock)) as led:
                led.con.execute("DROP TABLE tick_health")
            with closing(Ledger(path, clock=clock)) as led:
                record = {"started_at": iso(clock()), "completed_at": iso(clock()),
                          "elapsed_seconds": 601, "status": "completed",
                          "stalls": [], "skipped_passes": [], "loadavg": None}
                for _ in range(3):
                    led.record_tick_health(record, 600)
                self.assertTrue(led.tick_health_state()["alerted"])
            with closing(Ledger(path, clock=clock)) as led:
                self.assertTrue(led.tick_health_state()["alerted"])
                self.assertEqual(self.stored(led), 3)
                clock.advance(days=8)
                record = dict(record, started_at=iso(clock()), completed_at=iso(clock()),
                              elapsed_seconds=1)
                led.record_tick_health(record, 600)
                self.assertEqual(self.stored(led), 1)
                led.con.executemany(
                    "INSERT INTO tick_health (started_at, completed_at, elapsed_seconds, status, stalls, skipped_passes, loadavg) "
                    "VALUES (?, ?, 1, 'completed', '[]', '[]', NULL)",
                    [(iso(clock()), iso(clock()))] * 10080)
                led.record_tick_health(record, 600)
                self.assertEqual(self.stored(led), 10080)
            with closing(Ledger(path, clock=clock)) as led:
                self.assertEqual(self.stored(led), 10080)
                self.assertEqual(led.tick_health_state()["last_completed"], iso(clock()))
                self.assertFalse(led.tick_health_state()["alerted"])


    def test_slowdown_baseline_survives_the_next_tick_start_and_reopen(self):
        clock = Clock()
        record = {"status": "completed", "stalls": [], "skipped_passes": [], "loadavg": None}

        def add(led, seconds):
            return led.record_tick_health(
                {**record, "started_at": iso(clock()), "completed_at": iso(clock()),
                 "elapsed_seconds": seconds}, 600)[0]

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.db")
            with closing(Ledger(path, clock=clock)) as led:
                for _ in range(100):
                    add(led, 360)
                clock.advance(hours=7)
                self.assertEqual([add(led, 540) for _ in range(4)], [None, None, None, "alert"])
                led.start_tick_health(iso(clock()))
            with closing(Ledger(path, clock=clock)) as led:
                self.assertEqual(led.tick_health_state()["baseline"], 360)


class QueueRankTests(unittest.TestCase):
    def test_existing_item_migrates_with_no_rank(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.db")
            with closing(sqlite3.connect(path)) as con:
                con.execute("CREATE TABLE items (project TEXT NOT NULL, number INTEGER NOT NULL, "
                            "state TEXT NOT NULL DEFAULT 'inbox', priority INTEGER NOT NULL DEFAULT 2, "
                            "PRIMARY KEY(project, number))")
                con.execute("INSERT INTO items (project, number) VALUES ('p', 1)")
                con.commit()
            with closing(Ledger(path)) as led:
                self.assertIsNone(led.item("p", 1)["queue_rank"])

    def test_moves_are_atomic_contiguous_and_reject_stale_positions(self):
        with closing(Ledger(":memory:")) as led:
            for number in (1, 2, 3):
                led.upsert_item("p", number, state="ready")
            order = [("p", 1), ("p", 2), ("p", 3)]
            def current():
                return [(r["project"], r["number"]) for r in led.q(
                    "SELECT * FROM items ORDER BY queue_rank IS NULL, queue_rank, number")]
            self.assertEqual(led.move_queue(current, order, ("p", 3), "top"),
                             [("p", 3), ("p", 1), ("p", 2)])
            self.assertEqual([led.item("p", n)["queue_rank"] for n in (3, 1, 2)],
                             [0, 1, 2])
            with self.assertRaises(ValueError):
                led.move_queue(current, order, ("p", 3), "up")
            self.assertEqual([led.item("p", n)["queue_rank"] for n in (3, 1, 2)],
                             [0, 1, 2])
            order = current()
            self.assertEqual(led.move_queue(current, order, ("p", 3), "down"),
                             [("p", 1), ("p", 3), ("p", 2)])
            order = current()
            self.assertEqual(led.move_queue(current, order, ("p", 2), "up"),
                             [("p", 1), ("p", 2), ("p", 3)])
            self.assertEqual([led.item("p", n)["queue_rank"] for n in (1, 2, 3)],
                             [0, 1, 2])
            events = len(led.q("SELECT * FROM events WHERE kind='queue_move'"))
            with self.assertRaises(ValueError):
                led.move_queue(current, current(), ("p", 1), "up")
            self.assertEqual(len(led.q("SELECT * FROM events WHERE kind='queue_move'")), events)


class BoardEventTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.led = Ledger(":memory:", clock=self.clock)
        self.addCleanup(self.led.close)

    def action(self, action_id="a1", *, age=0, kind="updateCard", card="c1", data=None):
        return {"id": action_id, "date": iso(self.clock() + timedelta(seconds=age)),
                "type": kind, "idMemberCreator": "same-member",
                "data": {"board": {"id": "b1"}, "card": {"id": card},
                         "old": {"idList": "before"}, "listAfter": {"id": "done"},
                         **(data or {})}}

    def test_old_database_migrates_reopens_and_keeps_card_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.db")
            with closing(sqlite3.connect(path)) as con:
                con.execute("CREATE TABLE trello_cards (project TEXT, root_issue INTEGER, "
                            "card_id TEXT, PRIMARY KEY(project,root_issue))")
                con.execute("INSERT INTO trello_cards VALUES ('p',1,'c1')")
                con.commit()
            with closing(Ledger(path, clock=self.clock)) as led:
                self.assertEqual(led.trello_card("p", 1), "c1")
                led.record_trello_write("updateCard", card_id="c1", target_list="done")
                self.assertTrue(led.insert_board_event(self.action()))
            with closing(Ledger(path, clock=self.clock)) as led:
                self.assertEqual(led.trello_card("p", 1), "c1")
                self.assertEqual(led.board_action_cursor("b1"),
                                 self.clock().isoformat(timespec="microseconds"))
                self.assertEqual(led.unrouted_board_events()[0]["self_caused"], 1)
                self.assertIsNotNone(led.q1("SELECT matched_at FROM trello_writes")["matched_at"])

    def test_duplicate_order_cursor_and_conditional_route_completion(self):
        self.assertIsNone(self.led.board_action_cursor("b1"))
        for action in (self.action("z"), self.action("later", age=.5),
                       self.action("a"), self.action("old", age=-1)):
            self.assertTrue(self.led.insert_board_event(action))
        self.assertFalse(self.led.insert_board_event(self.action("a", age=600)))
        rows = self.led.unrouted_board_events(limit=3, board_id="b1")
        self.assertEqual([r["action_id"] for r in rows], ["old", "a", "z"])
        self.assertEqual(rows[1]["member_id"], "same-member")
        self.assertEqual(rows[1]["card_id"], "c1")
        self.assertEqual(rows[1]["list_id"], "done")
        self.assertEqual(rows[1]["source"], "poll")
        self.assertEqual(json.loads(rows[1]["raw_json"]), self.action("a"))
        self.assertIsNotNone(rows[1]["received_at"])
        self.assertEqual(self.led.board_action_cursor("b1"),
                         (self.clock() + timedelta(seconds=.5)).isoformat(timespec="microseconds"))
        self.assertIsNone(self.led.board_action_cursor("other-board"))
        self.assertTrue(self.led.complete_board_event("a"))
        routed_at = self.led.q1("SELECT routed_at FROM board_events WHERE action_id='a'")[0]
        self.clock.advance(seconds=1)
        self.assertFalse(self.led.complete_board_event("a"))
        self.assertFalse(self.led.complete_board_event("missing"))
        self.assertEqual(self.led.q1("SELECT routed_at FROM board_events WHERE action_id='a'")[0],
                         routed_at)
        self.assertNotIn("a", [r["action_id"] for r in self.led.unrouted_board_events()])

    def test_match_exact_age_boundaries_not_poll_receipt_time(self):
        for age, expected in ((-0.001, 0), (0, 1), (300, 1), (300.001, 0)):
            with self.subTest(age=age), closing(Ledger(":memory:", clock=self.clock)) as led:
                led.record_trello_write("updateCard", card_id="c1", target_list="done")
                action = self.action(age=age)
                self.clock.advance(days=1)
                led.insert_board_event(action)
                self.assertEqual(led.unrouted_board_events()[0]["self_caused"], expected)

    def test_one_intent_consumed_once_and_replay_cannot_consume_another(self):
        for _ in range(2):
            self.led.record_trello_write("updateCard", card_id="c1", target_list="done")
        self.led.insert_board_event(self.action("a"))
        self.assertFalse(self.led.insert_board_event(self.action("a")))
        self.led.insert_board_event(self.action("b"))
        self.led.insert_board_event(self.action("c"))
        self.assertEqual([r["self_caused"] for r in self.led.unrouted_board_events()], [1, 1, 0])
        self.assertEqual(self.led.q1("SELECT count(*) FROM trello_writes WHERE matched_at IS NOT NULL")[0], 2)

    def test_card_kind_target_and_payload_must_match_not_member_identity(self):
        for changes in ({"card_id": "other"}, {"kind": "commentCard"},
                        {"target_list": "other"}, {"payload": {"name": "other"}}):
            with self.subTest(changes), closing(Ledger(":memory:", clock=self.clock)) as led:
                intent = {"kind": "updateCard", "card_id": "c1", "target_list": "done"}
                led.record_trello_write(**{**intent, **changes})
                led.insert_board_event(self.action())
                self.assertEqual(led.unrouted_board_events()[0]["self_caused"], 0)
                self.assertIsNone(led.q1("SELECT matched_at FROM trello_writes")[0])

    def test_comment_hash_normalizes_line_endings_but_not_different_text(self):
        self.led.record_trello_write("commentCard", card_id="c1", payload={"text": "Yes\r\nplease"})
        self.led.insert_board_event(self.action("different", kind="commentCard",
                                               data={"text": "No"}))
        self.led.insert_board_event(self.action("answer", kind="commentCard",
                                               data={"text": "Yes\nplease"}))
        rows = {r["action_id"]: r for r in self.led.unrouted_board_events()}
        self.assertEqual(rows["different"]["self_caused"], 0)
        self.assertEqual(rows["answer"]["self_caused"], 1)
        self.assertEqual(rows["answer"]["text"], "Yes\nplease")

    def test_noop_update_is_recorded_but_unidentified_changes_do_not_match(self):
        self.led.record_trello_write("updateCard", card_id="c1", payload={})
        self.led.insert_board_event(self.action(data={"old": {"pos": 1}}))
        self.assertEqual(self.led.unrouted_board_events()[0]["self_caused"], 0)
        self.assertIsNone(self.led.q1("SELECT matched_at FROM trello_writes")[0])

    def test_supported_action_payloads(self):
        cases = [
            ("createCard", None, "done", {"name": "Title"},
             {"card": {"id": "new", "name": "Title"}, "list": {"id": "done"}}),
            ("updateCard", "c1", None, {"name": "New", "desc": "Body"},
             {"old": {"name": "Old", "desc": ""}, "card": {"id": "c1", "name": "New", "desc": "Body"}}),
            ("updateCard", "c1", None, {"closed": True},
             {"old": {"closed": False}, "card": {"id": "c1", "closed": True}}),
            ("addChecklistToCard", "c1", None, {"name": "Steps"}, {"checklist": {"id": "k", "name": "Steps"}}),
            ("removeChecklistFromCard", "c1", None, {"checklist_id": "k"}, {"checklist": {"id": "k"}}),
            ("createCheckItem", "c1", None, {"checklist_id": "k", "name": "Step", "state": "incomplete"},
             {"checklist": {"id": "k"}, "checkItem": {"id": "i", "name": "Step", "state": "incomplete"}}),
            ("updateCheckItemStateOnCard", "c1", None, {"item_id": "i", "state": "complete"},
             {"checkItem": {"id": "i", "state": "complete"}}),
            ("addLabelToCard", "c1", None, {"label_id": "label"}, {"label": {"id": "label"}}),
        ]
        for kind, card_id, target_list, payload, data in cases:
            with self.subTest(kind=kind, payload=payload):
                self.led.record_trello_write(kind, card_id=card_id, target_list=target_list, payload=payload)
                action = self.action(str(len(self.led.unrouted_board_events())), kind=kind, data=data)
                if target_list is None:
                    action["data"].pop("listAfter")
                self.led.insert_board_event(action)
                self.assertEqual(self.led.q1("SELECT self_caused FROM board_events WHERE action_id=?",
                                            (action["id"],))[0], 1)


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.led = Ledger(":memory:", clock=self.clock)
        self.addCleanup(self.led.close)

    def test_manual_steps_migration_and_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "legacy.db")
            with closing(sqlite3.connect(path)) as con, con:
                con.executescript(SCHEMA)
                if "manual_steps" in {r[1] for r in con.execute("PRAGMA table_info(items)")}:
                    con.execute("ALTER TABLE items DROP COLUMN manual_steps")
                con.execute("INSERT INTO items(project,number) VALUES ('p',1)")
            with closing(Ledger(path)) as led:
                self.assertIsNone(led.item("p", 1)["manual_steps"])
                led.upsert_item("p", 1, manual_steps="1. Open https://example.com and tap Save.")
                led.set_state("p", 1, "verifying", "build done")
            with closing(Ledger(path)) as led:
                self.assertEqual(led.item("p", 1)["manual_steps"],
                                 "1. Open https://example.com and tap Save.")
                led.upsert_item("p", 1, title="Refreshed")
                self.assertIsNotNone(led.item("p", 1)["manual_steps"])

    def post_merge_policy(self):
        return {"enabled": True, "post_merge": {
            **config.DEFAULT_POST_MERGE, "enabled": True, "live_command": "./live"}}

    def test_post_merge_live_reopen_is_scoped_audited_and_one_time(self):
        sha = "a" * 40
        for number, phase, status in ((1, "live", "FAIL"), (2, "deploy", "FAIL"),
                                      (3, "smoke", "FAIL"), (4, "live", "pending"),
                                      (5, "smoke", "PASS")):
            self.led.create_post_merge_check("p", number, sha, self.post_merge_policy())
            if phase != "deploy":
                self.led.update_post_merge_check("p", number, sha,
                    expected_phase="deploy", phase="live")
            if phase == "smoke":
                self.led.update_post_merge_check("p", number, sha,
                    expected_phase="live", phase="smoke", live_sha=sha)
            self.led.update_post_merge_check("p", number, sha,
                expected_phase=phase, phase=phase, status=status,
                failure_code="timeout" if status == "FAIL" else "",
                evidence_ref="report" if status == "PASS" else "")
        before = dict(self.led.post_merge_check("p", 1, sha))
        self.clock.advance(days=1)
        self.assertFalse(self.led.reopen_post_merge_live("other", 1, sha))
        for number in (2, 3, 4, 5):
            self.assertFalse(self.led.reopen_post_merge_live("p", number, sha))
        self.assertTrue(self.led.reopen_post_merge_live("p", 1, sha))
        row = self.led.post_merge_check("p", 1, sha)
        self.assertEqual((row["status"], row["phase"]), ("pending", "live"))
        self.assertEqual(row["deadline_at"], iso(self.clock() + timedelta(
            seconds=self.post_merge_policy()["post_merge"]["timeout_seconds"])))
        self.assertIsNone(row["finished_at"])
        self.assertEqual(row["failure_code"], "")
        self.assertEqual(row["created_at"], before["created_at"])
        event = self.led.q1("SELECT detail FROM events WHERE kind='post_merge_live_reopened'")
        self.assertEqual(json.loads(event["detail"])["previous"], before)
        self.led.update_post_merge_check("p", 1, sha, expected_phase="live",
            phase="live", status="FAIL", failure_code="timeout")
        self.assertFalse(self.led.reopen_post_merge_live("p", 1, sha))

    def test_smoke_timeout_reopen_requires_opt_in_and_is_once_only(self):
        sha = "a" * 40
        for number, code in ((1, "timeout"), (2, "smoke_failed")):
            self.led.create_post_merge_check("p", number, sha, self.post_merge_policy())
            self.led.update_post_merge_check("p", number, sha,
                expected_phase="deploy", phase="live")
            self.led.update_post_merge_check("p", number, sha,
                expected_phase="live", phase="smoke", live_sha=sha)
            self.led.update_post_merge_check("p", number, sha,
                expected_phase="smoke", phase="smoke", status="FAIL", failure_code=code)
        self.assertFalse(self.led.reopen_post_merge_live("p", 1, sha))
        self.assertFalse(self.led.reopen_post_merge_live("p", 2, sha, allow_smoke_timeout=True))
        self.assertTrue(self.led.reopen_post_merge_live("p", 1, sha, allow_smoke_timeout=True))
        row = self.led.post_merge_check("p", 1, sha)
        self.assertEqual((row["status"], row["phase"]), ("pending", "live"))
        self.assertEqual((row["live_sha"], row["artifact_ref"], row["failure_code"]), ("", "", ""))
        self.led.update_post_merge_check("p", 1, sha,
            expected_phase="live", phase="smoke", live_sha=sha)
        self.led.update_post_merge_check("p", 1, sha,
            expected_phase="smoke", phase="smoke", status="FAIL", failure_code="timeout")
        self.assertFalse(self.led.reopen_post_merge_live("p", 1, sha, allow_smoke_timeout=True))

    def test_smoke_awaiting_self_update_reopen_is_opt_in_and_once_only(self):
        sha = "a" * 40
        self.led.create_post_merge_check("p", 1, sha, self.post_merge_policy())
        self.led.update_post_merge_check("p", 1, sha, expected_phase="deploy", phase="live")
        self.led.update_post_merge_check("p", 1, sha,
            expected_phase="live", phase="smoke", live_sha=sha)
        self.led.update_post_merge_check("p", 1, sha, expected_phase="smoke",
            phase="smoke", status="FAIL", failure_code="awaiting_self_update")
        self.assertFalse(self.led.reopen_post_merge_live("p", 1, sha))
        self.assertTrue(self.led.reopen_post_merge_live("p", 1, sha, allow_smoke_timeout=True))
        self.assertEqual(self.led.post_merge_check("p", 1, sha)["status"], "pending")
        self.led.update_post_merge_check("p", 1, sha,
            expected_phase="live", phase="smoke", live_sha=sha)
        self.led.update_post_merge_check("p", 1, sha, expected_phase="smoke",
            phase="smoke", status="FAIL", failure_code="awaiting_self_update")
        self.assertFalse(self.led.reopen_post_merge_live("p", 1, sha, allow_smoke_timeout=True))

    def test_post_merge_strategy_deadlines(self):
        for number, (strategy, timeout, expected) in enumerate((
            ("mahler", 1800, 3600), ("mahler", 7200, 7200), ("github", 1800, 1800)
        ), 1):
            with self.subTest(strategy=strategy, timeout=timeout):
                policy = self.post_merge_policy()
                policy["post_merge"].update(live_strategy=strategy, timeout_seconds=timeout)
                row = self.led.create_post_merge_check("p", number, "a" * 40, policy)
                self.assertEqual(row["deadline_at"], iso(self.clock() + timedelta(seconds=expected)))

    def test_self_update_blocker_failure_is_never_reopened(self):
        from mahler.ledger import SELF_UPDATE_BLOCKER_CODES
        sha = "a" * 40
        for number, code in enumerate(SELF_UPDATE_BLOCKER_CODES + ("timeout",), 1):
            self.led.create_post_merge_check("p", number, sha, self.post_merge_policy())
            self.led.update_post_merge_check("p", number, sha, expected_phase="deploy", phase="live")
            self.led.update_post_merge_check(
                "p", number, sha, expected_phase="live", phase="live",
                status="FAIL", failure_code=code)
            self.assertEqual(
                self.led.reopen_post_merge_live("p", number, sha, allow_smoke_timeout=True),
                code == "timeout", code)

    def test_post_merge_disabled_and_exact_identity(self):
        sha = "a" * 40
        for policy in ({}, {"enabled": True},
                       {"enabled": True, "post_merge": config.DEFAULT_POST_MERGE},
                       {**self.post_merge_policy(), "enabled": False}):
            self.assertIsNone(self.led.create_post_merge_check("p", 1, sha, policy))
        self.assertEqual(self.led.q("SELECT * FROM post_merge_checks"), [])
        policy = self.post_merge_policy()
        first = dict(self.led.create_post_merge_check("p", 1, sha, policy, tag="v1"))
        self.clock.advance(seconds=10)
        repeated = dict(self.led.create_post_merge_check("p", 1, sha, policy, tag="v2"))
        self.assertEqual(first, repeated)
        self.assertEqual(first["deadline_at"], iso(self.clock() + timedelta(seconds=1790)))
        for project, number, identity in (("p", 1, "b" * 40), ("p", 2, sha), ("q", 1, sha)):
            self.led.create_post_merge_check(project, number, identity, policy)
        self.assertEqual(len(self.led.q("SELECT * FROM post_merge_checks")), 4)
        with self.assertRaisesRegex(ValueError, "full lowercase merge SHA"):
            self.led.create_post_merge_check("p", 1, "aaaaaaa", policy)

    def test_run_notes_are_idempotent_and_scoped_to_project_and_item(self):
        self.assertTrue(self.led.insert_run_note("p", 12, 5, "first fact"))
        self.assertFalse(self.led.insert_run_note("p", 12, 5, "replacement"))
        self.assertTrue(self.led.insert_run_note("q", 12, 5, "other project"))
        self.assertTrue(self.led.insert_run_note("p", 13, 6, "other item"))
        self.assertEqual(self.led.run_notes("p", 5), [
            {"run_id": 12, "note": "first fact"}])
        self.assertEqual(self.led.run_notes("q", 5), [
            {"run_id": 12, "note": "other project"}])
        self.assertEqual(self.led.run_notes("p", 6), [
            {"run_id": 13, "note": "other item"}])

    def test_post_merge_transitions_fencing_and_terminal_stability(self):
        sha = "a" * 40
        self.led.upsert_item("p", 1, state="shipped")
        self.led.create_post_merge_check("p", 1, sha, self.post_merge_policy())
        def update(expected, phase, **kw):
            return self.led.update_post_merge_check("p", 1, sha,
                expected_phase=expected, phase=phase, **kw)
        for expected, phase, kw in (("deploy", "smoke", {}),
                                    ("deploy", "deploy", {"status": "PASS"}),
                                    ("deploy", "deploy", {"status": "FAIL"})):
            with self.assertRaises(ValueError):
                update(expected, phase, **kw)
        self.assertTrue(update("deploy", "deploy", summary="API_TOKEN=secret"))
        self.assertEqual(self.led.post_merge_check("p", 1, sha)["summary"],
                         "API_TOKEN=<redacted>")
        self.clock.advance(seconds=1)
        self.assertTrue(update("deploy", "live"))
        self.assertFalse(update("deploy", "live"))
        for phase, kw in (("deploy", {}), ("smoke", {}),
                          ("smoke", {"live_sha": "b" * 40})):
            with self.assertRaises(ValueError):
                update("live", phase, **kw)
        self.assertFalse(self.led.update_post_merge_check("p", 1, "b" * 40,
                         expected_phase="live", phase="smoke", live_sha=sha))
        self.assertTrue(update("live", "smoke", live_sha=sha, artifact_ref="artifact-v1"))
        with self.assertRaisesRegex(ValueError, "evidence reference"):
            update("smoke", "smoke", status="PASS")
        self.assertTrue(update("smoke", "smoke", status="PASS", evidence_ref="report=v1.md"))
        terminal = dict(self.led.post_merge_check("p", 1, sha))
        self.assertIsNotNone(terminal["finished_at"])
        self.clock.advance(minutes=1)
        self.assertFalse(update("smoke", "smoke", status="FAIL", failure_code="late"))
        self.assertFalse(update("smoke", "smoke"))
        self.led.create_post_merge_check("p", 1, sha, self.post_merge_policy())
        self.assertEqual(dict(self.led.post_merge_check("p", 1, sha)), terminal)
        self.assertEqual(self.led.item("p", 1)["state"], "shipped")
        self.assertEqual(self.led.q("SELECT * FROM completion_evidence"), [])

    def test_post_merge_failure_in_each_phase_and_redaction(self):
        for phase in ("deploy", "live", "smoke"):
            sha = {"deploy": "a", "live": "b", "smoke": "c"}[phase] * 40
            self.led.create_post_merge_check("p", 1, sha, self.post_merge_policy(),
                                             artifact_ref="https://u:secret@host/build")
            if phase != "deploy":
                self.led.update_post_merge_check("p", 1, sha, expected_phase="deploy", phase="live")
            if phase == "smoke":
                self.led.update_post_merge_check("p", 1, sha, expected_phase="live",
                                                  phase="smoke", live_sha=sha)
            self.assertTrue(self.led.update_post_merge_check("p", 1, sha,
                expected_phase=phase, phase=phase, status="FAIL", failure_code="timeout",
                summary="PASSWORD=secret " + "x" * 3000))
            row = dict(self.led.post_merge_check("p", 1, sha))
            self.assertNotIn("secret", str(row))
            self.assertEqual(len(row["summary"]), 2000)
            self.assertFalse(self.led.update_post_merge_check("p", 1, sha,
                expected_phase=phase, phase=phase))
            self.assertEqual(dict(self.led.post_merge_check("p", 1, sha)), row)

    def test_post_merge_migrates_old_database_and_survives_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "legacy.db")
            old = sqlite3.connect(path)
            old.executescript(SCHEMA)
            old.execute("DROP TABLE post_merge_checks")
            old.execute("INSERT INTO items(project,number,state) VALUES ('p',1,'shipped')")
            old.commit()
            old.close()
            led = Ledger(path, clock=self.clock)
            try:
                self.assertEqual(led.q("SELECT * FROM post_merge_checks"), [])
                self.assertEqual(led.item("p", 1)["state"], "shipped")
                row = dict(led.create_post_merge_check("p", 1, "a" * 40,
                                                      self.post_merge_policy(), tag="v1"))
            finally:
                led.close()
            led = Ledger(path, clock=self.clock)
            try:
                self.assertEqual(dict(led.create_post_merge_check("p", 1, "a" * 40,
                                     self.post_merge_policy())), row)
            finally:
                led.close()

    def test_event_can_preserve_observed_timestamp(self):
        observed = "2026-09-01T11:59:00+00:00"
        self.led.event("source_reopened", "p", 1, {}, at=observed)
        self.assertEqual(self.led.q("SELECT at FROM events")[0]["at"], observed)

    def test_priority_boost_durations_replacement_stop_and_expiry(self):
        for duration, hours in (("1h", 1), ("1d", 24), ("1w", 168)):
            with self.subTest(duration=duration):
                boost = self.led.start_priority_boost("alpha", duration)
                self.assertEqual(boost["project"], "alpha")
                self.assertEqual(boost["started_at"], iso(self.clock()))
                self.assertEqual(boost["expires_at"],
                                 iso(self.clock() + timedelta(hours=hours)))
                self.led.stop_priority_boost("alpha")
        first = self.led.start_priority_boost("alpha", "1h")
        self.clock.advance(minutes=15)
        extended = self.led.start_priority_boost("alpha", "1d")
        self.assertNotEqual(extended["started_at"], first["started_at"])
        self.assertEqual(extended["started_at"], iso(self.clock()))
        self.assertEqual(extended["expires_at"], iso(self.clock() + timedelta(days=1)))
        replaced = self.led.start_priority_boost("beta", "1w")
        self.assertEqual(replaced["project"], "beta")
        self.assertEqual(self.led.priority_boost(), replaced)
        self.assertFalse(self.led.stop_priority_boost("alpha"))
        self.assertTrue(self.led.stop_priority_boost("beta"))
        self.assertIsNone(self.led.priority_boost())
        rows = self.led.q("SELECT kind,project,detail FROM events "
                          "WHERE kind LIKE 'priority_boost_%' ORDER BY id")
        kinds = {row["kind"] for row in rows}
        self.assertTrue({"priority_boost_started", "priority_boost_extended",
                         "priority_boost_replaced", "priority_boost_stopped"} <= kinds)
        for row in rows:
            detail = json.loads(row["detail"])
            self.assertEqual(detail["project"], row["project"])
            self.assertIn("started_at", detail)
            self.assertIn("expires_at", detail)
        replacement = next(json.loads(row["detail"]) for row in rows
                           if row["kind"] == "priority_boost_replaced")
        self.assertEqual(replacement["replaced_project"], "alpha")

    def test_priority_boost_corruption_and_expiry_are_safe_and_idempotent(self):
        self.led.set_kv("priority_boost", "{bad json")
        self.assertIsNone(self.led.priority_boost())
        self.assertFalse(self.led.expire_priority_boost())
        self.led.start_priority_boost("alpha", "1h")
        self.clock.advance(hours=1)
        self.assertTrue(self.led.expire_priority_boost())
        self.assertFalse(self.led.expire_priority_boost())
        self.assertIsNone(self.led.priority_boost())
        rows = self.led.q("SELECT kind,project,detail FROM events "
                          "WHERE kind='priority_boost_expired'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["project"], "alpha")
        detail = json.loads(rows[0]["detail"])
        self.assertEqual(detail["started_at"], iso(self.clock() - timedelta(hours=1)))
        self.assertEqual(detail["expires_at"], iso(self.clock()))

    def test_priority_boost_non_string_timestamps_are_discarded(self):
        for _ in range(2):
            self.led.set_kv("priority_boost", json.dumps(
                {"project": "alpha", "started_at": 123, "expires_at": 456}))
            self.assertIsNone(self.led.priority_boost())
            self.assertIsNone(self.led.get_kv("priority_boost"))
        self.led.set_kv("priority_boost", json.dumps(
            {"project": "alpha", "started_at": 123, "expires_at": 456}))
        self.assertFalse(self.led.expire_priority_boost())
        self.assertIsNone(self.led.get_kv("priority_boost"))

    def test_priority_boost_rejects_invalid_duration_and_records(self):
        with self.assertRaises(ValueError):
            self.led.start_priority_boost("alpha", "2h")
        self.led.set_kv("priority_boost", json.dumps(
            {"project": "", "started_at": "bad", "expires_at": "bad"}))
        self.assertIsNone(self.led.priority_boost())

    def test_priority_boost_survives_ledger_reopen_as_one_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.db")
            led = Ledger(path, clock=self.clock)
            try:
                led.start_priority_boost("alpha", "1w")
                self.assertEqual([row["key"] for row in led.q(
                    "SELECT key FROM kv WHERE key='priority_boost'")],
                    ["priority_boost"])
            finally:
                led.close()
            reopened = Ledger(path, clock=self.clock)
            try:
                self.assertEqual(reopened.priority_boost()["project"], "alpha")
            finally:
                reopened.close()

    def test_completion_evidence_is_atomic_idempotent_and_preserves_failure(self):
        self.led.upsert_item("p", 1, state="shipped")
        with self.assertRaisesRegex(ValueError, "requires verification evidence"):
            self.led.set_state("p", 1, "done")
        self.led.add_uat("p", 1, 2, "abc", "change", "check")
        self.led.set_uat_verdict("p", 1, "fail", bug=3, note="broken")
        evidence = dict(source="comment:4", author="owner", created_at=iso(self.clock()),
                        kind="owner", body="Verified: fixed")
        self.assertTrue(self.led.accept_evidence("p", 1, evidence))
        self.assertFalse(self.led.accept_evidence("p", 1, evidence))
        self.assertEqual(self.led.item("p", 1)["state"], "done")
        self.assertEqual(self.led.item("p", 1)["mirror"], "mahler:shipped")
        self.assertEqual(self.led.uat("p", 1)["bug"], 3)
        self.assertEqual(self.led.uat("p", 1)["note"], "broken")
        evidence_row = self.led.q1(
            "SELECT * FROM completion_evidence WHERE project=? AND number=?",
            ("p", 1))
        self.assertEqual(evidence_row["kind"], "owner")
        self.assertEqual(self.led.uat("p", 1)["verdict"], "pass")
        self.assertEqual(len(self.led.q("SELECT * FROM completion_evidence")), 1)
        self.assertEqual(len(self.led.q("SELECT * FROM events WHERE kind='uat_verdict'")), 1)

    def test_session_id_migrates_and_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "legacy.db")
            con = sqlite3.connect(path)
            try:
                con.executescript(SCHEMA.replace("    session_id  TEXT,", ""))
                con.execute("INSERT INTO runs(project,number,role,platform,epoch,status,started_at) "
                            "VALUES ('p',1,'build','claude',1,'ended','2026-09-12')")
                con.commit()
            finally:
                con.close()
            for attempt in range(2):
                led = Ledger(path)
                try:
                    self.assertIsNone(led.run(1)["session_id"])
                    if attempt == 0:
                        rid = led.create_run(project="p", number=2, role="fix",
                                             platform="codex", epoch=1, session_id="thread-1")
                        self.assertEqual(led.run(rid)["session_id"], "thread-1")
                        led.update_run(rid, session_id="thread-2")
                    self.assertEqual(led.run(rid)["session_id"], "thread-2")
                finally:
                    led.close()

    def test_burst_lines_migrate_and_survive_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "legacy.db")
            con = sqlite3.connect(path)
            con.executescript(SCHEMA)
            con.execute("INSERT INTO runs(project,number,role,platform,epoch,status,started_at) "
                        "VALUES ('p',1,'build','claude',1,'running','2026-09-12')")
            con.commit()
            con.close()
            with_lines = json.dumps({"5h": [90, 97], "weekly": [90, 97]})
            led = Ledger(path)
            self.assertIsNone(led.run(1)["burst_lines"])
            led.update_run(1, burst_lines=with_lines)
            led.close()
            led = Ledger(path)
            try:
                self.assertEqual(led.run(1)["burst_lines"], with_lines)
                rid = led.create_run(project="p", number=2, role="build", platform="claude", epoch=1)
                self.assertIsNone(led.run(rid)["burst_lines"])
            finally:
                led.close()

    def test_exploration_flag_defaults_and_migrates(self):
        run = self.led.create_run(project="p", number=1, role="build",
                                  platform="kilo", epoch=1)
        self.assertEqual(self.led.run(run)["explore"], 0)
        self.led.update_run(run, explore=1)
        self.assertEqual(self.led.run(run)["explore"], 1)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "legacy.db")
            con = sqlite3.connect(path)
            con.executescript(SCHEMA.replace(
                "    explore     INTEGER NOT NULL DEFAULT 0,", ""))
            con.execute(
                "INSERT INTO runs(project,number,role,platform,epoch,status,started_at) "
                "VALUES ('p',1,'build','kilo',1,'ended','2026-09-12')")
            con.commit()
            con.close()
            migrated = Ledger(path)
            try:
                self.assertEqual(migrated.run(1)["explore"], 0)
            finally:
                migrated.close()

    def test_external_lease_marker_migrates_existing_remote_holders(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "legacy.db")
            con = sqlite3.connect(path)
            con.executescript(SCHEMA.replace(
                "    external     INTEGER NOT NULL DEFAULT 0, -- owned by a D24 remote client\n",
                ""))
            con.execute(
                "INSERT INTO items(project,number,state) VALUES ('p',1,'inbox')")
            con.execute(
                "INSERT INTO leases(project,number,holder,kind,epoch,acquired_at,heartbeat_at,"
                "expires_at) VALUES ('p',1,'laptop/run:7','auto',1,'2026-09-12',"
                "'2026-09-12','2026-09-13')")
            con.commit()
            con.close()

            migrated = Ledger(path)
            try:
                self.assertEqual(migrated.lease("p", 1, live_only=False)["external"], 1)
                self.assertEqual(migrated.orphan_lease_rows(), [])
            finally:
                migrated.close()

    def test_configured_model_migrates_without_rewriting_runtime_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "legacy.db")
            con = sqlite3.connect(path)
            con.executescript(SCHEMA.replace(
                "    configured_model TEXT,              -- routing identity; empty means CLI default\n", ""))
            con.execute(
                "INSERT INTO runs(project,number,role,platform,model,epoch,status,started_at) "
                "VALUES ('p',1,'build','kilo','actual-model',1,'ended','2026-09-12')")
            con.commit()
            con.close()
            migrated = Ledger(path)
            try:
                self.assertIsNone(migrated.run(1)["configured_model"])
                self.assertEqual(migrated.run(1)["model"], "actual-model")
                run = migrated.create_run(project="p", number=2, role="build",
                                           platform="kilo", configured_model="auto", epoch=1)
                migrated.update_run(run, model="actual-model")
                self.assertEqual(migrated.run(run)["configured_model"], "auto")
            finally:
                migrated.close()

    def test_last_run_can_select_latest_builder_without_review(self):
        for role in ("build", "fix", "review"):
            self.led.create_run(project="p", number=1, role=role,
                                platform="kilo", epoch=1, status="ended")
        self.assertEqual(self.led.last_run("p", 1)["role"], "review")
        self.assertEqual(self.led.last_run("p", 1, roles=("build", "fix"))["role"], "fix")
        self.assertIsNone(self.led.last_run("p", 2, roles=("build", "fix")))

    def test_run_for_lease_requires_matching_project_number_and_platform(self):
        run_id = self.led.create_run(project="p", number=1, role="build",
                                     platform="claude", epoch=1)
        lease = {"run_id": run_id, "project": "p", "number": 1,
                 "platform": "claude"}
        self.assertEqual(self.led.run_for_lease(lease)["id"], run_id)
        for field, value in (("project", "other"), ("number", 2),
                             ("platform", "copilot")):
            with self.subTest(field=field):
                self.assertIsNone(self.led.run_for_lease({**lease, field: value}))

    def test_auto_vs_auto_never_double_assigns(self):
        a, _ = self.led.claim("p", 1, "run:1", "auto", 10)
        b, info = self.led.claim("p", 1, "run:2", "auto", 10)
        self.assertIsNotNone(a)
        self.assertIsNone(b)
        self.assertEqual(info["held_by"]["holder"], "run:1")

    def test_interactive_preempts_auto_and_flags_the_run(self):
        run_id = self.led.create_run(project="p", number=1, role="build",
                                     platform="agy-claude", epoch=0)
        auto, _ = self.led.claim("p", 1, f"run:{run_id}", "auto", 10, run_id=run_id)
        you, info = self.led.claim("p", 1, "interactive:you", "interactive", 30)
        self.assertIsNotNone(you)
        self.assertEqual(info["preempted"]["holder"], f"run:{run_id}")
        self.assertGreater(you["epoch"], auto["epoch"])
        self.assertIsNotNone(self.led.run(run_id)["yield_at"])

    def test_auto_cannot_take_from_interactive(self):
        self.led.claim("p", 1, "interactive:you", "interactive", 30)
        lease, info = self.led.claim("p", 1, "run:9", "auto", 10)
        self.assertIsNone(lease)
        self.assertIn("held_by", info)
        self.assertEqual(info["held_by"]["holder"], "interactive:you")
        self.assertEqual(info["held_by"]["kind"], "interactive")
        # Verify the interactive lease is still valid
        current = self.led.lease("p", 1)
        self.assertEqual(current["holder"], "interactive:you")
        self.assertEqual(current["kind"], "interactive")

    def test_interactive_vs_interactive_needs_steal(self):
        self.led.claim("p", 1, "interactive:mac", "interactive", 30)
        refused, _ = self.led.claim("p", 1, "interactive:phone", "interactive", 30)
        self.assertIsNone(refused)
        stolen, info = self.led.claim("p", 1, "interactive:phone", "interactive", 30, steal=True)
        self.assertIsNotNone(stolen)
        self.assertEqual(info["stolen_from"]["holder"], "interactive:mac")

    def test_primary_lease_preempts_auto(self):
        # D6 names `primary` as a holder kind alongside interactive and auto;
        # it is human and wins the item the same way (mahler#97).
        run_id = self.led.create_run(project="p", number=1, role="build",
                                     platform="agy-claude", epoch=0)
        auto, _ = self.led.claim("p", 1, f"run:{run_id}", "auto", 10, run_id=run_id)
        primary, info = self.led.claim("p", 1, "primary:checkout", "primary", 30)
        self.assertIsNotNone(primary)
        self.assertEqual(info["preempted"]["holder"], f"run:{run_id}")
        self.assertIsNotNone(self.led.run(run_id)["yield_at"])
        # ... and primary vs interactive needs a steal, like any human lease
        self.led.claim("p", 2, "interactive:you", "interactive", 30)
        refused, _ = self.led.claim("p", 2, "primary:checkout", "primary", 30)
        self.assertIsNone(refused)

    def test_handoff_with_stale_epoch_is_refused(self):
        # handoff_from is itself a compare-and-set: a stale holder/epoch pair
        # must not be able to hand the lease across (mahler#97).
        lease, _ = self.led.claim("p", 1, "run:1", "auto", 10)
        stale, info = self.led.claim("p", 1, "conductor", "auto", 10,
                                     handoff_from=("run:1", lease["epoch"] + 5))
        self.assertIsNone(stale)
        self.assertEqual(info["held_by"]["holder"], "run:1")
        wrong_holder, _ = self.led.claim("p", 1, "conductor", "auto", 10,
                                         handoff_from=("run:other", lease["epoch"]))
        self.assertIsNone(wrong_holder)

    def test_epoch_fences_a_zombie(self):
        old, _ = self.led.claim("p", 1, "run:1", "auto", 10)
        self.clock.advance(minutes=11)                        # presumed dead
        new, _ = self.led.claim("p", 1, "run:2", "auto", 10)
        self.assertFalse(self.led.lease_check("p", 1, old["epoch"]))
        self.assertTrue(self.led.lease_check("p", 1, new["epoch"]))
        self.assertFalse(self.led.heartbeat("p", 1, "run:1", old["epoch"], 10))

    def test_same_holder_renews_without_new_epoch(self):
        a, _ = self.led.claim("p", 1, "interactive:you", "interactive", 30)
        self.clock.advance(minutes=5)
        b, info = self.led.claim("p", 1, "interactive:you", "interactive", 30)
        self.assertEqual(a["epoch"], b["epoch"])
        self.assertTrue(info.get("renewed"))

    def test_expiry_frees_the_item(self):
        self.led.claim("p", 1, "run:1", "auto", 10)
        self.clock.advance(minutes=9)
        self.assertEqual(self.led.expired_leases(), [])
        self.clock.advance(minutes=2)
        self.assertEqual(len(self.led.expired_leases()), 1)
        self.assertIsNone(self.led.lease("p", 1))
        again, _ = self.led.claim("p", 1, "run:2", "auto", 10)
        self.assertIsNotNone(again)

    def test_heartbeat_keeps_it_alive(self):
        lease, _ = self.led.claim("p", 1, "run:1", "auto", 10)
        original_expires = lease["expires_at"]
        for _ in range(5):
            self.clock.advance(minutes=8)
            self.assertTrue(self.led.heartbeat("p", 1, "run:1", lease["epoch"], 10))
            # Verify expires_at is actually extended
            current = self.led.lease("p", 1, live_only=False)
            self.assertGreater(current["expires_at"], original_expires)
            original_expires = current["expires_at"]
        self.assertTrue(self.led.lease_check("p", 1, lease["epoch"]))

    def test_heartbeat_fails_when_lease_taken(self):
        lease, _ = self.led.claim("p", 1, "run:1", "auto", 10)
        self.clock.advance(minutes=11)  # lease expires
        self.led.claim("p", 1, "run:2", "auto", 10)  # new holder takes it
        # Heartbeat with old epoch should fail
        self.assertFalse(self.led.heartbeat("p", 1, "run:1", lease["epoch"], 10))

    def test_heartbeat_fails_on_wrong_holder(self):
        lease, _ = self.led.claim("p", 1, "run:1", "auto", 10)
        self.assertFalse(self.led.heartbeat("p", 1, "run:other", lease["epoch"], 10))

    def test_heartbeat_fails_on_wrong_epoch(self):
        lease, _ = self.led.claim("p", 1, "run:1", "auto", 10)
        self.assertFalse(self.led.heartbeat("p", 1, "run:1", lease["epoch"] + 1, 10))

    def test_expired_heartbeat_does_not_revive_the_lease(self):
        a, _ = self.led.claim("p", 1, "run:1", "auto", 10, max_parallel=1)
        self.clock.advance(minutes=10)  # exactly at expiry counts as expired
        b, _ = self.led.claim("p", 2, "run:2", "auto", 10, max_parallel=1)
        self.assertIsNotNone(b)
        self.assertFalse(self.led.heartbeat("p", 1, "run:1", a["epoch"], 10))
        self.assertIsNone(self.led.lease("p", 1))
        self.assertFalse(self.led.lease_check("p", 1, a["epoch"]))

    def test_resume_lease_revives_with_the_same_epoch_when_capacity_is_free(self):
        a, _ = self.led.claim("p", 1, "run:1", "auto", 10, max_parallel=1)
        self.clock.advance(minutes=11)
        self.assertTrue(self.led.resume_lease("p", 1, "run:1", a["epoch"], 10, max_parallel=1))
        self.assertTrue(self.led.lease_check("p", 1, a["epoch"]))

    def test_resume_lease_refuses_when_the_slot_was_taken(self):
        a, _ = self.led.claim("p", 1, "run:1", "auto", 10, max_parallel=1)
        self.clock.advance(minutes=11)
        self.led.claim("p", 2, "run:2", "auto", 10, max_parallel=1)
        self.assertFalse(self.led.resume_lease("p", 1, "run:1", a["epoch"], 10, max_parallel=1))
        self.assertIsNone(self.led.lease("p", 1))

    def test_resume_lease_refuses_another_holder_or_epoch(self):
        a, _ = self.led.claim("p", 1, "run:1", "auto", 10)
        self.clock.advance(minutes=11)
        self.assertFalse(self.led.resume_lease("p", 1, "run:2", a["epoch"], 10))
        self.assertFalse(self.led.resume_lease("p", 1, "run:1", a["epoch"] + 1, 10))
        self.led.claim("p", 1, "run:2", "auto", 10)
        self.assertFalse(self.led.resume_lease("p", 1, "run:1", a["epoch"], 10))

    def test_renewal_raising_capacity_respects_max_parallel(self):
        held, _ = self.led.claim("p", 1, "conductor", "auto", 10, capacity=False)
        self.led.claim("p", 2, "run:2", "auto", 10, max_parallel=1)
        again, info = self.led.claim("p", 1, "conductor", "auto", 10, max_parallel=1)
        self.assertIsNone(again)
        self.assertEqual(info["at_capacity"][0]["number"], 2)
        row = self.led.lease("p", 1)
        self.assertEqual((row["capacity"], row["epoch"]), (0, held["epoch"]))

    def test_renewal_raising_capacity_succeeds_with_a_free_slot(self):
        held, _ = self.led.claim("p", 1, "conductor", "auto", 10, capacity=False)
        again, info = self.led.claim("p", 1, "conductor", "auto", 10, max_parallel=1)
        self.assertTrue(info.get("renewed"))
        self.assertEqual((again["capacity"], again["epoch"]), (1, held["epoch"]))

    def test_release_only_by_matching_holder(self):
        lease, _ = self.led.claim("p", 1, "run:1", "auto", 10)
        self.assertFalse(self.led.release("p", 1, holder="run:2"))
        self.assertTrue(self.led.release("p", 1, holder="run:1", epoch=lease["epoch"]))
        self.assertIsNone(self.led.lease("p", 1))

    def test_capacity_is_checked_atomically_across_items(self):
        first, _ = self.led.claim("p", 1, "run:1", "auto", 10,
                                  max_parallel=1, capacity=True)
        second, info = self.led.claim("p", 2, "run:2", "auto", 10,
                                      max_parallel=1, capacity=True)
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(info["at_capacity"][0]["number"], 1)

    def test_non_capacity_sort_does_not_occupy_project_slot(self):
        self.led.claim("p", 1, "sort:1", "auto", 10,
                       max_parallel=None, capacity=False)
        build, _ = self.led.claim("p", 2, "run:2", "auto", 10,
                                  max_parallel=1, capacity=True)
        self.assertIsNotNone(build)

    def test_handoff_releases_capacity_without_releasing_ownership(self):
        run, _ = self.led.claim("p", 1, "run:1", "auto", 10,
                                max_parallel=1)
        conductor, info = self.led.claim(
            "p", 1, "conductor", "auto", 10, max_parallel=1, capacity=False,
            handoff_from=("run:1", run["epoch"]))
        other, blocked = self.led.claim("p", 2, "run:2", "auto", 10,
                                        max_parallel=1)
        self.assertEqual(info["handed_off_from"]["holder"], "run:1")
        self.assertEqual(conductor["holder"], "conductor")
        self.assertIsNotNone(other)
        self.assertNotIn("at_capacity", blocked)
        # Verify epoch was incremented (fencing)
        self.assertGreater(conductor["epoch"], run["epoch"])
        # Verify old epoch is fenced
        self.assertFalse(self.led.lease_check("p", 1, run["epoch"]))
        self.assertTrue(self.led.lease_check("p", 1, conductor["epoch"]))

    def test_handoff_fails_on_wrong_epoch(self):
        run, _ = self.led.claim("p", 1, "run:1", "auto", 10,
                                max_parallel=1)
        # Try handoff with wrong epoch
        conductor, info = self.led.claim(
            "p", 1, "conductor", "auto", 10, max_parallel=1,
            handoff_from=("run:1", run["epoch"] + 1))
        self.assertIsNone(conductor)
        self.assertIn("held_by", info)

    def test_next_id_is_monotonic_and_respects_floor(self):
        self.assertEqual(self.led.next_id("p", "D", floor=227), 228)
        self.assertEqual(self.led.next_id("p", "D"), 229)
        self.assertEqual(self.led.next_id("q", "D"), 1)


class ConnectionTests(unittest.TestCase):
    """The status page (mahler serve) opens the ledger with thread_safe=True
    so a server thread can query the connection made on the main thread
    (mahler.serve serialises access with a lock)."""

    def test_thread_safe_ledger_usable_from_another_thread(self):
        """thread_safe=True allows a connection to be used from another thread
        when access is serialized externally (e.g. by a lock in mahler.serve)."""
        import threading
        led = Ledger(":memory:", thread_safe=True)
        result = {}

        def work():
            led.upsert_item("p", 1, title="x")
            result["title"] = led.item("p", 1)["title"]

        t = threading.Thread(target=work)
        t.start()
        t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertEqual(result.get("title"), "x")

    def test_thread_safe_ledger_serialized_access(self):
        """Multiple threads can use the ledger when access is serialized with a lock."""
        import threading
        led = Ledger(":memory:", thread_safe=True)
        lock = threading.Lock()
        errors = []

        def writer(thread_id):
            try:
                for i in range(50):
                    with lock:
                        led.upsert_item("p", thread_id * 100 + i, title=f"item-{thread_id}-{i}")
            except Exception as e:
                errors.append(f"Thread {thread_id}: {e}")

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertFalse(any(t.is_alive() for t in threads), "Some threads did not complete")
        self.assertEqual(errors, [], f"Serialized access errors: {errors}")
        self.assertEqual(len(led.items("p")), 250)

    def test_default_ledger_stays_main_thread_only(self):
        # without the flag sqlite3 still guards the connection: the guard is
        # the default, thread_safe must be a deliberate opt-in
        import sqlite3
        import threading
        led = Ledger(":memory:")
        outcome = []

        def work():
            try:
                led.upsert_item("p", 1, title="x")  # write operation triggers thread check
                outcome.append("unguarded")
            except sqlite3.ProgrammingError:
                outcome.append("guarded")

        t = threading.Thread(target=work)
        t.start()
        t.join(timeout=5)
        self.assertEqual(outcome, ["guarded"])

    def test_capacity_column_is_added_to_legacy_databases(self):
        from mahler.ledger import SCHEMA
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.db")
            import sqlite3
            con = sqlite3.connect(path)
            con.executescript("\n".join(
                line for line in SCHEMA.splitlines()
                if "capacity     INTEGER" not in line))
            con.execute(
                "INSERT INTO leases (project, number, holder, kind, epoch, acquired_at, "
                "heartbeat_at, expires_at) VALUES ('p',1,'run:1','auto',1,'x','x','x')")
            con.commit()
            con.close()
            led = Ledger(path)
            self.assertEqual(led.lease("p", 1, live_only=False)["capacity"], 1)
            led.con.close()


class CloseTests(unittest.TestCase):
    """issue #68: Ledger owns a sqlite3 connection; close() is the explicit
    shutdown hook, and a discarded Ledger must not leak the handle."""

    def test_close_is_idempotent_and_fences_further_use(self):
        import sqlite3
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        led.upsert_item("p", 1, title="x")
        led.close()
        led.close()                     # second close is a no-op
        with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
            led.q("SELECT 1")

    def test_routed_ledger_closes_its_local_ledger(self):
        import sqlite3
        local = Ledger(":memory:")
        routed = RoutedLedger(local, copy.deepcopy(config.DEFAULTS))
        routed.close()
        with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
            local.q("SELECT 1")


class RemoteLedgerTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.canonical = Ledger(":memory:", clock=self.clock)
        self.local = Ledger(":memory:", clock=self.clock)
        self.addCleanup(self.canonical.close)
        self.addCleanup(self.local.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"] = {
            "mahler": {
                "enabled": True,
                "max_parallel": 1,
                "remote_ledger": {
                    "host": "mike@mini.example.ts.net",
                    "client_id": "work-laptop",
                    "connect_timeout_seconds": 3,
                },
            },
            "work": {"enabled": True, "max_parallel": 2},
        }
        self.canonical_cfg = copy.deepcopy(config.DEFAULTS)
        self.canonical_cfg["projects"] = {
            "mahler": {"enabled": True, "max_parallel": 1},
        }
        self.requests = []

        def transport(argv, **kwargs):
            request = json.loads(kwargs["input"])
            self.requests.append((argv, request, kwargs))
            try:
                result = remote_lease_operation(
                    request, self.canonical_cfg, self.canonical)
                body = {"version": 1, "ok": True, "result": result}
                return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")
            except Exception as exc:
                body = {"version": 1, "ok": False, "error": str(exc)}
                return subprocess.CompletedProcess(argv, 1, json.dumps(body), "")

        self.routed = RoutedLedger(self.local, self.cfg, run=transport)

    def test_remote_claim_uses_canonical_db_and_namespaced_holder(self):
        lease, _ = self.routed.claim(
            "mahler", 151, "run:7", "auto", 10,
            platform="copilot", run_id=7)
        self.assertIsNone(self.local.lease("mahler", 151))
        canonical = self.canonical.lease("mahler", 151)
        self.assertEqual(lease["holder"], "work-laptop/run:7")
        self.assertEqual(canonical["holder"], "work-laptop/run:7")
        self.assertIsNone(canonical["run_id"])
        argv, request, kwargs = self.requests[-1]
        self.assertNotIn("run:7", argv)
        self.assertEqual(request["holder"], "work-laptop/run:7")
        self.assertEqual(kwargs["timeout"], 8)

    def test_remote_claim_remembers_epoch_after_release_without_rewinding(self):
        first, _ = self.routed.claim("mahler", 151, "run:7", "auto", 10)
        replacement, _ = self.routed.claim("mahler", 151, "session", "interactive", 10)
        self.assertGreater(replacement["epoch"], first["epoch"])
        self.routed.release("mahler", 151, holder="session", epoch=replacement["epoch"])
        self.assertIsNone(self.routed.lease("mahler", 151))
        self.assertEqual(self.local.item("mahler", 151)["epoch"], replacement["epoch"])
        # Simulate the first claim's response arriving after the replacement.
        from unittest.mock import patch
        with patch.object(self.routed, "_call", return_value={"lease": first, "info": {}}):
            self.routed.claim("mahler", 151, "run:7", "auto", 10)
        self.assertEqual(self.local.item("mahler", 151)["epoch"], replacement["epoch"])

    def test_remote_lease_never_uses_colliding_local_run_details(self):
        canonical_run = self.canonical.create_run(
            project="mahler", number=151, role="build", platform="copilot", epoch=1)
        local_run = self.local.create_run(
            project="mahler", number=151, role="review", platform="copilot", epoch=1,
            started_at=iso(self.clock() - timedelta(minutes=42)))
        self.assertEqual(local_run, canonical_run)  # ids collide across machines
        self.canonical.claim("mahler", 151, f"run:{canonical_run}", "auto", 10,
                             platform="copilot", run_id=canonical_run)

        lease = self.routed.lease("mahler", 151)
        self.assertIsNone(self.routed.run_for_lease(lease))
        self.assertEqual(router.lease_label(self.routed, lease),
                         f"mahler#151 — copilot auto run {canonical_run}")

    def test_remote_command_accepts_safe_argv_for_an_explicit_python(self):
        self.cfg["projects"]["mahler"]["remote_ledger"]["command"] = [
            "/opt/homebrew/bin/python3", "~/.mahler/app/bin/mahler"]
        routed = RoutedLedger(self.local, self.cfg, run=self.routed._run)
        lease, _ = routed.claim("mahler", 151, "run:7", "auto", 10)
        self.assertIsNotNone(lease)
        argv = self.requests[-1][0]
        self.assertEqual(argv[-3:], [
            "/opt/homebrew/bin/python3", "~/.mahler/app/bin/mahler",
            "ledger-remote-op"])

    def test_remote_command_argv_rejects_shell_syntax_and_options(self):
        for command in (["python3", "-c"], ["python3", "x;touch-bad"]):
            with self.subTest(command=command):
                self.cfg["projects"]["mahler"]["remote_ledger"]["command"] = command
                routed = RoutedLedger(self.local, self.cfg, run=self.routed._run)
                lease, info = routed.claim("mahler", 151, "run:7", "auto", 10)
                self.assertIsNone(lease)
                self.assertIn("invalid remote_ledger", info["unavailable"])
        # Also test invalid host
        self.cfg["projects"]["mahler"]["remote_ledger"]["command"] = [
            "/opt/homebrew/bin/python3", "~/.mahler/app/bin/mahler"]
        self.cfg["projects"]["mahler"]["remote_ledger"]["host"] = "invalid host with spaces"
        routed = RoutedLedger(self.local, self.cfg, run=self.routed._run)
        lease, info = routed.claim("mahler", 151, "run:7", "auto", 10)
        self.assertIsNone(lease)
        self.assertIn("invalid remote_ledger", info["unavailable"])
        # Test valid host and command still works
        self.cfg["projects"]["mahler"]["remote_ledger"]["host"] = "mike@mini.example.ts.net"
        routed = RoutedLedger(self.local, self.cfg, run=self.routed._run)
        lease, _ = routed.claim("mahler", 151, "run:7", "auto", 10)
        self.assertIsNotNone(lease)

    def test_unconfigured_project_stays_fully_local(self):
        lease, _ = self.routed.claim("work", 2, "run:2", "auto", 10)
        self.assertIsNotNone(lease)
        self.assertIsNotNone(self.local.lease("work", 2))
        self.assertEqual(self.requests, [])

    def test_remote_capacity_blocks_a_different_issue(self):
        first, _ = self.routed.claim("mahler", 1, "run:1", "auto", 10)
        second, info = self.routed.claim("mahler", 2, "run:2", "auto", 10)
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(info["at_capacity"][0]["number"], 1)

    def test_remote_handoff_preserves_slot_and_fencing(self):
        run, _ = self.routed.claim("mahler", 1, "run:1", "auto", 10)
        conductor, info = self.routed.claim(
            "mahler", 1, "conductor", "auto", 10,
            handoff_from=("run:1", run["epoch"]))
        self.assertEqual(info["handed_off_from"]["holder"], "work-laptop/run:1")
        self.assertEqual(conductor["holder"], "work-laptop/conductor")
        self.assertFalse(self.routed.lease_check("mahler", 1, run["epoch"]))
        self.assertTrue(self.routed.lease_check("mahler", 1, conductor["epoch"]))

    def test_remote_heartbeat_release_and_lease(self):
        lease, _ = self.routed.claim("mahler", 1, "run:1", "auto", 10)
        self.clock.advance(minutes=5)
        self.assertTrue(self.routed.heartbeat(
            "mahler", 1, "run:1", lease["epoch"], 10))
        self.assertEqual(self.routed.lease("mahler", 1)["epoch"], lease["epoch"])
        self.assertTrue(self.routed.release(
            "mahler", 1, holder="run:1", epoch=lease["epoch"]))
        self.assertIsNone(self.canonical.lease("mahler", 1))
        # Verify heartbeat fails with wrong epoch
        lease2, _ = self.routed.claim("mahler", 2, "run:2", "auto", 10)
        self.assertFalse(self.routed.heartbeat("mahler", 2, "run:2", lease2["epoch"] + 1, 10))
        # Verify release fails with wrong epoch
        self.assertFalse(self.routed.release("mahler", 2, holder="run:2", epoch=lease2["epoch"] + 1))
        # Verify lease_check fails with wrong epoch
        self.assertFalse(self.routed.lease_check("mahler", 2, lease2["epoch"] + 1))

    def test_remote_release_updates_only_the_callers_item_state(self):
        self.local.upsert_item("mahler", 1, state="working")
        self.canonical.upsert_item("mahler", 1, state="working")
        lease, _ = self.routed.claim("mahler", 1, "interactive:chat", "interactive", 30)

        self.assertTrue(self.routed.release(
            "mahler", 1, holder="interactive:chat", epoch=lease["epoch"],
            why="session finished"))

        self.assertEqual(self.local.item("mahler", 1)["state"], "ready")
        self.assertEqual(self.canonical.item("mahler", 1)["state"], "working")
        releases = self.local.q(
            "SELECT * FROM events WHERE kind='release' AND project='mahler' AND number=1")
        self.assertEqual(len(releases), 1)
        self.assertTrue(self.requests[-1][1]["caller_owns_state"])

    def test_remote_release_resume_restores_the_callers_saved_state(self):
        self.local.upsert_item("mahler", 1, state="parked")
        lease, _ = self.routed.claim("mahler", 1, "interactive:chat", "interactive", 30)
        self.routed.claim_working("mahler", 1, "claimed")
        self.assertEqual(self.local.item("mahler", 1)["claim_prev_state"], "parked")

        self.assertTrue(self.routed.release(
            "mahler", 1, holder="interactive:chat", epoch=lease["epoch"],
            to_state="resume"))

        self.assertEqual(self.local.item("mahler", 1)["state"], "parked")
        self.assertIsNone(self.local.item("mahler", 1)["claim_prev_state"])
        self.assertNotIn("to_state", self.requests[-1][1])
        self.assertIsNone(self.canonical.lease("mahler", 1))

    def test_remote_release_keeps_protocol_v1_state_compatibility(self):
        self.canonical.upsert_item("mahler", 1, state="working")
        lease, _ = self.canonical.claim(
            "mahler", 1, "old-client/interactive:chat", "interactive", 30)
        released = remote_lease_operation({
            "version": 1, "operation": "release", "project": "mahler", "number": 1,
            "holder": "old-client/interactive:chat", "epoch": lease["epoch"],
            "why": "old client finished",
        }, self.canonical_cfg, self.canonical)

        self.assertTrue(released)
        self.assertEqual(self.canonical.item("mahler", 1)["state"], "ready")

    def test_remote_working_item_is_not_orphaned_while_canonical_lease_is_live(self):
        self.local.upsert_item("mahler", 1, state="working")
        self.routed.claim("mahler", 1, "interactive:chat", "interactive", 30)

        self.assertEqual(self.routed.orphan_working_items(), [])

        self.clock.advance(minutes=31)
        self.assertEqual(
            [row["number"] for row in self.routed.orphan_working_items()], [1])

    def test_remote_orphan_recovery_fails_closed_when_host_is_unavailable(self):
        self.local.upsert_item("mahler", 1, state="working")

        def failed(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 255, "", "host unreachable")

        routed = RoutedLedger(self.local, self.cfg, run=failed)
        self.assertEqual(routed.orphan_working_items(), [])
        self.assertIn("host unreachable", routed.remote_error("mahler"))

    def test_status_rows_include_remote_working_lease(self):
        self.routed.claim("mahler", 1, "interactive:chat", "interactive", 30)
        self.local.upsert_item("mahler", 1, state="working")
        rows = self.routed.lease_rows("mahler")
        self.assertEqual([row["holder"] for row in rows],
                         ["work-laptop/interactive:chat"])

    def test_transport_failure_is_closed_for_every_operation(self):
        def failed(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 255, "", "host unreachable")

        routed = RoutedLedger(self.local, self.cfg, run=failed)
        lease, info = routed.claim("mahler", 1, "run:1", "auto", 10)
        self.assertIsNone(lease)
        self.assertIn("unavailable", info)
        self.assertIsNone(routed.lease("mahler", 1))
        self.assertFalse(routed.heartbeat("mahler", 1, "run:1", 1, 10))
        self.assertFalse(routed.release("mahler", 1, holder="run:1", epoch=1))
        self.assertFalse(routed.lease_check("mahler", 1, 1))
        self.assertIn("host unreachable", routed.remote_error("mahler"))
        # Verify local project still works
        local_lease, _ = routed.claim("work", 1, "run:1", "auto", 10)
        self.assertIsNotNone(local_lease)

    def test_malformed_success_response_is_also_closed(self):
        def malformed(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, "not json", "")

        routed = RoutedLedger(self.local, self.cfg, run=malformed)
        lease, info = routed.claim("mahler", 1, "run:1", "auto", 10)
        self.assertIsNone(lease)
        self.assertIn("malformed JSON", info["unavailable"])

    def test_endpoint_rejects_unknown_operation_and_disabled_project(self):
        with self.assertRaisesRegex(ValueError, "unsupported"):
            remote_lease_operation(
                {"version": 1, "operation": "query", "project": "mahler", "number": 1},
                self.canonical_cfg, self.canonical)
        with self.assertRaisesRegex(ValueError, "not enabled"):
            remote_lease_operation(
                {"version": 1, "operation": "lease", "project": "work", "number": 1},
                self.canonical_cfg, self.canonical)




class StateTests(unittest.TestCase):
    def test_set_state_logs_transition(self):
        led = Ledger(":memory:")
        led.upsert_item("p", 3, title="x")
        led.set_state("p", 3, "ready", "sorted")
        self.assertEqual(led.item("p", 3)["state"], "ready")
        ev = led.q("SELECT * FROM events WHERE kind='state'")[-1]
        self.assertIn("inbox -> ready", ev["detail"])

    def test_shipped_is_a_supported_state(self):
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        led.upsert_item("p", 3, state="verifying")
        led.set_state("p", 3, "shipped", "merged")
        self.assertEqual(led.item("p", 3)["state"], "shipped")

    def test_item_writes_reject_retired_or_unknown_states(self):
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        for state in ("tracking", "bogus"):
            with self.subTest(state=state), self.assertRaisesRegex(
                    ValueError, "invalid item state"):
                led.upsert_item("p", 3, state=state)


class ClosedUnbuiltTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)

    def test_only_done_items_with_an_unbuilt_reason_are_listed(self):
        for n, reason in enumerate(("not_planned", "duplicate", "completed", None), start=1):
            self.led.record_close_reason("p/q", n, reason)
            self.led.upsert_item("p/q", n, state="done")
        self.led.record_close_reason("p/q", 5, "not_planned")
        self.led.upsert_item("p/q", 5, state="shipped")
        self.led.upsert_item("other", 1, state="done")
        self.assertEqual(self.led.closed_unbuilt(),
                         {("p/q", 1): "not_planned", ("p/q", 2): "duplicate"})
        self.led.record_close_reason("p/q", 1, "completed")
        self.assertEqual(self.led.closed_unbuilt(), {("p/q", 2): "duplicate"})

    def test_leaving_done_forgets_the_close(self):
        keys = [f"{name}:p:1" for name in ("closed_reason", "closed_checked", "closed_open_pr",
                                           "dep_closed_ping", "ci_blocker_closed_ping")]
        for n in (1, 11):
            self.led.upsert_item("p", n, state="ready")
            self.led.record_close_reason("p", n, "not_planned")
        self.led.set_state("p", 1, "done")
        self.led.set_state("p", 11, "done")
        for key in keys[1:]:
            self.led.set_kv(key, "1")
        self.led.set_state("p", 1, "done", sorted_at=None)      # still done: keep it
        self.assertEqual([bool(self.led.get_kv(key)) for key in keys], [True] * len(keys))
        self.led.set_state("p", 1, "ready", "reopened")
        self.assertEqual([self.led.get_kv(key) for key in keys], [None] * len(keys))
        # A later real completion is not haunted by the old reason.
        self.led.set_state("p", 1, "done")
        self.assertEqual(self.led.closed_unbuilt(), {("p", 11): "not_planned"})


class QuietCompletionTests(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(":memory:", clock=lambda: datetime(2026, 9, 20, tzinfo=timezone.utc))
        self.addCleanup(self.led.close)
        self.led.upsert_item("x", 1, state="shipped", mirror=None)

    def test_complete_quiet_is_atomic_and_once(self):
        merged = iso(datetime(2026, 9, 1, tzinfo=timezone.utc))
        self.assertTrue(self.led.complete_quiet("x", 1, merged))
        self.assertFalse(self.led.complete_quiet("x", 1, merged))
        item = self.led.item("x", 1)
        self.assertEqual((item["state"], item["mirror"]), ("done", "mahler:shipped"))
        ev = self.led.q("SELECT * FROM completion_evidence")
        self.assertEqual([(e["kind"], e["created_at"][:10]) for e in ev], [("quiet", "2026-09-15")])
        self.assertEqual(len(self.led.q("SELECT * FROM events WHERE kind='uat_verdict'")), 1)

    def test_replacement_archives_history_and_resets_only_once(self):
        self.led.add_uat("x", 1, 10, "old", "Old", "check", "2026-09-01T00:00:00+00:00")
        self.led.complete_quiet("x", 1, "2026-09-01T00:00:00+00:00")
        for prefix in ("source_reopened", "shipped_closed", "reopen_mirror"):
            self.led.set_kv(f"{prefix}:x:1", "1")
        self.led.add_uat("x", 1, 11, "new", "New", "check", "2026-09-20T00:00:00+00:00")
        row = self.led.uat("x", 1)
        self.assertEqual((row["pr"], row["sha"], row["verdict"]), (11, "new", None))
        self.assertEqual(self.led.q("SELECT * FROM completion_evidence"), [])
        for prefix in ("source_reopened", "shipped_closed", "reopen_mirror"):
            self.assertIsNone(self.led.get_kv(f"{prefix}:x:1"))
        archive = self.led.q("SELECT detail FROM events WHERE kind='shipment_superseded'")
        self.assertEqual(len(archive), 1)
        self.assertIn('"quiet"', archive[0]["detail"])
        self.led.set_uat_verdict("x", 1, "fail", bug=99, note="broken")
        self.led.add_uat("x", 1, 11, "new", "New", "check")
        self.assertEqual(self.led.uat("x", 1)["verdict"], "fail")
        self.assertEqual(len(self.led.q("SELECT * FROM events WHERE kind='shipment_superseded'")), 1)

    def test_reopen_only_done_and_once(self):
        self.assertFalse(self.led.reopen_shipment("x", 1, "revert"))
        self.led.complete_quiet("x", 1, "2026-09-01T00:00:00+00:00")
        self.assertTrue(self.led.reopen_shipment("x", 1, "revert"))
        self.led.set_state("x", 1, "done", "again")
        self.assertFalse(self.led.reopen_shipment("x", 1, "revert"))
        item = self.led.item("x", 1)
        self.assertEqual((item["state"], item["priority"]), ("done", 1))
        self.assertEqual(len(self.led.q("SELECT * FROM completion_evidence")), 1)


class ClearUsageTests(unittest.TestCase):
    def test_clears_only_named_windows_of_one_platform(self):
        led = Ledger(":memory:")
        led.record_usage("kilo", "5h", 100.0, "2026-09-12T13:00:00+00:00")
        led.record_usage("kilo", "hold", 100.0, "2026-09-12T13:00:00+00:00")
        led.record_usage("kilo", "weekly", 40.0)
        led.record_usage("cline-free", "5h", 100.0, "2026-09-12T13:00:00+00:00")
        self.assertEqual(led.clear_usage("kilo", ["5h", "hold"]), 2)
        self.assertEqual(set(led.usage("kilo")), {"weekly"})
        self.assertEqual(set(led.usage("cline-free")), {"5h"})

    def test_no_windows_is_a_no_op(self):
        led = Ledger(":memory:")
        led.record_usage("kilo", "5h", 100.0)
        self.assertEqual(led.clear_usage("kilo", []), 0)
        self.assertEqual(set(led.usage("kilo")), {"5h"})


class SetupFailCounterTests(unittest.TestCase):
    def test_bump_counts_consecutively_and_reset_clears(self):
        led = Ledger(":memory:")
        led.upsert_item("p", 8, title="x")
        self.assertEqual(led.item("p", 8)["setup_fails"], 0)
        self.assertEqual(led.bump_setup_fails("p", 8), 1)
        self.assertEqual(led.bump_setup_fails("p", 8), 2)
        led.reset_setup_fails("p", 8)
        self.assertEqual(led.item("p", 8)["setup_fails"], 0)

    def test_setup_fails_column_is_added_to_legacy_databases(self):
        import os
        import sqlite3
        import tempfile
        from mahler.ledger import SCHEMA
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.db")
            con = sqlite3.connect(path)
            con.executescript("\n".join(l for l in SCHEMA.splitlines()
                                        if "setup_fails" not in l))
            con.execute("INSERT INTO items (project, number, state) VALUES ('p', 1, 'ready')")
            con.commit()
            con.close()
            led = Ledger(path)
            self.assertEqual(led.item("p", 1)["setup_fails"], 0)


class SchemaDriftTests(unittest.TestCase):
    """SCHEMA must describe the real runtime schema (mahler#97): the startup
    ALTER migrations exist for databases opened by older versions, not as a
    way to finish CREATE TABLE on fresh ones."""

    MIGRATED_ITEM_COLS = ("pr", "summary", "issue_body", "setup_fails", "parent",
                          "esc_tier", "esc_fails", "question", "options")
    MIGRATED_UAT_COLS = ("pr", "sha", "title", "needs", "shipped_at",
                         "verdict", "verdict_at", "bug", "note")

    def _cols(self, con, table):
        return {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}

    def test_fresh_schema_declares_every_migrated_column(self):
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        items = self._cols(led.con, "items")
        for col in self.MIGRATED_ITEM_COLS:
            self.assertIn(col, items)
            self.assertIn(col, SCHEMA)          # declared, not ALTERed in
        self.assertIn("summary", SCHEMA)        # the column ship.py reads

    def test_legacy_items_table_without_summary_is_migrated(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.db")
            con = sqlite3.connect(path)
            con.executescript("\n".join(l for l in SCHEMA.splitlines()
                                        if "summary" not in l))
            con.execute("INSERT INTO items (project, number, state) VALUES ('p', 1, 'ready')")
            con.commit()
            con.close()
            led = Ledger(path)
            self.addCleanup(led.close)
            self.assertIn("summary", self._cols(led.con, "items"))
            self.assertIsNone(led.item("p", 1)["summary"])

    def test_legacy_items_table_without_question_or_options_is_migrated(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.db")
            con = sqlite3.connect(path)
            con.executescript("\n".join(l for l in SCHEMA.splitlines()
                                        if "question" not in l and "options" not in l))
            con.execute("INSERT INTO items (project, number, state) VALUES ('p', 1, 'ready')")
            con.commit()
            con.close()
            led = Ledger(path)
            self.addCleanup(led.close)
            cols = self._cols(led.con, "items")
            self.assertIn("question", cols)
            self.assertIn("options", cols)
            item = led.item("p", 1)
            self.assertIsNone(item["question"])
            self.assertEqual(item["options"], "[]")

    def test_legacy_items_table_without_issue_body_is_migrated(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.db")
            con = sqlite3.connect(path)
            con.executescript("\n".join(l for l in SCHEMA.splitlines()
                                        if "issue_body" not in l))
            con.execute("INSERT INTO items (project, number, state) VALUES ('p', 1, 'ready')")
            con.commit()
            con.close()
            led = Ledger(path)
            self.addCleanup(led.close)
            self.assertIn("issue_body", self._cols(led.con, "items"))
            self.assertIsNone(led.item("p", 1)["issue_body"])

    def test_legacy_uat_table_with_missing_columns_is_migrated(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.db")
            con = sqlite3.connect(path)
            con.execute("CREATE TABLE uat (project TEXT NOT NULL, number INTEGER NOT NULL, "
                        "title TEXT, PRIMARY KEY (project, number))")
            con.execute("INSERT INTO uat (project, number, title) "
                        "VALUES ('p', 1, 'Legacy UAT')")
            con.commit()
            con.close()

            led = Ledger(path)
            self.addCleanup(led.close)

            cols = self._cols(led.con, "uat")
            for col in self.MIGRATED_UAT_COLS:
                self.assertIn(col, cols)
            rows = led.shipment_history("p")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["title"], "Legacy UAT")
            self.assertIsNone(rows[0]["verdict_at"])


class MaintenanceConfigTests(unittest.TestCase):
    def test_defaults_cover_all_passes(self):
        maintenance = config.DEFAULTS["defaults"]["maintenance"]
        self.assertTrue(maintenance["enabled"])
        self.assertEqual(maintenance["cadence_days"], 30)
        self.assertEqual(maintenance["merged_threshold"], 20)
        self.assertEqual(maintenance["cooldown_days"], 14)
        self.assertEqual(maintenance["passes"], list(config.MAINTENANCE_PASSES))

    def test_project_maintenance_partially_overrides_defaults(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["p"] = {
            "maintenance": {"enabled": False, "passes": ["security"], "cadence_days": 45},
        }
        maintenance = config.maintenance_policy(cfg, "p")
        self.assertFalse(maintenance["enabled"])
        self.assertEqual(maintenance["passes"], ["security"])
        self.assertEqual(maintenance["cadence_days"], 45)
        self.assertEqual(maintenance["merged_threshold"], 20)
        self.assertEqual(maintenance["cooldown_days"], 14)

    def test_project_maintenance_table_loads_from_toml(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "config.toml")
            with open(path, "w") as fh:
                fh.write("""
[projects.p]
enabled = true
repo = "owner/project"
path = "/tmp/project"

[projects.p.maintenance]
enabled = false
passes = ["health", "guidance"]
""")
            with open(path, "rb") as fh:
                loaded = tomllib.load(fh)
            cfg = config.load(path)
        maintenance = loaded["projects"]["p"]["maintenance"]
        self.assertFalse(maintenance["enabled"])
        self.assertEqual(maintenance["passes"], ["health", "guidance"])
        loaded_policy = config.maintenance_policy(cfg, "p")
        self.assertFalse(loaded_policy["enabled"])
        self.assertEqual(loaded_policy["passes"], ["health", "guidance"])
        self.assertEqual(loaded_policy["cadence_days"], 30)


class MaintenanceCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.led = Ledger(":memory:", clock=self.clock)
        self.addCleanup(self.led.close)

    def test_threshold_due(self):
        self.led.set_maintenance_checkpoint("p", "security", merged_since=20)
        self.assertTrue(self.led.maintenance_due("p", "security"))

    def test_cadence_due(self):
        self.led.reset_maintenance("p", "security")
        self.clock.advance(days=30)
        self.assertTrue(self.led.maintenance_due("p", "security"))

    def test_not_due(self):
        self.led.reset_maintenance("p", "security")
        self.clock.advance(days=29, hours=23, minutes=59)
        self.led.set_maintenance_checkpoint("p", "security", merged_since=19)
        self.assertFalse(self.led.maintenance_due("p", "security"))

    def test_first_run_is_due(self):
        self.assertTrue(self.led.maintenance_due("p", "security"))

    def test_reset_then_not_due(self):
        self.led.set_maintenance_checkpoint(
            "p", "security", last_filed_at="2020-01-01T00:00:00+00:00",
            merged_since=99)
        self.led.reset_maintenance("p", "security")
        self.assertFalse(self.led.maintenance_due("p", "security"))

    def test_project_and_pass_counters_do_not_leak(self):
        self.led.reset_maintenance("p", "security")
        self.led.record_shipped("p", ["security"])
        self.assertEqual(
            self.led.maintenance_checkpoint("p", "security")["merged_since"], 1)
        self.assertEqual(
            self.led.maintenance_checkpoint("p", "health")["merged_since"], 0)
        self.assertEqual(
            self.led.maintenance_checkpoint("q", "security")["merged_since"], 0)
        self.led.reset_maintenance("p", "health")
        self.led.reset_maintenance("q", "security")
        self.assertTrue(self.led.maintenance_due("p", "security", merged_threshold=1))
        self.assertFalse(self.led.maintenance_due("p", "health", merged_threshold=1))
        self.assertFalse(self.led.maintenance_due("q", "security", merged_threshold=1))

    def test_shipped_event_increments_only_selected_passes(self):
        self.led.event("shipped", "p", 1, {"pr": 2}, passes=["security", "tests"])
        self.assertEqual(
            self.led.maintenance_checkpoint("p", "security")["merged_since"], 1)
        self.assertEqual(
            self.led.maintenance_checkpoint("p", "tests")["merged_since"], 1)
        self.assertEqual(
            self.led.maintenance_checkpoint("p", "health")["merged_since"], 0)


class InvariantAndOrphanTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.led = Ledger(":memory:", clock=self.clock)
        self.addCleanup(self.led.close)

    def test_plan_check_lease_release_preserves_waiting_state(self):
        self.led.upsert_item("p", 1, state="plan-check")
        self.led.claim("p", 1, "run:1", "auto", 10)
        self.assertTrue(self.led.release("p", 1, holder="run:1"))
        self.assertEqual(self.led.item("p", 1)["state"], "plan-check")
        self.assertIsNone(self.led.lease("p", 1))

    def test_release_working_item_sets_ready_atomically(self):
        self.led.upsert_item("p", 1, state="ready")
        self.led.claim("p", 1, "run:1", "auto", 10)
        self.led.set_state("p", 1, "working", "run 1 started")
        self.assertEqual(self.led.item("p", 1)["state"], "working")

        ok = self.led.release("p", 1, holder="run:1")
        self.assertTrue(ok)
        self.assertIsNone(self.led.lease("p", 1))
        self.assertEqual(self.led.item("p", 1)["state"], "ready")
        ev = self.led.q("SELECT * FROM events WHERE kind='state'")[-1]
        self.assertIn("working -> ready", ev["detail"])

    def test_release_non_working_item_preserves_state(self):
        for state in ("verifying", "done", "needs_you", "failed", "parked"):
            self.led.upsert_item("p", 2, state="ready")
            self.led.claim("p", 2, "run:2", "auto", 10)
            self.led.set_state("p", 2, state, "reason")
            self.assertEqual(self.led.item("p", 2)["state"], state)

            self.led.release("p", 2, holder="run:2")
            self.assertEqual(self.led.item("p", 2)["state"], state)

    def test_release_explicit_to_state_none_preserves_working(self):
        self.led.upsert_item("p", 1, state="working")
        self.led.claim("p", 1, "run:1", "auto", 10)
        self.led.release("p", 1, holder="run:1", to_state=None)
        self.assertEqual(self.led.item("p", 1)["state"], "working")
        # Verify lease is still released
        self.assertIsNone(self.led.lease("p", 1))
        # Verify no state transition event was logged
        events = self.led.q("SELECT * FROM events WHERE kind='state' AND project='p' AND number=1")
        self.assertEqual(len(events), 0)

    def test_orphan_working_items_query(self):
        # 1. working with live lease -> not orphan
        self.led.upsert_item("p", 1, state="working")
        self.led.claim("p", 1, "run:1", "auto", 10)

        # 2. working with active run -> not orphan
        self.led.upsert_item("p", 2, state="working")
        self.led.create_run(project="p", number=2, role="build", platform="claude", epoch=1, status="running")

        # 3. working with no lease and no run -> orphan!
        self.led.upsert_item("p", 3, state="working")

        # 4. ready with no lease -> not orphan
        self.led.upsert_item("p", 4, state="ready")

        orphans = self.led.orphan_working_items()
        self.assertEqual([o["number"] for o in orphans], [3])
        self.assertEqual(self.led.orphan_working_items("other"), [])

    def test_orphan_lease_rows_query(self):
        # 1. lease on working item -> not orphan lease
        self.led.upsert_item("p", 1, state="working")
        self.led.claim("p", 1, "run:1", "auto", 10)

        # 2. lease on verifying item -> not orphan lease
        self.led.upsert_item("p", 2, state="verifying")
        self.led.claim("p", 2, "conductor", "auto", 10)

        # 3. lease on ready item with no run -> orphan lease!
        self.led.upsert_item("p", 3, state="ready")
        self.led.claim("p", 3, "stale:holder", "auto", 10)

        # 4. lease on done item with no run -> orphan lease!
        self.led.upsert_item("p", 4, state="done")
        self.led.claim("p", 4, "stale:holder2", "auto", 10)

        # 5. every other idle state is also an orphan lease
        for n, state in enumerate(("inbox", "needs_you", "failed", "parked", "parent"), 10):
            self.led.upsert_item("p", n, state=state)
            self.led.claim("p", n, f"stale:{state}", "auto", 10)

        # 6. lease on ready item WITH an active run -> not orphan lease (watchdog owns)
        self.led.upsert_item("p", 5, state="ready")
        self.led.claim("p", 5, "run:5", "auto", 10)
        self.led.create_run(project="p", number=5, role="build", platform="claude", epoch=1, status="running")

        # 7. lease on ready item WITH a stopping run -> not orphan lease
        self.led.upsert_item("p", 6, state="ready")
        self.led.claim("p", 6, "run:6", "auto", 10)
        self.led.create_run(project="p", number=6, role="build", platform="claude", epoch=1, status="stopping")

        orphans = self.led.orphan_lease_rows()
        self.assertEqual(sorted(o["number"] for o in orphans), [3, 4, 10, 11, 12, 13, 14])

    def test_orphan_lease_rows_excludes_stopping_run(self):
        # Verify that stopping runs also prevent orphan classification
        self.led.upsert_item("p", 10, state="ready")
        self.led.claim("p", 10, "run:10", "auto", 10)
        self.led.create_run(project="p", number=10, role="build", platform="claude", epoch=1, status="stopping")
        orphans = self.led.orphan_lease_rows()
        self.assertNotIn(10, [o["number"] for o in orphans])

class IndexTests(unittest.TestCase):
    """Query indexes (issue #89): created on fresh DBs and applied to existing
    ones at startup, without touching table structure."""

    EXPECTED = {
        "idx_items_project_state", "idx_items_state",
        "idx_runs_status_project", "idx_runs_item_status", "idx_runs_ended",
        "idx_runs_estimate_samples",
        "idx_events_kind_at", "idx_events_item",
    }

    def _indexes(self, con):
        return {r["name"] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'")}

    def test_fresh_db_has_query_indexes(self):
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        self.assertTrue(self.EXPECTED <= self._indexes(led.con))

    def test_existing_db_gets_indexes_at_startup(self):
        # Simulate a legacy database: same tables, no query indexes.
        legacy_lines, skipping = [], False
        for line in SCHEMA.splitlines():
            if line.lstrip().upper().startswith("CREATE INDEX"):
                skipping = ";" not in line
                continue
            if skipping:
                skipping = ";" not in line
                continue
            legacy_lines.append(line)
        legacy = "\n".join(legacy_lines)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "mahler.db")
            con = sqlite3.connect(path)
            con.row_factory = sqlite3.Row
            con.executescript(legacy)
            con.execute("INSERT INTO items (project, number, state) VALUES ('p', 1, 'ready')")
            con.commit()
            con.close()

            led = Ledger(path)  # the startup schema update must add the indexes
            self.addCleanup(led.close)
            self.assertTrue(self.EXPECTED <= self._indexes(led.con))
            # ... and the pre-existing data survives untouched
            self.assertEqual(led.item("p", 1)["state"], "ready")

    def test_reopening_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "mahler.db")
            led = Ledger(path)
            led.close()
            led = Ledger(path)
            self.addCleanup(led.close)
            self.assertEqual(self.EXPECTED, self.EXPECTED & self._indexes(led.con))

    def test_planner_uses_index_for_active_runs(self):
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        led.create_run(project="p", number=1, role="build", platform="claude", epoch=1)
        plan = " ".join(r[3] for r in led.q(
            "EXPLAIN QUERY PLAN SELECT * FROM runs WHERE status IN ('running','stopping')"))
        # no full table scan: one of the runs-status indexes is chosen
        self.assertRegex(plan, r"USING INDEX idx_runs_\w+")

    def test_planner_uses_partial_index_for_recent_estimate_samples(self):
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        plan = " ".join(r[3] for r in led.q(f"""
            EXPLAIN QUERY PLAN
            SELECT est_mins, actual_mins FROM runs INDEXED BY idx_runs_estimate_samples
            WHERE {ESTIMATE_SAMPLE_SQL}
              AND est_mins IS NOT NULL AND actual_mins IS NOT NULL AND est_mins > 0
            ORDER BY ended_at DESC, id DESC LIMIT 20
        """))
        self.assertIn("USING INDEX idx_runs_estimate_samples", plan)


class PlatformOutcomeTests(unittest.TestCase):
    """mahler#206: the ledger-side data the platform-tier audit reads."""

    def setUp(self):
        self.clock = Clock()
        self.led = Ledger(":memory:", clock=self.clock)
        self.addCleanup(self.led.close)

    def _run(self, platform, outcome, role="build", started_ago_days=0, size=None):
        started = self.clock() - timedelta(days=started_ago_days)
        run_id = self.led.create_run(project="p", number=1, role=role, platform=platform,
                                     epoch=1, status="ended", outcome=outcome,
                                     started_at=iso(started), size=size)
        return run_id

    def test_platform_outcomes_counts_done_and_needs_you(self):
        self._run("kilo", "DONE")
        self._run("kilo", "DONE")
        self._run("kilo", "NEEDS-YOU")
        self._run("kilo", "exit 1")
        stats = self.led.platform_outcomes()
        self.assertEqual(stats["kilo"], {"runs": 4, "done": 2, "needs_you": 1, "not_started": 0, "by_size": {None: {"runs": 4, "done": 2}}})

    def test_outcome_not_started_recognizes_only_pre_agent_outcomes(self):
        for outcome in ["launch failed: AttributeError: missing get", "launch failed:",
                        "not claimed"]:
            with self.subTest(outcome=outcome):
                self.assertTrue(outcome_not_started(outcome))
        for outcome in [None, "", "DONE", "NEEDS-YOU", "BLOCKED", "exit 1",
                        "no status line", "not claimed later", "launch failed"]:
            with self.subTest(outcome=outcome):
                self.assertFalse(outcome_not_started(outcome))

    def test_platform_outcomes_separates_runs_that_never_started(self):
        for outcome in ["DONE", "NEEDS-YOU", "BLOCKED", "exit 1", "no status line", None]:
            self._run("kilo", outcome, size="s")
        for outcome in ["launch failed: missing get", "launch failed: missing get",
                        "launch failed: unavailable CLI", "not claimed"]:
            self._run("kilo", outcome, role="fix", size="m")
        self.assertEqual(self.led.platform_outcomes()["kilo"], {
            "runs": 6, "done": 1, "needs_you": 1, "not_started": 4,
            "by_size": {"s": {"runs": 6, "done": 1}}})

    def test_platform_outcomes_all_launches_failed(self):
        self._run("kilo", "launch failed: unavailable CLI", size="s")
        self._run("kilo", "launch failed: unavailable CLI", size="m")
        self.assertEqual(self.led.platform_outcomes()["kilo"], {
            "runs": 0, "done": 0, "needs_you": 0, "not_started": 2, "by_size": {}})

    def test_not_started_counts_respect_role_status_and_since(self):
        self._run("kilo", "not claimed", started_ago_days=200)
        self._run("kilo", "not claimed", role="sort")
        running = self._run("kilo", "launch failed: pending")
        self.led.update_run(running, status="running")
        self._run("kilo", "not claimed", role="fix", started_ago_days=1)
        stats = self.led.platform_outcomes(since=self.clock() - timedelta(days=30))
        self.assertEqual(stats["kilo"]["not_started"], 1)
        self.assertEqual(stats["kilo"]["runs"], 0)

    def test_platform_outcomes_ignores_sort_role(self):
        self._run("claude", "READY", role="sort")
        stats = self.led.platform_outcomes()
        self.assertNotIn("claude", stats)

    def test_platform_outcomes_respects_since(self):
        self._run("kilo", "DONE", started_ago_days=200)
        self._run("kilo", "DONE", started_ago_days=1)
        recent = self.led.platform_outcomes(since=self.clock() - timedelta(days=30))
        self.assertEqual(recent["kilo"]["runs"], 1)
        all_time = self.led.platform_outcomes()
        self.assertEqual(all_time["kilo"]["runs"], 2)

    def test_platform_escalations_reads_structured_detail(self):
        self.led.event("escalated", "p", 1,
                       {"tier_from": 0, "tier_to": 2, "platform": "kilo", "reason": "2 failures"})
        self.led.event("escalated", "p", 2,
                       {"tier_from": 2, "tier_to": 3, "platform": "kilo", "reason": "red CI"})
        self.led.event("escalated", "p", 3,
                       {"tier_from": 2, "tier_to": 3, "platform": "agy-claude", "reason": "red CI"})
        counts = self.led.platform_escalations()
        self.assertEqual(counts, {"kilo": 2, "agy-claude": 1})

    def test_platform_escalations_skips_legacy_string_detail(self):
        self.led.event("escalated", "p", 1, "tier 0 -> 2 (red CI)")
        self.assertEqual(self.led.platform_escalations(), {})

    def test_platform_escalations_respects_since(self):
        self.clock.advance(days=0)
        self.led.event("escalated", "p", 1, {"platform": "kilo"})
        self.clock.advance(days=10)
        cutoff = self.clock()
        self.clock.advance(days=1)
        self.led.event("escalated", "p", 2, {"platform": "kilo"})
        self.assertEqual(self.led.platform_escalations(since=cutoff), {"kilo": 1})


class UatTests(unittest.TestCase):
    """The UAT queue's rows (mahler#250): what shipped with a needs-human
    list, and the verdict you record from the console."""
    def setUp(self):
        self.clock = Clock()
        self.led = Ledger(':memory:', clock=self.clock)
        self.addCleanup(self.led.close)

    def test_shipment_history_is_bounded_per_project_and_keeps_passes(self):
        for project in ('a', 'b'):
            for n in range(25):
                self.led.add_uat(project, n, 88, 'abc', 'Change', '')
                self.led.set_uat_verdict(project, n, 'pass')
            rows = self.led.shipment_history(project)
            self.assertEqual([r['number'] for r in rows], list(range(24, 4, -1)))
        self.assertEqual(self.led.q1('SELECT count(*) AS n FROM uat')['n'], 50)

    def test_report_failure_preserves_historical_pass_and_is_idempotent(self):
        self.led.add_uat('x', 5, 88, 'abc', 'Change', '')
        self.led.set_uat_verdict('x', 5, 'pass')
        before = dict(self.led.uat('x', 5))
        self.assertTrue(self.led.report_shipment_failure('x', 5, 99, 'broken'))
        self.assertFalse(self.led.report_shipment_failure('x', 5, 100, 'again'))
        after = self.led.uat('x', 5)
        self.assertEqual(after['verdict'], 'pass')
        self.assertEqual(after['verdict_at'], before['verdict_at'])
        self.assertEqual((after['bug'], after['note']), (99, 'broken'))

    def test_add_pending_and_verdict(self):
        self.led.add_uat('x', 5, 88, '4c1f0ab0123', 'Wired the exporter',
                         '- the new ping arrives')
        row = self.led.uat('x', 5)
        self.assertEqual((row['pr'], row['sha'], row['title'], row['needs']),
                         (88, '4c1f0ab0123', 'Wired the exporter',
                          '- the new ping arrives'))
        self.assertEqual(row['shipped_at'], iso(self.clock()))
        self.assertIsNone(row['verdict'])
        history = self.led.shipment_history('x')
        self.assertEqual([r['number'] for r in history], [5])
        self.assertIsNone(history[0]['completion_kind'])

    def test_add_is_idempotent(self):
        self.led.add_uat('x', 5, 88, 'a', 't', 'n')
        self.led.add_uat('x', 5, 88, 'a', 'other', 'other')
        row = self.led.uat('x', 5)
        self.assertEqual((row['pr'], row['title']), (88, 't'))

    def test_set_verdict_records_pass_and_fail(self):
        self.led.add_uat('x', 5, 88, 'a', 't', 'n')
        self.led.add_uat('x', 6, 89, 'b', 't', 'n')
        self.clock.advance(minutes=1)
        self.assertTrue(self.led.set_uat_verdict('x', 5, 'pass'))
        self.assertTrue(self.led.set_uat_verdict('x', 6, 'fail', bug=42,
                                                 note='the ping never arrived'))
        p, f = self.led.uat('x', 5), self.led.uat('x', 6)
        self.assertEqual((p['verdict'], p['verdict_at'], p['bug'], p['note']),
                         ('pass', iso(self.clock()), None, None))
        self.assertEqual((f['verdict'], f['bug'], f['note']),
                         ('fail', 42, 'the ping never arrived'))

    def test_a_recorded_verdict_never_changes(self):
        self.led.add_uat('x', 5, 88, 'a', 't', 'n')
        self.assertTrue(self.led.set_uat_verdict('x', 5, 'pass'))
        self.assertFalse(self.led.set_uat_verdict('x', 5, 'fail', bug=1, note='no'))
        row = self.led.uat('x', 5)
        self.assertEqual((row['verdict'], row['bug'], row['note']), ('pass', None, None))


if __name__ == "__main__":
    unittest.main()



class ConsoleQueueTests(unittest.TestCase):
    def test_queue_due_cancel_finish(self):
        clock = Clock()
        led = Ledger(':memory:', clock=clock)
        self.addCleanup(led.close)
        first = led.queue_action('answer', 'p', 1, {'text': 'yes'}, 60)
        second = led.queue_action('other')
        self.assertEqual([r['id'] for r in led.due_actions()], [second])
        self.assertEqual(json.loads(led.pending_actions('answer')[0]['payload']), {'text': 'yes'})
        self.assertTrue(led.cancel_action(second))
        self.assertFalse(led.cancel_action(second))
        clock.advance(seconds=60)
        self.assertEqual([r['id'] for r in led.due_actions(limit=1)], [first])
        led.finish_action(first, 'done', 'posted')
        self.assertFalse(led.cancel_action(first))
        self.assertEqual(led.pending_actions(), [])
        row = led.q1('SELECT * FROM console_actions WHERE id=?', (first,))
        self.assertEqual((row['status'], row['result'], row['done_at']), ('done', 'posted', iso(clock())))
        with self.assertRaises(ValueError):
            led.finish_action(first, 'pending')
        with self.assertRaises(ValueError):
            led.finish_action(first, 'sending')

    def test_claimed_action_is_open_but_no_longer_pending(self):
        clock = Clock()
        led = Ledger(':memory:', clock=clock)
        self.addCleanup(led.close)
        id = led.queue_action('answer', 'p', 1, {'text': 'yes'})
        other = led.queue_action('capture', 'p')
        self.assertTrue(led.claim_action(id))
        self.assertFalse(led.claim_action(id))          # only one drain gets it
        self.assertFalse(led.cancel_action(id))         # Undo is too late
        row = led.q1('SELECT * FROM console_actions WHERE id=?', (id,))
        self.assertEqual((row['status'], row['done_at'], row['result']), ('sending', None, None))
        ids = lambda rows: [r['id'] for r in rows]      # noqa: E731
        self.assertEqual(ids(led.due_actions()), [other])
        self.assertEqual(ids(led.pending_actions()), [other])
        self.assertEqual(ids(led.pending_actions('answer')), [])
        self.assertEqual(ids(led.sending_actions()), [id])
        self.assertEqual(ids(led.sending_actions('capture')), [])
        self.assertEqual(ids(led.open_actions()), [id, other])
        self.assertEqual(ids(led.open_actions('answer')), [id])
        clock.advance(seconds=5)
        led.finish_action(id, 'done', 'posted')
        row = led.q1('SELECT * FROM console_actions WHERE id=?', (id,))
        self.assertEqual((row['status'], row['result'], row['done_at']),
                         ('done', 'posted', iso(clock())))
        self.assertEqual(ids(led.open_actions()), [other])
        led.finish_action(id, 'failed', 'late')         # an outcome never changes
        self.assertEqual(led.q1('SELECT status FROM console_actions WHERE id=?', (id,))[0], 'done')
        self.assertFalse(led.claim_action(id))
        self.assertTrue(led.cancel_action(other))
        self.assertFalse(led.claim_action(other))       # a cancelled row never sends


class ReleaseLedgerTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.led = Ledger(':memory:', clock=self.clock)
        self.addCleanup(self.led.close)

    def test_existing_ledger_migrates_without_data_loss(self):
        with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as f:
            db_path = f.name
        self.addCleanup(lambda: os.unlink(db_path) if os.path.exists(db_path) else None)

        # Create a database with old schema (without releases or release_items)
        con = sqlite3.connect(db_path)
        con.execute("CREATE TABLE items (project TEXT, number INTEGER, title TEXT, state TEXT, labels TEXT, priority INTEGER, depends TEXT, PRIMARY KEY (project, number))")
        con.execute("CREATE TABLE uat (project TEXT, number INTEGER, pr INTEGER, sha TEXT, title TEXT, needs TEXT, shipped_at TEXT, verdict TEXT, verdict_at TEXT, bug INTEGER, note TEXT, PRIMARY KEY(project, number))")
        con.execute("INSERT INTO items VALUES ('proj', 1, 'Legacy item', 'done', '[]', 2, '[]')")
        con.execute("INSERT INTO uat (project, number, title) VALUES ('proj', 1, 'Legacy UAT')")
        con.commit()
        con.close()

        # Open with Ledger
        led = Ledger(db_path, clock=self.clock)
        self.addCleanup(led.close)

        # Confirm existing data was preserved
        item = led.item('proj', 1)
        self.assertIsNotNone(item)
        self.assertEqual(item['title'], 'Legacy item')
        uat = led.uat('proj', 1)
        self.assertIsNotNone(uat)
        self.assertEqual(uat['title'], 'Legacy UAT')

        # Confirm new release tables exist and are functional
        self.assertEqual(led.unreleased_items('proj'), [])
        led.snapshot_release_item('proj', 1, pr=10, title='Legacy item', summary='shipped legacy',
                                  merge_sha='abc1234', labels=['type:feature'])
        unrel = led.unreleased_items('proj')
        self.assertEqual(len(unrel), 1)
        self.assertEqual(unrel[0]['number'], 1)
        self.assertEqual(unrel[0]['merge_sha'], 'abc1234')

    def test_release_items_snapshot_and_idempotent_retries(self):
        self.led.snapshot_release_item(
            'p', 42, pr=100, title='Add feature', summary='added feature',
            merge_sha='sha42', labels=['type:feature'], shipped_at=iso(self.clock()))

        unrel = self.led.unreleased_items('p')
        self.assertEqual(len(unrel), 1)
        item = unrel[0]
        self.assertEqual(item['number'], 42)
        self.assertEqual(item['pr'], 100)
        self.assertEqual(item['title'], 'Add feature')
        self.assertEqual(item['summary'], 'added feature')
        self.assertEqual(item['merge_sha'], 'sha42')
        self.assertEqual(json.loads(item['labels']), ['type:feature'])
        self.assertEqual(item['shipped_at'], iso(self.clock()))
        self.assertIsNone(item['release_id'])

        # Retry snapshot (same item) must be idempotent and not duplicate
        self.led.snapshot_release_item(
            'p', 42, pr=100, title='Add feature', summary='added feature (updated)',
            merge_sha='sha42', labels=['type:feature'])
        unrel_after = self.led.unreleased_items('p')
        self.assertEqual(len(unrel_after), 1)
        self.assertEqual(unrel_after[0]['summary'], 'added feature (updated)')

    def test_create_release_and_query_exact_items_after_later_shipments(self):
        # Ship items 1 and 2
        self.led.snapshot_release_item('p', 1, pr=11, title='First', summary='did 1',
                                      merge_sha='sha1', labels=['type:feature'])
        self.clock.advance(minutes=10)
        self.led.snapshot_release_item('p', 2, pr=12, title='Second', summary='did 2',
                                      merge_sha='sha2', labels=['type:bug'])

        self.assertEqual(len(self.led.unreleased_items('p')), 2)

        # Create release 0.1.0
        rel = self.led.create_release('p', '0.1.0', checkpoint_sha='sha2', notes='Release 0.1.0 notes')
        self.assertIsNotNone(rel)
        self.assertEqual(rel['version'], '0.1.0')
        self.assertEqual(rel['checkpoint_sha'], 'sha2')
        self.assertEqual(rel['state'], 'published')
        self.assertIsNotNone(rel['created_at'])
        self.assertIsNotNone(rel['published_at'])

        # Unreleased items is now empty
        self.assertEqual(self.led.unreleased_items('p'), [])

        # Exact items in release 0.1.0 are queryable
        items_rel1 = self.led.release_items_for_release(rel['id'])
        self.assertEqual([r['number'] for r in items_rel1], [1, 2])

        # Ship items 3 and 4 later
        self.clock.advance(days=1)
        self.led.snapshot_release_item('p', 3, pr=13, title='Third', summary='did 3',
                                      merge_sha='sha3', labels=['type:feature'])
        self.led.snapshot_release_item('p', 4, pr=14, title='Fourth', summary='did 4',
                                      merge_sha='sha4', labels=['type:bug'])

        # Unreleased now has 3 and 4
        self.assertEqual([r['number'] for r in self.led.unreleased_items('p')], [3, 4])

        # Release 1 still has exactly items 1 and 2
        self.assertEqual([r['number'] for r in self.led.release_items_for_release(rel['id'])], [1, 2])

        # A retried snapshot for item 1 does NOT reassign it to unreleased
        self.led.snapshot_release_item('p', 1, pr=11, title='First', summary='did 1 retry',
                                      merge_sha='sha1', labels=['type:feature'])
        self.assertEqual([r['number'] for r in self.led.unreleased_items('p')], [3, 4])
        self.assertEqual([r['number'] for r in self.led.release_items_for_release(rel['id'])], [1, 2])

    def test_partial_item_numbers_in_create_release(self):
        self.led.snapshot_release_item('p', 1, title='One')
        self.led.snapshot_release_item('p', 2, title='Two')
        self.led.snapshot_release_item('p', 3, title='Three')

        rel = self.led.create_release('p', '0.1.0', item_numbers=[1, 3])
        self.assertEqual([r['number'] for r in self.led.release_items_for_release(rel['id'])], [1, 3])
        self.assertEqual([r['number'] for r in self.led.unreleased_items('p')], [2])

    def test_get_and_list_releases(self):
        self.led.snapshot_release_item('p', 1, title='One')
        r1 = self.led.create_release('p', '0.1.0', checkpoint_sha='sha1')
        self.led.snapshot_release_item('p', 2, title='Two')
        r2 = self.led.create_release('p', '0.2.0', checkpoint_sha='sha2')

        self.assertEqual(self.led.get_release('p', version='0.1.0')['id'], r1['id'])
        self.assertEqual(self.led.get_release('p', release_id=r2['id'])['version'], '0.2.0')
        self.assertEqual(self.led.latest_release('p')['version'], '0.2.0')
        self.assertEqual([r['version'] for r in self.led.list_releases('p')], ['0.2.0', '0.1.0'])

    def test_nested_tx_commits_both(self):
        with self.led._tx():
            self.led.upsert_item("p", 1, title="One")
            with self.led._tx():
                self.led.upsert_item("p", 2, title="Two")
        self.assertIsNotNone(self.led.item("p", 1))
        self.assertIsNotNone(self.led.item("p", 2))

    def test_nested_tx_rollback_inner_preserves_outer(self):
        with self.led._tx():
            self.led.upsert_item("p", 1, title="One")
            try:
                with self.led._tx():
                    self.led.upsert_item("p", 2, title="Two")
                    raise RuntimeError("inner fail")
            except RuntimeError:
                pass
        self.assertIsNotNone(self.led.item("p", 1))
        self.assertIsNone(self.led.item("p", 2))


class RunAccountingMigrationTests(unittest.TestCase):
    def test_old_run_schema_migrates_and_round_trips(self):
        new_cols = ("tokens_in", "tokens_cached", "tokens_out", "tokens_reasoning",
                    "cost_usd", "cost_source", "credits", "quota_used")
        for col in new_cols:
            self.assertIn(col, SCHEMA)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.db")
            con = sqlite3.connect(path)
            con.executescript("\n".join(l for l in SCHEMA.splitlines()
                                        if not any(c in l for c in new_cols)))
            con.execute("INSERT INTO runs (project,number,role,platform,epoch,status,started_at) "
                        "VALUES ('p',1,'build','codex',0,'ended','2026-09-23T00:00:00Z')")
            con.commit()
            con.close()
            led = Ledger(path)
            self.assertIsNone(led.run(1)["tokens_out"])
            values = dict(tokens_in=100, tokens_cached=50, tokens_out=20,
                          tokens_reasoning=10, cost_usd=.001, cost_source="priced",
                          credits=1.5, quota_used='{"5h": 1.2}')
            led.update_run(1, **values)
            led.close()
            led = Ledger(path)
            try:
                for key, value in values.items():
                    self.assertEqual(led.run(1)[key], value)
            finally:
                led.close()


class LedgerInitializationResourcesTests(unittest.TestCase):
    def test_setup_failure_closes_connection_once_and_preserves_error(self):
        from unittest import mock

        for stage in ('pragma', 'schema', 'migration'):
            for close_fails in (False, True):
                with self.subTest(stage=stage, close_fails=close_fails):
                    error = sqlite3.OperationalError('setup failed')

                    class Connection(sqlite3.Connection):
                        closes = 0

                        def execute(self, sql, *args):
                            if (stage == 'pragma' and sql.startswith('PRAGMA')) or (
                                    stage == 'migration' and sql.startswith('UPDATE items')):
                                raise error
                            return super().execute(sql, *args)

                        def executescript(self, sql):
                            if stage == 'schema':
                                raise error
                            return super().executescript(sql)

                        def close(self):
                            self.closes += 1
                            super().close()
                            if close_fails:
                                raise RuntimeError('close failed')

                    con = sqlite3.connect(':memory:', factory=Connection)
                    led = Ledger.__new__(Ledger)
                    with mock.patch('mahler.ledger.sqlite3.connect', return_value=con):
                        with self.assertRaises(sqlite3.OperationalError) as caught:
                            led.__init__(':memory:')
                    self.assertIs(caught.exception, error)
                    self.assertEqual(con.closes, 1)
                    with self.assertRaises(sqlite3.ProgrammingError):
                        con.execute('SELECT 1')
                    led.__del__()
                    self.assertEqual(con.closes, 1)


class CapacityMigrationTests(unittest.TestCase):
    def test_migration_adds_capacity_table_and_preserves_runs_and_leases(self):
        import sqlite3
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "m.db")
            led = Ledger(path)
            led.upsert_item("a", 1, state="working")
            run_id = led.create_run(project="a", number=1, role="build", platform="claude",
                                    epoch=1, status="running")
            led.claim("a", 1, f"run:{run_id}", "auto", 30, platform="claude", run_id=run_id)
            led.close()
            con = sqlite3.connect(path)          # an install from before mahler#734
            con.execute("DROP TABLE capacity_intervals")
            con.commit()
            con.close()
            led = Ledger(path)
            self.addCleanup(led.close)
            self.assertEqual(led.capacity_intervals(), [])
            self.assertEqual(led.q1("SELECT platform FROM runs WHERE id=?", (run_id,))["platform"],
                             "claude")
            self.assertEqual(led.lease("a", 1)["run_id"], run_id)
            led.capacity_record({("a", 2, "build"): {"signature": "s", "blockers": []}})
            self.assertEqual(len(led.capacity_intervals()), 1)

    def test_compact_capacity_intervals_coalescing_and_field_preservation(self):
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        t0 = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
        sig1 = "sig1"
        sig2 = "sig2"

        # Row 1: gap closed at 0s
        led.con.execute(
            "INSERT INTO capacity_intervals (project, number, role, first_seen, last_seen, open, end_reason, signature)"
            " VALUES ('p', 1, 'build', ?, ?, 0, 'gap', ?)",
            (iso(t0), iso(t0), sig1)
        )
        # Row 2: gap closed 200s later (gap = 200s <= 900s)
        led.con.execute(
            "INSERT INTO capacity_intervals (project, number, role, first_seen, last_seen, open, end_reason, signature)"
            " VALUES ('p', 1, 'build', ?, ?, 0, 'gap', ?)",
            (iso(t0 + timedelta(seconds=200)), iso(t0 + timedelta(seconds=200)), sig1)
        )
        # Row 3: launched 200s later (gap = 200s <= 900s)
        led.con.execute(
            "INSERT INTO capacity_intervals (project, number, role, first_seen, last_seen, open, end_reason, signature, launch_run_id, launched_platform)"
            " VALUES ('p', 1, 'build', ?, ?, 0, 'launched', ?, 42, 'agy-gemini')",
            (iso(t0 + timedelta(seconds=400)), iso(t0 + timedelta(seconds=500)), sig1)
        )
        # Row 4: different signature (kept separate)
        led.con.execute(
            "INSERT INTO capacity_intervals (project, number, role, first_seen, last_seen, open, end_reason, signature)"
            " VALUES ('p', 1, 'build', ?, ?, 0, 'gap', ?)",
            (iso(t0 + timedelta(seconds=600)), iso(t0 + timedelta(seconds=600)), sig2)
        )
        # Row 5: same signature but huge gap > 900s (kept separate)
        led.con.execute(
            "INSERT INTO capacity_intervals (project, number, role, first_seen, last_seen, open, end_reason, signature)"
            " VALUES ('p', 1, 'build', ?, ?, 1, NULL, ?)",
            (iso(t0 + timedelta(seconds=2000)), iso(t0 + timedelta(seconds=2100)), sig2)
        )

        removed = led.compact_capacity_intervals(max_gap_seconds=900)
        self.assertEqual(removed, 2)  # intermediate rows 2 and 3 merged into 1

        rows = [dict(r) for r in led.q("SELECT * FROM capacity_intervals ORDER BY id")]
        self.assertEqual(len(rows), 3)

        # Head row absorbed the span and terminal status of row 3
        head = rows[0]
        self.assertEqual(head["project"], "p")
        self.assertEqual(head["number"], 1)
        self.assertEqual(head["role"], "build")
        self.assertEqual(head["first_seen"], iso(t0))
        self.assertEqual(head["last_seen"], iso(t0 + timedelta(seconds=500)))
        self.assertEqual(head["open"], 0)
        self.assertEqual(head["end_reason"], "launched")
        self.assertEqual(head["launch_run_id"], 42)
        self.assertEqual(head["launched_platform"], "agy-gemini")
        self.assertEqual(head["signature"], sig1)

        # Row with different signature preserved
        self.assertEqual(rows[1]["signature"], sig2)
        self.assertEqual(rows[1]["first_seen"], iso(t0 + timedelta(seconds=600)))

        # Row with large gap preserved
        self.assertEqual(rows[2]["first_seen"], iso(t0 + timedelta(seconds=2000)))
        self.assertEqual(rows[2]["open"], 1)

    def test_compaction_migration_in_init_is_idempotent_and_kv_guarded(self):
        import sqlite3
        import tempfile
        t0 = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
        sig = "sig_migration"

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "migrate.db")
            # Create a DB as if from older version with uncompacted rows and no kv guard
            con = sqlite3.connect(path)
            from mahler.ledger import SCHEMA
            con.executescript(SCHEMA)
            con.execute(
                "INSERT INTO capacity_intervals (project, number, role, first_seen, last_seen, open, end_reason, signature)"
                " VALUES ('p', 1, 'build', ?, ?, 0, 'gap', ?)",
                (iso(t0), iso(t0), sig)
            )
            con.execute(
                "INSERT INTO capacity_intervals (project, number, role, first_seen, last_seen, open, end_reason, signature)"
                " VALUES ('p', 1, 'build', ?, ?, 0, 'gap', ?)",
                (iso(t0 + timedelta(seconds=200)), iso(t0 + timedelta(seconds=200)), sig)
            )
            con.commit()
            con.close()

            # First open: migration should execute compaction and set kv key
            led = Ledger(path)
            self.assertEqual(led.get_kv("capacity_intervals:compacted"), "1")
            rows = [dict(r) for r in led.q("SELECT * FROM capacity_intervals WHERE signature=?", (sig,))]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["first_seen"], iso(t0))
            self.assertEqual(rows[0]["last_seen"], iso(t0 + timedelta(seconds=200)))
            led.close()

            # Insert another pair of gap rows directly (simulating future rows)
            con = sqlite3.connect(path)
            con.execute(
                "INSERT INTO capacity_intervals (project, number, role, first_seen, last_seen, open, end_reason, signature)"
                " VALUES ('p', 2, 'build', ?, ?, 0, 'gap', ?)",
                (iso(t0), iso(t0), sig)
            )
            con.execute(
                "INSERT INTO capacity_intervals (project, number, role, first_seen, last_seen, open, end_reason, signature)"
                " VALUES ('p', 2, 'build', ?, ?, 0, 'gap', ?)",
                (iso(t0 + timedelta(seconds=200)), iso(t0 + timedelta(seconds=200)), sig)
            )
            con.commit()
            con.close()

            # Second open: migration is one-time, guarded by kv, so it should NOT run again automatically on startup
            led2 = Ledger(path)
            p2_rows = [dict(r) for r in led2.q("SELECT * FROM capacity_intervals WHERE number=2")]
            self.assertEqual(len(p2_rows), 2)
            led2.close()


class CreditReservationTests(unittest.TestCase):
    """Transactional reservations for the Team-plan API credits gateway
    (DESIGN D41, mahler#903): the part the independent review flagged as
    unproven — concurrency, crash/retry accounting and confirmed-grant
    rollover."""

    def setUp(self):
        self.clock = Clock()
        self.led = Ledger(":memory:", clock=self.clock)
        self.addCleanup(self.led.close)

    def test_grant_expiry_is_checked_after_transaction_lock(self):
        from contextlib import contextmanager
        from unittest.mock import patch

        end = self.clock() + timedelta(seconds=1)
        original_tx = self.led._tx

        @contextmanager
        def delayed_tx():
            with original_tx():
                self.clock.advance(seconds=1)
                yield

        with patch.object(self.led, "_tx", delayed_tx):
            rid, info = self.led.reserve_credit(
                "g", "grant-a", "late", 2.0, 20.0, expires_at=end)
        self.assertIsNone(rid)
        self.assertTrue(info["expired"])
        self.assertEqual(self.led.q("SELECT * FROM credit_reservations"), [])

    def test_reservation_before_expiry_can_settle_after_expiry(self):
        end = self.clock() + timedelta(seconds=1)
        rid, _ = self.led.reserve_credit(
            "g", "grant-a", "in-time", 2.0, 20.0, expires_at=end)
        self.assertIsNotNone(rid)
        self.clock.advance(seconds=2)
        row = self.led.settle_credit("g", "grant-a", "in-time", 1.0)
        self.assertEqual(row["status"], "settled")
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 1.0)

    def test_credit_exposure_sums_without_float_drift(self):
        # 0.01 as a binary float first drifts at the 6th addition; 200 keeps
        # the plain-float sum (2.0000000000000013) distinguishable from 2.0.
        for i in range(200):
            rid, _ = self.led.reserve_credit("g", "grant-a", f"k{i}", 0.01, 200.0)
            self.assertIsNotNone(rid)
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 2.0)

    def test_reserve_settle_release_round_trip(self):
        rid, info = self.led.reserve_credit("g", "grant-a", "attempt-1", 2.0, 20.0, run_id=7)
        self.assertIsNotNone(rid)
        self.assertEqual(info, {})
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 2.0)
        row = self.led.settle_credit("g", "grant-a", "attempt-1", 1.25)
        self.assertEqual(row["status"], "settled")
        self.assertEqual(row["settled_usd"], 1.25)
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 1.25)

    def test_release_frees_the_reservation(self):
        self.led.reserve_credit("g", "grant-a", "attempt-1", 5.0, 20.0)
        self.led.release_credit("g", "grant-a", "attempt-1", note="pre-dispatch failure")
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 0.0)
        row = self.led.q1("SELECT * FROM credit_reservations WHERE attempt_key='attempt-1'")
        self.assertEqual(row["status"], "released")
        self.assertEqual(row["note"], "pre-dispatch failure")

    def test_ceiling_refuses_a_reservation_that_would_exceed_it(self):
        self.led.reserve_credit("g", "grant-a", "attempt-1", 15.0, 20.0)
        rid, info = self.led.reserve_credit("g", "grant-a", "attempt-2", 6.0, 20.0)
        self.assertIsNone(rid)
        self.assertEqual(info["remaining_usd"], 5.0)
        # exactly at the ceiling still clears
        rid2, info2 = self.led.reserve_credit("g", "grant-a", "attempt-3", 5.0, 20.0)
        self.assertIsNotNone(rid2)
        self.assertEqual(info2, {})

    def test_retry_gets_its_own_reservation(self):
        """Each HTTP attempt reserves separately — a retry is not the same
        attempt_key, so both count against the ceiling (D41 step 2/4)."""
        self.led.reserve_credit("g", "grant-a", "attempt-1", 4.0, 20.0)
        rid, info = self.led.reserve_credit("g", "grant-a", "attempt-1-retry", 4.0, 20.0)
        self.assertIsNotNone(rid)
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 8.0)

    def test_duplicate_reserve_is_idempotent_not_double_counted(self):
        rid1, _ = self.led.reserve_credit("g", "grant-a", "attempt-1", 4.0, 20.0, run_id=1)
        rid2, info2 = self.led.reserve_credit("g", "grant-a", "attempt-1", 4.0, 20.0, run_id=1)
        self.assertEqual(rid1, rid2)
        self.assertTrue(info2["existing"])
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 4.0)

    def test_duplicate_settlement_is_idempotent(self):
        self.led.reserve_credit("g", "grant-a", "attempt-1", 4.0, 20.0)
        first = self.led.settle_credit("g", "grant-a", "attempt-1", 2.0)
        second = self.led.settle_credit("g", "grant-a", "attempt-1", 9.0)   # must not reopen/overwrite
        self.assertEqual(first["settled_usd"], 2.0)
        self.assertEqual(second["settled_usd"], 2.0)
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 2.0)

    def test_duplicate_release_is_idempotent(self):
        self.led.reserve_credit("g", "grant-a", "attempt-1", 4.0, 20.0)
        self.led.release_credit("g", "grant-a", "attempt-1")
        row = self.led.release_credit("g", "grant-a", "attempt-1", note="second call")
        self.assertEqual(row["status"], "released")
        self.assertIsNone(row["note"])    # the second call never touched the already-resolved row

    def test_release_or_settle_on_an_unknown_attempt_is_a_safe_no_op(self):
        self.assertIsNone(self.led.release_credit("g", "grant-a", "never-reserved"))
        self.assertIsNone(self.led.settle_credit("g", "grant-a", "never-reserved", 1.0))
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 0.0)

    def test_pre_dispatch_failure_releases_without_settling(self):
        rid, _ = self.led.reserve_credit("g", "grant-a", "attempt-1", 3.0, 20.0)
        self.assertIsNotNone(rid)
        self.led.release_credit("g", "grant-a", "attempt-1", note="HTTP 529 overloaded")
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 0.0)
        # headroom is available again for the next attempt
        rid2, info2 = self.led.reserve_credit("g", "grant-a", "attempt-2", 20.0, 20.0)
        self.assertIsNotNone(rid2)

    def test_ambiguous_dispatch_and_crash_retain_exposure(self):
        """A reservation nothing ever resolves (a crash, a dropped stream
        with no final usage event) stays 'reserved' and keeps counting —
        never silently forgotten (D41 step 4)."""
        self.led.reserve_credit("g", "grant-a", "attempt-1", 4.0, 20.0)
        # ... the run crashes; nothing settles or releases attempt-1 ...
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 4.0)
        unresolved = self.led.unresolved_credit_reservations("g")
        self.assertEqual([r["attempt_key"] for r in unresolved], ["attempt-1"])

    def test_missing_usage_report_is_distinct_from_a_known_zero_cost(self):
        self.led.reserve_credit("g", "grant-a", "attempt-1", 4.0, 20.0)
        self.led.reserve_credit("g", "grant-a", "attempt-2", 4.0, 20.0)
        self.led.settle_credit("g", "grant-a", "attempt-2", 0.0)   # usage arrived, cost zero
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 4.0 + 0.0)
        self.assertEqual(len(self.led.unresolved_credit_reservations("g")), 1)

    def test_confirmed_grant_rollover_does_not_erase_unresolved_old_charges(self):
        """A new grant starting does not erase an old grant's unresolved
        reservation — it stays visible, scoped to its own grant_id."""
        self.led.reserve_credit("g", "grant-a", "attempt-1", 4.0, 20.0)   # never resolved
        self.led.reserve_credit("g", "grant-b", "attempt-1", 6.0, 20.0)
        self.led.settle_credit("g", "grant-b", "attempt-1", 5.0)
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 4.0)
        self.assertEqual(self.led.credit_exposure("g", "grant-b"), 5.0)
        others = self.led.unresolved_credit_reservations("g", exclude_grant_id="grant-b")
        self.assertEqual([r["grant_id"] for r in others], ["grant-a"])
        self.assertEqual(self.led.unresolved_credit_reservations("g", exclude_grant_id="grant-a"), [])

    def test_late_settlement_resolves_against_its_own_grant_after_the_boundary(self):
        """A reservation made near the end of grant A settles against grant
        A's own bucket even after grant B has already started — the attempt
        was made under A, and an attempt_key + grant_id pair is immutable."""
        self.led.reserve_credit("g", "grant-a", "attempt-last", 3.0, 20.0)
        self.clock.advance(days=40)                 # grant A has long since expired
        self.led.reserve_credit("g", "grant-b", "attempt-1", 1.0, 20.0)
        self.led.settle_credit("g", "grant-a", "attempt-last", 2.5)   # arrives late
        self.assertEqual(self.led.credit_exposure("g", "grant-a"), 2.5)
        self.assertEqual(self.led.credit_exposure("g", "grant-b"), 1.0)

    def test_two_concurrent_connections_race_for_the_last_of_the_budget(self):
        """Two separate connections to the same database both try to spend
        the last of the ceiling. Exactly one must win: the IMMEDIATE
        transaction in reserve_credit serializes them (D6's lease pattern,
        applied to money), so the loser sees the winner's committed state
        before deciding, not a stale snapshot."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "credits.db")
            a = Ledger(path, clock=self.clock, thread_safe=True)
            b = Ledger(path, clock=self.clock, thread_safe=True)
            try:
                results = []

                def attempt(led, key):
                    results.append(led.reserve_credit("g", "grant-a", key, 6.0, 10.0))

                t1 = threading.Thread(target=attempt, args=(a, "attempt-1"))
                t2 = threading.Thread(target=attempt, args=(b, "attempt-2"))
                t1.start(); t2.start()
                t1.join(); t2.join()
                winners = [rid for rid, info in results if rid is not None]
                losers = [info for rid, info in results if rid is None]
                self.assertEqual(len(winners), 1)
                self.assertEqual(len(losers), 1)
                self.assertEqual(losers[0]["remaining_usd"], 4.0)
                self.assertEqual(a.credit_exposure("g", "grant-a"), 6.0)
            finally:
                a.close()
                b.close()

    def test_exposure_ignores_other_groups_and_grants(self):
        self.led.reserve_credit("g1", "grant-a", "k1", 3.0, 20.0)
        self.led.reserve_credit("g2", "grant-a", "k1", 9.0, 20.0)
        self.led.reserve_credit("g1", "grant-b", "k1", 9.0, 20.0)
        self.assertEqual(self.led.credit_exposure("g1", "grant-a"), 3.0)


class DiscussionLedgerTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.led = Ledger(':memory:', clock=self.clock)
        self.addCleanup(self.led.close)
        self.binding = dict(project='p', repo='owner/repo', account='personal', engine='claude')
        self.sid = self.led.create_chat_session(**self.binding)['id']

    def submit(self, request='one', text='Hello', **kw):
        return self.led.submit_chat_turn(self.sid, request, text, **{**self.binding, **kw})

    def test_duplicate_order_completion_and_no_build_state(self):
        first = self.submit()
        self.assertEqual(dict(first), dict(self.submit()))
        with self.assertRaisesRegex(ValueError, 'different content'):
            self.submit(text='Changed')
        with self.assertRaisesRegex(ValueError, 'active'):
            self.submit('two')
        token = self.led.claim_chat_turn(first['id'])
        self.assertIsNone(self.led.claim_chat_turn(first['id']))
        with self.assertRaisesRegex(ValueError, 'fenced'):
            self.led.complete_chat_turn(first['id'], 'wrong', assistant_text='bad')
        self.led.complete_chat_turn(first['id'], token, assistant_text='Done', engine_session_id='engine-id')
        with self.assertRaisesRegex(ValueError, 'fenced'):
            self.led.complete_chat_turn(first['id'], token, assistant_text='late')
        second = self.submit('two')
        self.assertEqual([r['ordinal'] for r in self.led.chat_turns(self.sid)], [1, 2])
        self.assertGreater(second['id'], first['id'])
        self.assertEqual(json.loads(self.led.chat_turn(first['id'])['result'])['confirmed_issue_urls'], [])
        self.assertEqual(self.led.q('SELECT * FROM leases'), [])
        self.assertEqual(self.led.q('SELECT * FROM runs'), [])

    def test_bindings_and_limits(self):
        for field in self.binding:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'binding_mismatch'):
                self.submit(**{field: 'other'})
        for text in ('', ' \n', 'x' * 8001):
            with self.assertRaises(ValueError):
                self.submit(text=text)
        for n in range(100):
            row = self.submit(str(n), '😀' * 8000)
            token = self.led.claim_chat_turn(row['id'])
            self.led.complete_chat_turn(row['id'], token, assistant_text='OK')
        self.assertEqual(self.submit('99', '😀' * 8000)['ordinal'], 100)
        with self.assertRaisesRegex(ValueError, 'session_limit'):
            self.submit('101')

    def test_recovery_heartbeat_deadline_and_explicit_retry(self):
        first = self.submit()
        token = self.led.claim_chat_turn(first['id'])
        self.clock.advance(seconds=25)
        self.led.heartbeat_chat_turn(first['id'], token)
        self.clock.advance(seconds=25)
        self.assertEqual(self.led.recover_chat_turns(), [])
        self.clock.advance(seconds=6)
        self.assertEqual(self.led.recover_chat_turns(), [first['id']])
        self.assertEqual(json.loads(self.led.chat_turn(first['id'])['result'])['error']['code'], 'worker_lost')
        with self.assertRaisesRegex(ValueError, 'fenced'):
            self.led.heartbeat_chat_turn(first['id'], token)
        row = self.submit('retry', retry_of=first['id'])
        self.assertEqual(row['retry_of'], first['id'])
        self.clock.advance(seconds=120)
        self.assertIsNone(self.led.claim_chat_turn(row['id']))
        self.assertEqual(self.led.recover_chat_turns(), [row['id']])
        self.assertEqual(json.loads(self.led.chat_turn(row['id'])['result'])['error']['code'], 'timeout')
        self.assertEqual(self.led.recover_chat_turns(), [])
        other = self.led.create_chat_session(**self.binding)['id']
        with self.assertRaisesRegex(ValueError, 'failed turn'):
            self.led.submit_chat_turn(other, 'a', 'retry', retry_of=first['id'], **self.binding)

    def test_mutations_survive_retry_and_confirmed_receipts_only(self):
        first = self.submit()
        token = self.led.claim_chat_turn(first['id'])
        row, fresh = self.led.begin_chat_mutation(first['id'], token, 'create-1', 'add_item', {'title': 'A'})
        self.assertTrue(fresh)
        self.assertEqual(self.led.chat_receipts(first['id']), [])
        with self.assertRaisesRegex(ValueError, 'different content'):
            self.led.begin_chat_mutation(first['id'], token, 'create-1', 'add_item', {'title': 'B'})
        with self.assertRaises(ValueError):
            self.led.confirm_chat_mutation(self.sid, 'create-1', 'https://github.com/other/repo/issues/1')
        self.led.confirm_chat_mutation(self.sid, 'create-1', 'https://github.com/owner/repo/issues/1')
        self.led.complete_chat_turn(first['id'], token, assistant_text='Partial',
                                   error={'code': 'engine_error', 'message': 'Failed', 'retryable': True})
        self.assertEqual(json.loads(self.led.chat_turn(first['id'])['result'])['confirmed_issue_urls'],
                         ['https://github.com/owner/repo/issues/1'])
        second = self.submit('retry', retry_of=first['id'])
        token = self.led.claim_chat_turn(second['id'])
        again, fresh = self.led.begin_chat_mutation(second['id'], token, 'create-1', 'add_item', {'title': 'A'})
        self.assertFalse(fresh)
        self.assertEqual(again['marker'], row['marker'])
        self.assertEqual(self.led.chat_receipts(second['id']), ['https://github.com/owner/repo/issues/1'])

    def test_old_schema_migration_preserves_leases_runs_and_two_connection_claim(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'ledger.db')
            # Build the pre-discussion schema, with live execution state.
            old_schema = SCHEMA[SCHEMA.index('CREATE TABLE IF NOT EXISTS items'):]
            con = sqlite3.connect(path)
            con.executescript(old_schema)
            con.execute("INSERT INTO leases (project,number,holder,kind,epoch,acquired_at,heartbeat_at,expires_at) "
                        "VALUES ('p',1,'agent','auto',7,'a','b','c')")
            con.execute("INSERT INTO runs (project,number,role,platform,epoch,status,started_at) "
                        "VALUES ('p',1,'build','test',7,'running','a')")
            con.commit()
            con.close()
            with_ledger = Ledger(path, clock=self.clock)
            try:
                self.assertEqual(with_ledger.lease('p', 1, live_only=False)['epoch'], 7)
                self.assertEqual(with_ledger.q1('SELECT * FROM runs')['status'], 'running')
                sid = with_ledger.create_chat_session(**self.binding)['id']
                row = with_ledger.submit_chat_turn(sid, 'one', 'Hello', **self.binding)
                barrier = threading.Barrier(2)
                tokens, errors = [], []
                def claim():
                    led = Ledger(path, clock=self.clock)
                    try:
                        barrier.wait(timeout=5)
                        tokens.append(led.claim_chat_turn(row['id']))
                    except Exception as exc:
                        errors.append(exc)
                    finally:
                        led.close()
                threads = [threading.Thread(target=claim) for _ in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=10)
                self.assertFalse(errors)
                self.assertEqual(sum(token is not None for token in tokens), 1)
                self.assertEqual(len(tokens), 2)
            finally:
                with_ledger.close()


class LessonUsageTests(unittest.TestCase):
    def setUp(self):
        self.t = datetime(2026, 10, 1, tzinfo=timezone.utc)
        self.led = Ledger(":memory:", clock=lambda: self.t)
        self.addCleanup(self.led.close)
        self.safe = [{"name": "lesson-a", "hash": "h1"}, {"name": "lesson-b", "hash": "h2"}]

    def test_two_lessons_idempotent_and_later_run_increments(self):
        self.led.record_lesson_exposure("p", "acct", 1, self.safe)
        done, ign = self.led.record_lesson_citations(
            "p", "acct", 1, ["lesson-a", "lesson-b", "lesson-a", "lesson-x", "../bad"])
        self.assertEqual((done, ign), (["lesson-a", "lesson-b"], 2))
        self.led.record_lesson_citations("p", "acct", 1, ["lesson-a", "lesson-b"])
        rows = self.led.con.execute(
            "SELECT * FROM lesson_usage WHERE kind='cited'").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["recorded_at"] for r in rows}, {iso(self.t)})
        self.t += timedelta(days=3)
        self.led.record_lesson_exposure("p", "acct", 2, self.safe)
        self.led.record_lesson_citations("p", "acct", 2, ["lesson-a"])
        self.assertEqual(self.led.lesson_usage_stats("p", "acct"), {
            "lesson-a": {"count": 2, "last_used": iso(self.t)},
            "lesson-b": {"count": 1, "last_used": iso(self.t - timedelta(days=3))}})

    def test_other_project_or_account_sees_nothing(self):
        self.led.record_lesson_exposure("p", "acct", 1, self.safe)
        self.led.record_lesson_citations("p", "acct", 1, ["lesson-a"])
        self.assertEqual(self.led.lesson_usage_stats("q", "acct"), {})
        self.assertEqual(self.led.lesson_usage_stats("p", "other"), {})
        done, ign = self.led.record_lesson_citations("q", "acct", 1, ["lesson-a"])
        self.assertEqual((done, ign), ([], 1))
        self.assertEqual(self.led.lesson_usage_stats("q", "acct"), {})


class BacklogSnapshotTests(unittest.TestCase):
    """Net backlog snapshots (mahler#1104): throttle, prune, window differencing."""

    def setUp(self):
        self.t0 = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
        self.led = Ledger(":memory:", clock=lambda: self.t0)
        self.addCleanup(self.led.close)

    def rows(self, project="p"):
        return [(r["at"], r["open_count"]) for r in self.led.q(
            "SELECT at, open_count FROM backlog_snapshots WHERE project=? ORDER BY at",
            (project,))]

    def test_throttles_to_one_row_per_hour(self):
        self.assertTrue(self.led.record_backlog("p", 5, at=self.t0))
        self.assertFalse(self.led.record_backlog("p", 6, at=self.t0 + timedelta(minutes=59)))
        self.assertEqual(self.rows(), [(iso(self.t0), 5)])
        self.assertTrue(self.led.record_backlog("p", 7, at=self.t0 + timedelta(hours=1)))
        self.assertTrue(self.led.record_backlog("q", 1, at=self.t0 + timedelta(minutes=5)))
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.led.last_backlog("p")["open_count"], 7)
        self.assertIsNone(self.led.last_backlog("none"))

    def test_prunes_rows_older_than_35_days(self):
        self.led.record_backlog("p", 1, at=self.t0 - timedelta(days=36))
        self.led.record_backlog("p", 2, at=self.t0 - timedelta(days=34))
        self.led.record_backlog("q", 9, at=self.t0 - timedelta(days=40))
        self.led.record_backlog("p", 3, at=self.t0)
        self.assertEqual([c for _, c in self.rows()], [2, 3])
        self.assertEqual([c for _, c in self.rows("q")], [9])   # other projects untouched

    def test_exact_net_with_31_days_of_history(self):
        for days_ago, count in ((31, 50), (30, 40), (8, 30), (7, 33), (2, 20),
                                (1, 25), (0.5, 22)):
            self.led.record_backlog("p", count, at=self.t0 - timedelta(days=days_ago))
        self.led.record_backlog("p", 28, at=self.t0)
        net = self.led.backlog_net("p")
        self.assertEqual({k: (v["net"], v["full"]) for k, v in net.items()},
                         {"24h": (3, True), "7d": (-5, True), "30d": (-12, True)})
        self.assertEqual(net["30d"]["covered"], timedelta(days=30))

    def test_short_history_is_not_full(self):
        self.led.record_backlog("p", 10, at=self.t0 - timedelta(days=9))
        self.led.record_backlog("p", 6, at=self.t0)
        net = self.led.backlog_net("p")
        self.assertEqual(net["24h"], {"net": -4, "covered": timedelta(days=9), "full": True})
        self.assertTrue(net["7d"]["full"])
        self.assertEqual(net["30d"], {"net": -4, "covered": timedelta(days=9), "full": False})

    def test_fewer_than_two_rows_is_none(self):
        self.assertIsNone(self.led.backlog_net("p"))
        self.led.record_backlog("p", 3, at=self.t0)
        self.assertIsNone(self.led.backlog_net("p"))

    def test_backlog_series_is_oldest_first_and_filters_since(self):
        earlier = self.t0 - timedelta(days=2)
        later = self.t0 - timedelta(days=1)
        newest = self.t0
        for at, count in ((earlier, 10), (later, 8), (newest, 6)):
            self.led.record_backlog("p", count, at=at)
        self.led.record_backlog("other", 99, at=earlier)

        self.assertEqual(self.led.backlog_series("p"), [
            {"at": iso(earlier), "count": 10},
            {"at": iso(later), "count": 8},
            {"at": iso(newest), "count": 6},
        ])
        self.assertEqual(self.led.backlog_series("p", since=iso(later)), [
            {"at": iso(later), "count": 8},
            {"at": iso(newest), "count": 6},
        ])
        self.assertEqual(self.led.backlog_series("missing"), [])


class TrelloIdentityTests(unittest.TestCase):
    def test_migration_reopen_and_first_mapping_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'legacy.db')
            with closing(sqlite3.connect(path)) as con:
                con.executescript(SCHEMA)
                con.execute('DROP TABLE IF EXISTS trello_cards')
                con.execute("INSERT INTO items(project,number,manual_steps) VALUES ('p',1,'[]')")
                con.commit()
            with closing(Ledger(path)) as led:
                self.assertIsNone(led.trello_card('p', 1))
                self.assertEqual(led.remember_trello_card('p', 1, 'card1'), 'card1')
                self.assertEqual(led.remember_trello_card('p', 1, 'card2'), 'card1')
                self.assertEqual(led.remember_trello_card('p', 2, 'card2'), 'card2')
                self.assertEqual(led.remember_trello_card('other', 1, 'card3'), 'card3')
            with closing(Ledger(path)) as led:
                self.assertEqual(led.trello_card('p', 1), 'card1')
                self.assertEqual(led.q1("SELECT manual_steps FROM items WHERE project='p'")[0], '[]')

    def test_concurrent_connections_return_same_identity(self):
        from concurrent.futures import ThreadPoolExecutor
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'db')
            with closing(Ledger(path)):
                pass
            barrier = threading.Barrier(4)
            def attempt(i):
                with closing(Ledger(path)) as led:
                    barrier.wait(timeout=10)
                    return led.remember_trello_card('p', 1, 'card' + str(i))
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(attempt, range(4)))
            self.assertEqual(len(set(results)), 1)
            with closing(Ledger(path)) as led:
                self.assertEqual(led.trello_card('p', 1), results[0])


class TransientGateRejectionTests(unittest.TestCase):
    def test_only_plain_tests_failed_gate_rejection_is_transient(self):
        from mahler.ledger import is_self_update_blocker
        row = lambda code, summary="": {"failure_code": code, "summary": summary}
        self.assertFalse(is_self_update_blocker(row(
            "self_update_gate_rejected", "x rejected candidate abc (tests_failed))")))
        for code, summary in (("self_update_gate_rejected", "x (tests_failed_restore_failed))"),
                              ("self_update_bad_sha", ""), ("self_update_launch_breaker", ""),
                              ("self_update_ci_failed", "")):
            with self.subTest(code=code):
                self.assertTrue(is_self_update_blocker(row(code, summary)), "must stay a blocker")
