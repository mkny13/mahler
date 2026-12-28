"""Handoff board reconciliation against a fake Trello client (mahler#1878)."""
import copy
import datetime
import json
import unittest
from unittest.mock import patch

import tests
from mahler import board_events, config, handoff, redact, scheduler, trello
from mahler.gh import GHError
from mahler.ledger import Ledger, iso, utcnow

LISTS = {"In flight": "l1", "Stuck": "l2", "Your move": "l3", "Done": "l4"}
MARK = "Mahler issue: https://github.com/x/y/issues/"


class Fake:
    lists = LISTS

    def __init__(self):
        self.cards, self.calls, self.fail = {}, [], False
        self.checklists, self.made = {}, 0
        self.archive_fail = None
        self.archive_errors = {}
        self.resolve_error = None

    def _go(self, what):
        self.calls.append(what)
        if self.fail:
            raise trello.TrelloError("Trello transport failed or timed out")

    def resolve(self):
        self._go("resolve")
        if self.resolve_error is not None:
            raise self.resolve_error

    def create_card(self, list_name, name, desc=""):
        self._go("create")
        cid = f"c{len(self.cards) + 1}"
        self.cards[cid] = {"id": cid, "idList": LISTS[list_name], "name": name, "desc": desc}
        return self.cards[cid]

    def get_card(self, cid):
        self._go("get")
        return dict(self.cards[cid])

    def update_card(self, cid, name=None, desc=None):
        self._go("update")
        self.cards[cid].update(name=name, desc=desc)

    def move_card(self, cid, list_name):
        self._go("move")
        self.cards[cid]["idList"] = LISTS[list_name]

    def list_cards(self, list_name):
        self._go("list")
        return [c for c in self.cards.values()
                if c["idList"] == LISTS[list_name] and not c.get("closed")]

    def archive_card(self, cid):
        self._go("archive")
        if cid in self.archive_errors:
            raise trello.TrelloError(self.archive_errors[cid])
        if self.archive_fail and cid == self.archive_fail:
            self.archive_fail = None
            raise trello.TrelloError("Trello transport failed or timed out")
        self.cards[cid]["closed"] = True

    def get_checklists(self, cid):
        self._go("checklists")
        return [{"id": k, "name": v["name"],
                 "checkItems": [{"name": i, "state": "complete" if i in v.get("ticked", ())
                                 else "incomplete"} for i in v["items"]]}
                for k, v in self.checklists.items() if v["card"] == cid]

    def tick_items(self, cid, names):
        """The owner ticks checklist items on the card."""
        for v in self.checklists.values():
            if v["card"] == cid:
                v.setdefault("ticked", set()).update(names)

    def create_checklist(self, cid, name):
        self._go("mkchecklist")
        self.made += 1
        k = f"k{self.made}"
        self.checklists[k] = {"card": cid, "name": name, "items": []}
        return {"id": k}

    def add_check_item(self, cid, k, name, checked=False):
        self._go("mkitem")
        self.checklists[k]["items"].append(name)
        if checked:
            self.checklists[k].setdefault("ticked", set()).add(name)

    def delete_checklist(self, cid, k):
        self._go("rmchecklist")
        del self.checklists[k]


class Base(unittest.TestCase):
    def setUp(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["x"] = {"repo": "x/y", "path": "/unused"}
        cfg["trello"] = {"board_id": "b", "key": "synthetic-key", "token": "synthetic-token", "lists": dict(LISTS)}
        reg = patch.object(redact, "_REGISTERED", set())
        reg.start()
        self.addCleanup(reg.stop)
        self.now = None
        self.led = Ledger(":memory:", clock=lambda: self.now or utcnow())
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(cfg, self.led)
        self.ctx.trello_client = self.fake = Fake()
        self.projects = [{"name": "x"}]
        self.pings = []
        p = patch("mahler.notify.send", lambda cfg, title, *a, **k: self.pings.append(title) or True)
        p.start()
        self.addCleanup(p.stop)

    def item(self, n, state="ready", **kw):
        self.led.upsert_item("x", n, state=state, title=f"T{n}", **kw)

    def tick(self):
        handoff.reconcile(self.ctx, self.projects)

    def card(self, n=1):
        return self.fake.cards[self.led.trello_card("x", n)]

    def listname(self, n=1):
        return {v: k for k, v in LISTS.items()}[self.card(n)["idList"]]


class Roots(Base):
    def test_real_client_records_intent_durably_even_when_create_fails(self):
        self.item(1)
        self.ctx.trello_client = None
        real_client = trello.Client
        for fail in (False, True):
            with self.subTest(fail=fail):
                recorded = []
                def request(client, method, path, data=None):
                    if method == "POST":
                        row = self.led.q1("SELECT * FROM trello_writes ORDER BY id DESC LIMIT 1")
                        recorded.append(dict(row))
                        if fail:
                            raise trello.TrelloError("Trello transport failed or timed out")
                        return {"id": "c1"}
                    return []
                with patch("mahler.trello.Client", side_effect=lambda policy, **kw: real_client(policy, **kw)), \
                        patch.object(real_client, "resolve"), \
                        patch.object(real_client, "_request", request), \
                        patch.object(handoff, "archive_done"):
                    handoff.reconcile(self.ctx, self.projects)
                self.assertEqual(self.led.q1("SELECT count(*) FROM trello_writes")[0], 1 if not fail else 2)
                self.assertEqual(len(recorded), 1)
                self.assertEqual(recorded[0]["kind"], "createCard")
                self.assertEqual(recorded[0]["target_list"], "l1")
                self.assertEqual(self.led.trello_card("x", 1), None if fail else "c1")
                self.led.con.execute("DELETE FROM trello_cards")

    def test_goal_plain_and_subissue_make_two_cards(self):
        self.item(1, "parent", labels='["type:goal"]')
        for n in range(2, 9):
            self.item(n, "shipped" if n < 6 else "ready", parent=1)
        self.item(9, "inbox")
        self.item(10, "ready", parent=99)       # standalone sub-issue
        for _ in range(3):
            self.tick()
        self.assertEqual(len(self.fake.cards), 2)
        self.assertEqual(self.fake.calls.count("create"), 2)
        self.assertIn("Progress: 4/7", self.card(1)["desc"])
        self.assertIn(MARK + "1", self.card(1)["desc"])
        self.assertIsNone(self.led.trello_card("x", 10))

    def test_restart_reuses_mapping_and_lost_create_adopts_marked_card(self):
        self.item(1)
        self.led.set_kv("handoff_create:x#1", "t")       # POST succeeded, response lost
        self.fake.create_card("In flight", "T1", MARK + "1")
        self.tick()
        self.assertEqual(len(self.fake.cards), 1)
        self.assertEqual(self.led.trello_card("x", 1), "c1")

    def test_unmarked_foreign_card_never_adopted_or_edited(self):
        self.item(1)
        self.led.set_kv("handoff_create:x#1", "t")
        self.fake.create_card("In flight", "Duet", "Source: x · added by Duet\nSource ID: 1")
        before = copy.deepcopy(self.fake.cards["c1"])
        self.tick()
        self.assertEqual(self.fake.cards["c1"], before)
        self.assertEqual(self.led.trello_card("x", 1), "c2")

    def test_state_mapping(self):
        cases = [("inbox", "In flight"), ("ready", "In flight"), ("working", "In flight"),
                 ("verifying", "In flight"), ("waiting", "In flight"),
                 ("needs_you", "Stuck"), ("failed", "Stuck"),
                 ("shipped", "Done"), ("done", "Done")]
        for i, (state, lst) in enumerate(cases, 1):
            self.item(i, state, manual_steps="None")
        self.item(20, "waiting")
        self.led.set_kv("wait:x#20", json.dumps({"cause": "review_nonconvergent"}))
        self.item(21, "shipped", manual_steps="1. Tap it")
        self.tick()
        for i, (state, lst) in enumerate(cases, 1):
            with self.subTest(state=state):
                self.assertEqual(self.listname(i), lst)
        self.assertEqual(self.listname(20), "Stuck")
        self.assertEqual(self.listname(21), "Your move")


class ParentedCards(Base):
    def parent(self):
        self.item(1, "parent", labels='["type:goal"]')

    def test_existing_card_moves_done_when_parent_is_linked_and_parent_tracks_child(self):
        self.item(2, "ready", manual_steps="None")
        self.tick()
        self.assertEqual(self.listname(2), "In flight")
        self.pings.clear()

        self.parent()
        self.item(2, "ready", parent=1, manual_steps="None")
        self.tick()

        self.assertEqual(self.listname(2), "Done")
        self.assertIn("Progress: 0/1", self.card(1)["desc"])
        self.assertEqual(self.pings, [])

    def test_existing_card_stays_done_when_parented_item_finishes(self):
        self.item(2, "ready", manual_steps="None")
        self.tick()
        self.parent()
        self.item(2, "ready", parent=1, manual_steps="None")
        self.tick()
        self.pings.clear()

        self.item(2, "shipped", parent=1, manual_steps="None")
        self.tick()

        self.assertEqual(self.listname(2), "Done")
        self.assertIn("Progress: 1/1", self.card(1)["desc"])
        self.assertEqual(self.pings, [])

    def test_parented_child_without_card_does_not_get_one(self):
        self.parent()
        self.item(2, "ready", parent=1)

        self.tick()

        self.assertIsNone(self.led.trello_card("x", 2))
        self.assertEqual(len(self.fake.cards), 1)

    def test_parented_card_clears_checklist_when_moved_from_your_move(self):
        self.item(2, "shipped", manual_steps="1. Deploy it")
        self.tick()
        self.assertEqual(self.listname(2), "Your move")
        self.assertEqual(len(self.fake.checklists), 1)
        self.pings.clear()

        self.parent()
        self.item(2, "shipped", parent=1, manual_steps="1. Deploy it")
        self.tick()

        self.assertEqual(self.listname(2), "Done")
        self.assertEqual(self.fake.checklists, {})
        self.assertEqual(self.pings, [])

    def test_new_owner_move_keeps_parented_card_in_its_list(self):
        self.item(2, "ready", manual_steps="None")
        self.tick()
        self.card(2)["idList"] = LISTS["Stuck"]
        self.parent()
        self.item(2, "ready", parent=1, manual_steps="None")

        self.tick()
        self.tick()

        self.assertEqual(self.listname(2), "Stuck")
        self.assertEqual(handoff._load(self.led, "x", 2).get("pin"), "Stuck")

    def test_previously_pinned_card_stays_where_owner_put_it(self):
        self.item(2, "ready", manual_steps="None")
        self.tick()
        self.card(2)["idList"] = LISTS["Stuck"]
        handoff._save(self.led, "x", 2, {"list": "Stuck", "pin": "Stuck"})
        self.parent()
        self.item(2, "ready", parent=1, manual_steps="None")

        self.tick()

        self.assertEqual(self.listname(2), "Stuck")


class Content(Base):
    def test_stuck_need_line_and_url(self):
        self.item(1, "needs_you", question="Pick a\n option?\n\nlong")
        self.tick()
        desc = self.card()["desc"]
        self.assertEqual(desc.splitlines()[0], "Needs you: Pick a option? long")
        self.assertIn(MARK + "1", desc)

    def test_combined_steps_checklist_once_and_replaced(self):
        self.item(1, "shipped", manual_steps="1. Root step")
        self.item(3, "shipped", parent=1, manual_steps="1. B1\n2. B2")
        self.item(2, "shipped", parent=1, manual_steps="1. A1")
        self.item(4, "shipped", parent=1, manual_steps="None")
        self.tick()
        self.tick()
        self.assertEqual(self.listname(), "Your move")
        (cl,) = self.fake.checklists.values()
        self.assertEqual((cl["name"], cl["items"]),
                         ("Your steps", ["#1: Root step", "#2: A1", "#3: B1", "#3: B2"]))
        self.assertEqual(self.fake.calls.count("mkchecklist"), 1)
        self.item(2, "shipped", parent=1, manual_steps="1. A1 changed")
        self.tick()
        (cl,) = self.fake.checklists.values()
        self.assertIn("#2: A1 changed", cl["items"])
        self.assertEqual(len(cl["items"]), 4)


class OwnerMoves(Base):
    def test_backward_move_becomes_needs_you_once_and_sticks(self):
        self.item(1, "shipped", manual_steps="1. Tap")
        self.tick()
        self.assertEqual(self.listname(), "Your move")
        self.card()["idList"] = LISTS["Stuck"]          # owner moves it back
        self.tick()
        self.assertEqual(self.led.item("x", 1)["state"], "needs_you")
        self.tick()
        self.assertEqual(self.led.item("x", 1)["state"], "needs_you")
        self.assertEqual(self.listname(), "Stuck")
        events = [e for e in self.led.q("SELECT * FROM events WHERE kind='state'")
                  if "owner moved" in (e["detail"] or "")]
        self.assertEqual(len(events), 1)
        # owner answers; item resumes; card is not dragged backward to In flight
        self.led.set_state("x", 1, "ready")
        self.tick()
        self.assertEqual(self.listname(), "Stuck")
        # a later finish moves it forward again
        self.led.set_state("x", 1, "shipped")
        self.tick()
        self.assertEqual(self.listname(), "Your move")


class Notifications(Base):
    def test_only_stuck_and_your_move_ping_once(self):
        self.item(1)
        self.tick()
        self.assertEqual(self.pings, [])
        self.led.set_state("x", 1, "needs_you", question="Q")
        self.tick()
        self.tick()
        self.assertEqual(self.pings, ["Stuck — x #1"])
        self.led.set_state("x", 1, "ready")
        self.tick()
        self.assertEqual(self.pings, ["Stuck — x #1"])   # In flight silent
        self.led.set_state("x", 1, "shipped", manual_steps="1. Tap")
        self.tick()
        self.tick()
        self.assertEqual(self.pings, ["Stuck — x #1", "Your move — x #1"])
        self.led.set_state("x", 1, "shipped", manual_steps="None")
        self.tick()
        self.assertEqual(len(self.pings), 2)             # Done silent

    def test_item_pings_suppressed_only_for_card_transitions(self):
        self.assertFalse(self.ctx.ping("Shipped — x #1", card=True))
        self.assertTrue(self.ctx.ping("Backup failed — x"))
        self.assertEqual(self.pings, ["Backup failed — x"])
        self.ctx.cfg.pop("trello")
        self.assertTrue(self.ctx.ping("Shipped — x #1", card=True))


class Outage(Base):
    def test_resolve_failure_refuses_entire_reconcile(self):
        self.item(1)
        self.fake.cards["external"] = {"id": "external", "idList": LISTS["Done"],
                                        "name": "external", "desc": "external"}
        self.fake.resolve_error = trello.TrelloError("Trello configured list mismatch")

        self.tick()

        self.assertEqual(self.fake.calls, ["resolve"])
        self.assertIsNone(self.led.get_kv(handoff.ARCHIVE_KEY))
        self.assertFalse(self.fake.cards["external"].get("closed"))
        self.assertTrue(any("Trello unavailable" in line for line in self.ctx.lines))

    def test_failures_isolated_and_redacted(self):
        self.item(1)
        self.fake.fail = True
        self.tick()
        self.assertTrue(any("Trello unavailable" in l for l in self.ctx.lines))
        self.assertFalse(any("synthetic" in l for l in self.ctx.lines))
        self.fake.fail = False
        self.tick()
        self.assertEqual(self.listname(), "In flight")

    def test_scheduler_pass_survives_bad_client(self):
        def boom(*a, **k):
            raise trello.TrelloError("down")
        self.ctx.trello_client = None
        with patch("mahler.trello.Client", boom):
            self.tick()
        self.assertTrue(any("Trello unavailable" in l for l in self.ctx.lines))



class MonthlyDoneArchive(Base):
    def setUp(self):
        super().setUp()
        self.day = datetime.date(2026, 12, 1)
        p = patch("mahler.handoff._today", lambda: self.day)
        p.start()
        self.addCleanup(p.stop)
        for i, lst in enumerate(["Done", "Done", "Done", "Stuck"]):
            self.fake.cards[f"d{i}"] = {"id": f"d{i}", "idList": LISTS[lst], "name": "x",
                                         "desc": "external" if i == 1 else MARK + "1"}

    def closed(self):
        return sorted(k for k, c in self.fake.cards.items() if c.get("closed"))

    def test_resolve_failure_aborts_before_done_enumeration(self):
        self.fake.resolve_error = trello.TrelloError("Trello configured list mismatch")

        with self.assertRaises(trello.TrelloError):
            handoff.archive_done(self.ctx, self.fake)

        self.assertEqual(self.fake.calls, ["resolve"])
        self.assertEqual(self.closed(), [])
        self.assertIsNone(self.led.get_kv(handoff.ARCHIVE_KEY))

    def test_first_day_archives_all_done_once_including_external(self):
        self.tick()
        self.assertEqual(self.closed(), ["d0", "d1", "d2"])
        self.fake.calls.clear()
        self.tick()
        self.assertNotIn("archive", self.fake.calls)
        self.assertNotIn("list", self.fake.calls)

    def test_missed_first_day_then_rollover(self):
        self.day = datetime.date(2026, 12, 17)
        self.tick()
        self.assertEqual(len(self.closed()), 3)
        self.fake.cards["n"] = {"id": "n", "idList": LISTS["Done"], "name": "n", "desc": ""}
        self.tick()
        self.assertNotIn("n", self.closed())
        self.day = datetime.date(2027, 1, 2)
        self.tick()
        self.assertIn("n", self.closed())

    def test_empty_list_completes(self):
        for c in self.fake.cards.values():
            c["idList"] = LISTS["Stuck"]
        self.tick()
        self.assertEqual(self.led.get_kv(handoff.ARCHIVE_KEY), "2026-12")

    def test_partial_failure_retries_without_touching_other_lists(self):
        self.fake.archive_fail = "d1"
        self.tick()
        self.assertIsNone(self.led.get_kv(handoff.ARCHIVE_KEY))
        self.assertEqual(self.closed(), ["d0", "d2"])
        self.tick()
        self.assertEqual(self.closed(), ["d0", "d1", "d2"])
        self.assertEqual(self.led.get_kv(handoff.ARCHIVE_KEY), "2026-12")
        self.assertNotIn("closed", self.fake.cards["d3"])

    def test_forbidden_card_retries_until_done_list_is_empty(self):
        self.fake.archive_errors["d1"] = "Trello HTTP 403"
        self.tick()
        self.assertEqual(self.closed(), ["d0", "d2"])
        self.assertIsNone(self.led.get_kv(handoff.ARCHIVE_KEY))
        self.assertTrue(any("d1" in line and "HTTP 403" in line
                            for line in self.ctx.lines))
        self.assertTrue(any("Done archival continues next tick" in line
                            for line in self.ctx.lines))
        del self.fake.archive_errors["d1"]
        self.fake.calls.clear()
        self.tick()
        self.assertEqual(self.closed(), ["d0", "d1", "d2"])
        self.assertEqual(self.led.get_kv(handoff.ARCHIVE_KEY), "2026-12")
        self.assertNotIn("closed", self.fake.cards["d3"])
        self.assertEqual(self.fake.calls.count("archive"), 1)

    def test_bounded_work_per_tick(self):
        for i in range(400):
            self.fake.cards[f"m{i}"] = {"id": f"m{i}", "idList": LISTS["Done"], "name": "", "desc": ""}
        self.tick()
        self.assertIsNone(self.led.get_kv(handoff.ARCHIVE_KEY))
        self.assertLessEqual(self.fake.calls.count("archive"), handoff.ARCHIVE_ROUNDS * handoff.ARCHIVE_BATCH)
        self.tick()
        self.assertEqual(self.led.get_kv(handoff.ARCHIVE_KEY), "2026-12")

    def test_dry_run_mutates_nothing(self):
        self.ctx.dry_run = True
        self.tick()
        self.assertEqual(self.closed(), [])
        self.assertIsNone(self.led.get_kv(handoff.ARCHIVE_KEY))


if __name__ == "__main__":
    unittest.main()


class RequiredVersusOptional(Base):
    """mahler#2065: only required owner steps hold a card in Your move."""

    def checklist(self, n=1):
        return [i["name"] for c in self.fake.get_checklists(self.led.trello_card("x", n))
                for i in c["checkItems"]]

    def test_only_optional_checks_go_to_done_listed_in_description(self):
        self.item(1, "shipped", manual_steps="1. (optional) Try it on the phone")
        self.tick()
        self.assertEqual(self.listname(), "Done")
        self.assertIn("- #1: Try it on the phone", self.card()["desc"])
        self.assertIn("Optional checks", self.card()["desc"])
        self.assertEqual(self.checklist(), [])
        self.assertNotIn("Your move — x #1", self.pings)

    def test_required_steps_put_card_in_your_move_with_only_them_checklisted(self):
        self.item(1, "shipped",
                  manual_steps="1. Set the API_KEY secret\n2. (optional) Open the app")
        self.tick()
        self.assertEqual(self.listname(), "Your move")
        self.assertEqual(self.checklist(), ["#1: Set the API_KEY secret"])
        self.assertIn("- #1: Open the app", self.card()["desc"])
        self.assertIn("Your move — x #1", self.pings)

    def test_untagged_and_unreadable_steps_count_as_required(self):
        from mahler import finalize
        # D10: untagged verification-only steps are optional, but an untagged
        # step that is not verification-only (secret/token/payment/deploy/...)
        # still counts as required. The unreadable placeholder never does.
        self.item(1, "shipped", manual_steps="1. Paste the API token into the env")
        self.item(2, "shipped", manual_steps=finalize.MANUAL_STEPS_UNREADABLE)
        self.tick()
        self.assertEqual(self.listname(1), "Your move")
        self.assertEqual(self.checklist(1), ["#1: Paste the API token into the env"])
        self.assertEqual(self.listname(2), "Done")
        self.assertEqual(self.checklist(2), [])

    def test_untagged_non_verification_step_counts_as_required(self):
        self.item(1, "shipped", manual_steps="1. Set the secret")
        self.tick()
        self.assertEqual(self.listname(1), "Your move")

    def test_verification_only_card_is_not_your_move(self):
        self.item(1, "shipped", manual_steps="1. Confirm the Mac beta plays audio\n"
                                             "2. Run test X")
        self.tick()
        self.assertEqual(self.listname(1), "Done")

    def test_existing_card_moves_to_done_when_its_step_is_now_a_check(self):
        # mahler#2397: steps are classified on every reconcile, so stored steps and
        # existing cards need no migration.
        self.item(1, "shipped", manual_steps=f"1. {HOCKEY_211}")
        with patch.object(handoff, "classify_step", lambda text: (False, text)):
            self.tick()
        self.assertEqual(self.listname(), "Your move")
        self.pings.clear()
        self.tick()
        self.assertEqual(self.listname(), "Done")
        self.assertEqual(self.pings, [])

    def test_ticking_every_required_step_moves_card_to_done(self):
        self.item(1, "shipped", manual_steps="1. Set secret A\n2. Set secret B\n"
                                             "3. (optional) Look at it")
        self.tick()
        cid = self.led.trello_card("x", 1)
        self.fake.tick_items(cid, ["#1: Set secret A"])
        self.tick()
        self.assertEqual(self.listname(), "Your move")
        self.fake.tick_items(cid, ["#1: Set secret B"])
        self.tick()
        self.assertEqual(self.listname(), "Done")
        self.assertEqual(self.pings.count("Your move — x #1"), 1)
        self.tick()
        self.assertEqual(self.listname(), "Done")

    def test_goal_combines_required_and_optional_from_finished_children(self):
        self.item(1, "shipped", labels='["type:goal"]', manual_steps="None")
        self.item(2, "shipped", parent=1, manual_steps="1. [optional] Check page")
        self.item(3, "shipped", parent=1, manual_steps="1. Required: Deploy it")
        self.tick()
        self.assertEqual(self.listname(), "Your move")
        self.assertEqual(self.checklist(), ["#3: Deploy it"])
        self.assertIn("- #2: Check page", self.card()["desc"])

    def test_explicit_required_tag_survives_parse_and_keeps_card_your_move(self):
        from mahler import finalize
        # Blocking case (mahler#2099 review): an explicit required tag on a
        # verification-worded step must survive parse -> normalize -> handoff
        # re-classification, so the card stays in Your move.
        stored = finalize.parse_manual_steps(
            "## Manual steps for the owner\n"
            "1. (required) Confirm the beta works\n"
            "2. Try it on the phone\n")
        self.assertEqual(stored,
                         "1. (required) Confirm the beta works\n2. (optional) Try it on the phone")
        self.item(1, "shipped", manual_steps=stored)
        self.tick()
        self.assertEqual(self.listname(), "Your move")
        self.assertEqual(self.checklist(), ["#1: Confirm the beta works"])
        self.assertIn("- #1: Try it on the phone", self.card()["desc"])
        self.assertIn("Your move — x #1", self.pings)

    def test_force_done_moves_done_when_only_optional_steps(self):
        from mahler import board
        # Verification-only steps are not required, so --force done succeeds.
        self.item(1, "shipped", manual_steps="1. Confirm the Mac beta plays audio\n2. Run test X")
        self.tick()
        self.assertEqual(self.listname(), "Done")
        card_id = self.led.trello_card("x", 1)
        self.fake.cards[card_id]["idList"] = LISTS["Your move"]
        board.move(self.ctx.cfg, self.fake, card_id, "done", force=True, led=self.led)
        self.assertEqual(self.listname(), "Done")

    def test_force_done_refuses_required_steps(self):
        from mahler import board
        self.item(1, "shipped", manual_steps="1. Confirm the Mac beta plays audio\n2. Deploy to production")
        self.tick()
        self.assertEqual(self.listname(), "Your move")
        card_id = self.led.trello_card("x", 1)
        with self.assertRaises(board.BoardError):
            board.move(self.ctx.cfg, self.fake, card_id, "done", force=True, led=self.led)
        self.assertEqual(self.listname(), "Your move")


# Real steps builders wrote for shipped work (mahler#2397).
HOCKEY_211 = (
    "Open `http://localhost:3333` from the main checkout after merge and step through a few "
    "picks to confirm the advice cards and player table render as expected.")
PHISH_973 = (
    "On the phone, play an archive.org item (e.g. `stnickspicks2024.flac16`) and tap the Now "
    "Playing heart. It should fill, survive an app restart, and the track should appear in "
    "Library → Tracks with the show title as its subtitle.")
PHISH_973_REPEAT = "Repeat with a track from an M3U playlist."
STORED_CHECKS = {
    "hockey#211": HOCKEY_211,
    "hockey#213": (
        "Rerun `npm test` on an idle machine to confirm all eleven files show `pass`. The "
        "conductor's CI run will also cover this."),
    "phish-in#916 (1)": (
        "On the phone, open Library → Shows and check that a Phish show you've liked on your "
        "account still shows its venue and city. Then long-press it: \"Remove from Library\" "
        "should appear only if you also bookmarked it before this update."),
    "phish-in#973 (1)": PHISH_973,
    "phish-in#1021": (
        "Optional UAT: with Volume Leveling enabled, play a leveled phish.in show, switch to an "
        "M3U playlist or archive.org item, and confirm playback loudness returns to normal "
        "(0 dB)."),
    "phish-in#1022 (1)": (
        "On the Android beta with Volume Leveling on, play an M3U playlist that mixes quiet and "
        "loud tracks. Each track should even out shortly after it starts, with no clicks at "
        "track boundaries."),
    "phish-in#1022 (2)": "Play an archive.org item and check the same thing.",
    "macrocosm#338": (
        "Play a year and see whether you can tell when the Hunt Master's report and the baskets "
        "disagree, and whether the camp feels like it grows and changes. This is the play-test "
        "left on #289's list."),
}
OWNER_STEPS = (
    "Paste the API token into Settings and check it works",
    "Open the Launchpad portal and approve the request",
    "In System Settings → Privacy & Security, grant Full Disk Access to `mahler-run`, then "
    "confirm it is listed",
    "Open the two mockups and choose the design you prefer",
    "Open **Played markers settings** in Spotify, enter your ListenBrainz username, and save, "
    "then confirm it shows",
    "Re-run `launcher/install.sh` and confirm it finishes",
    "Merge the PR and confirm CI passes",
    # macrocosm#362 asks for a decision
    "Play a game where a clan asks to join while a council office is free. Check that the "
    "chief shows up as an appointment candidate backed by the joined clan's voice, and decide "
    "whether that feels more politically interesting than the old direct seat.",
)


class AgentFollowUp(Base):
    """A merged item's agent steps are follow-up work, not the owner's (mahler#2400)."""

    URL = "https://github.com/x/y/issues/101"

    def follow_up(self, n):
        self.led.set_kv(f"issue-drafts:x#{n}", json.dumps(
            {"drafts": {"post-merge-steps": {"title": "t", "body": "b", "url": self.URL}}}))

    def test_source_card_goes_to_done_with_the_follow_up_link(self):
        self.item(1, "working")
        self.tick()
        self.item(1, "shipped", manual_steps="None")
        self.led.set_kv("agent_steps:x#1", json.dumps(["Deploy the secret token."]))
        self.follow_up(1)
        self.tick()
        self.assertEqual(self.listname(), "Done")
        self.assertIn(f"Agent follow-up: {self.URL}", self.card()["desc"].splitlines())
        self.assertEqual(self.fake.checklists, {})

    def test_a_finished_sub_issue_links_its_follow_up_on_the_root_card(self):
        self.item(1, "parent")
        self.item(2, "done", parent=1)
        self.follow_up(2)
        self.tick()
        self.assertIn(f"Agent follow-up: {self.URL}", self.card()["desc"].splitlines())


REPORTED_CHECKS = (
    "On the Mac, open Home and hover the Next Tour Stop and In Progress artist, date and venue text. Check that each underlines and shows the pointing-hand cursor.",
    "Click a link inside a Next Tour Stop row, a Discover card and a Search result. Confirm that only the link's page opens, and that nothing starts playing.",
    "Run the UI tests through `mahler desktop run` and then `scripts/smoke/run-smoke.sh` and confirm they pass.",
    "On a phone, open Home and tap the date, artist and venue on an In Progress row, then confirm the ripple shows and the row's play button still works.",
    "Play a show, then tap the artist, date and venue in the mini player and on the full Now Playing screen. Confirm they open the artist, show and venue screens and that tapping the track title still opens the player.",
    "Play until the chief dies, or load a late save. Check that the acclamation card reads well and fits the dramatic tone, and that the age and health word in the status bar feel right.",
    "Run `npm start` from the main checkout and make, undo, and repair a few picks against `server.js`.",
    "After merge, reload the unpacked Chrome extension from the main checkout's `yahoo-sync/` directory and run a practice draft (jsdom tests do not prove the real ESPN/Yahoo draft room).",
    "On your phone (signed in to the same Google account in the browser), open a collection, tap **Add from Google Photos**, pick a few photos, and verify they import and adjust on the Frame.",
)
LEGACY_AGENT_STEP = "Pull the branch on the Mac mini and restart the service once merged."


class StepClassification(unittest.TestCase):
    def test_reported_test_only_steps_and_owner_actions(self):
        for text in REPORTED_CHECKS:
            with self.subTest(text=text):
                self.assertEqual(handoff.classify_step(text), (True, text))
        for text in ("Paste your token into Settings", "Approve in the portal",
                     "Grant a permission", "Choose which option to use",
                     "After merge, open the app and paste your token",
                     "On your phone (signed in to the same Google account), open the app and grant permission"):
            with self.subTest(text=text):
                self.assertEqual(handoff.classify_step(text), (False, text))

    def test_test_journey_variants_and_additional_owner_work(self):
        for text in (
                "Run the UI tests through `mahler desktop run` and then `scripts/smoke/run-smoke.sh`.",
                "After merge, reload the unpacked Chrome extension from the main checkout's `extension/` directory and run a practice draft.",
                "Run `npm start` from the main checkout and make, undo, and repair a few picks against `mock-server.js`.",
                "On your phone (signed in to the same account), open a collection, tap **Add from Google Photos**, pick a few photos, and verify they import and adjust on the Frame.",
        ):
            with self.subTest(text=text):
                self.assertTrue(handoff.classify_step(text)[0])
        for text in (REPORTED_CHECKS[2] + " Then paste your token.",
                     REPORTED_CHECKS[7] + " Approve in the portal.",
                     REPORTED_CHECKS[8] + " Grant permission.",
                     REPORTED_CHECKS[6] + " Choose a setting."):
            with self.subTest(text=text):
                self.assertFalse(handoff.classify_step(text)[0])

    def test_stored_checks_are_optional_and_owner_steps_required(self):
        for name, text in STORED_CHECKS.items():
            with self.subTest(step=name):
                body = text.removeprefix("Optional UAT: ")
                self.assertEqual(handoff.classify_step(text), (True, body))
                self.assertEqual(handoff.normalize_step(text), f"(optional) {body}")
        for text in OWNER_STEPS:
            with self.subTest(step=text):
                self.assertEqual(handoff.classify_step(text), (False, text))
                self.assertEqual(handoff.normalize_step(text), text)

    def test_check_wordings(self):
        cases = {
            "Optional check: open the app": True,
            "**Optional test:** open the app": True,
            "On the Mac, confirm the window opens": True,
            "After this PR is merged to `main`, check the page": True,
            "Rerun the smoke run and make sure it is green": True,
            "Re-run `python3 -m unittest discover -s tests` and check it passes": True,
            "Repeat on the tablet and verify the layout": True,
            "Open the app and check that \"Save\" is greyed out": True,
            # not a check, or not clearly one
            "On the phone, open the app": False,
            "On the Mac, restart the app and check it loads": False,
            "Play the new build": False,
            "Play Console: submit the build and check it goes live": False,
            "Rerun `npm test`": False,
            "Rerun the latest installer and confirm the tests pass": False,
            "Rerun `./install-test.sh` and confirm it finishes": False,
            "Open the page labelled \"check\"": False,
            "Open Settings, turn Volume Leveling on, and check playback": False,
            "Open the app, then **delete** the old show and confirm it is gone": False,
            "Open the page after merge and approve it": False,
            "Open the PR, merge it after merge checks pass, and confirm": False,
            "Open `token.txt` and check it": False,
            "Long-press a show and check the menu": False,
        }
        for text, optional in cases.items():
            with self.subTest(text=text):
                self.assertEqual(handoff.classify_step(text)[0], optional)

    def test_change_after_a_mid_sentence_place_stays_required(self):
        # Review of mahler#2397: only a leading place phrase may be skipped. Dropping one
        # mid-sentence took its comma too, and hid the instruction after it.
        for text in ("Open Settings in the app, turn on Volume Leveling, and check playback",
                     "Open the page in Chrome, enter your name, and confirm it saves",
                     "On the phone, open the page in Chrome, enter your name, and confirm it saves",
                     "Open the app with the new build, delete the old show, and check it is gone",
                     "Open the app from the Dock, then on the Sync tab, enable sync and check it",
                     "Open the app and in Settings enable sync, then confirm it runs",
                     "Open the page and manually enter your name, then check it saves",
                     "Open Settings \u2192 turn on Volume Leveling and check playback",
                     "Open the app after merge, enable sync, and check it runs",
                     # Beyond the plan, decided in review: the guard covers all four forms.
                     "Play a song, turn on Volume Leveling in Settings, and confirm it evens out",
                     "Repeat on the tablet, enter your name, and check it saves",
                     "Rerun `npm test`, confirm it passes, then delete the folder",
                     "Open the app, toggle sync, and check it",
                     "Open the app, type your name, and check it",
                     "Open the app, tap Delete, and check the show is gone",
                     'Open the app, tap "Remove", and check the show is gone',
                     # verbs nobody listed: an unrecognised clause stays required
                     "Open the app, frobnicate the cache, and check it loads",
                     "Play a song and recalibrate the speaker, then confirm it sounds right",
                     "Repeat on the tablet, check it loads, then decommission the old one",
                     "Rerun `npm test` and check it passes. Archive the log."):
            with self.subTest(text=text):
                self.assertEqual(handoff.classify_step(text), (False, text))
        for text in ("Open the page in Chrome, scroll down, and confirm the footer shows",
                     "On the phone, open the app in dark mode, and check the icons"):
            with self.subTest(text=text):
                self.assertEqual(handoff.classify_step(text), (True, text))

    def test_hidden_owner_steps_from_review_stay_required(self):
        # mahler#2452: each of these was optional before its step had to be recognised whole.
        for text in ("On the phone install the new beta, open it and check the icon",
                     "In Settings turn on Volume Leveling, play a show and check the loudness",
                     "Confirm CI passes and after this merge the PR",
                     "Check CI is green, then after this merge the PR to main",
                     "Open the app, check it loads, and archive the old playlist",
                     "Open the page that lists your devices and unpair the old phone, then "
                     "check it is gone",
                     "Open the app and check it loads. You must install the beta first.",
                     'Open the app, tap the "Remove" button, and check the show is gone',
                     "Open the app, click Allow when macOS asks, and confirm it starts",
                     "Check it works, then toggle sync",
                     "Try to unpair the phone",
                     "Verify it works before you archive the list"):
            with self.subTest(text=text):
                self.assertEqual(handoff.classify_step(text), (False, text))

    def test_last_review_round_of_hidden_owner_steps_stays_required(self):
        # mahler#2452: a sentence ending inside a quote, a bare command, work that is repeated,
        # and words that name both a look and an action.
        for text in (
                'Open the console and check the banner says "Paused." Restart the daemon.',
                'Open the console and check it (it says "Paused.") Restart the daemon.',
                'Open the console and check it loads (on the phone too.) Restart the daemon.',
                'Open Terminal: `mahler resume hockey`, then check the lane runs',
                'Open Terminal: `mahler resume hockey` on the mini, then check the lane runs',
                'Open Terminal and `mahler resume hockey`, then check the lane runs',
                'Repeat the migration on the mini and check the row counts',
                'Repeat the sideload on the iPad',
                'Repeat this migration on the mini and check the row counts',
                'Open the app, top up the balance, and check it shows',
                'Open the app, resume the paused daemon, and check it runs',
                'Open the app, always allow location, and check the map',
                'Open the app, left click Allow, and check it starts',
                'Open the app, reseed the database, and check the rows',
                'Open the invite email, click the link, and check it opens',
                'Open the app, go through the setup wizard, and check it loads',
                'Open the app, go through it, and check it loads',
                'Open the app, step through every step, and check it loads',
                'Open the bank page and confirm the transfer',
                'Open the bank page and confirm the bank transfer, then check the balance',
                'Open the dialog, confirm it, and check the row',
                'Open the app, phone Sam, and check it rings',
                'Open the installer and check it finishes',
                'Open `Mahler.dmg` and check it launches',
                'Open the beta to all testers and check it appears',
                'Open the beta to Sam and check it appears',
                'Open the beta for testers and check it appears',
                'Open the console and check the banner says `Paused.` Restart the daemon.',
                'Open the console and check the banner says “Paused.” Restart the daemon.',
                'Open the app, tap the link, and check it opens',
                'Open the app, right-click Allow, and check it starts',
                'Open the app, embed the player, and check it loads',
        ):
            with self.subTest(text=text):
                self.assertEqual(handoff.classify_step(text), (False, text))

    def test_repeated_work_after_a_check_stays_required(self):
        check = "Open the app and check it loads"
        for repeat, optional in (("Repeat the sideload on the iPad", False),
                                 ("Repeat the migration on the mini", False),
                                 ("Repeat on the iPad", True), ("Repeat the check on the iPad", True)):
            with self.subTest(repeat=repeat):
                steps = handoff._classified({"manual_steps": f"1. {check}\n2. {repeat}"})
                self.assertEqual([o for o, _ in steps], [True, optional])

    def test_an_unknown_action_in_any_clause_keeps_the_step_required(self):
        templates = (
            "Open the app and {}, then check it loads", "Open the app, {}, and check it loads",
            "Open the app, check it loads, and {}", "Open the app and check it loads and {}",
            "Open the app and check it loads. {}.", "Open the app; {}; check it loads",
            "Open the app ({}) and check it", "Open the app to {} and check it",
            "Open the app and check it loads, next {}", "Open the app and quickly {}, then check it",
            "Open the app and check it. If it fails, {}.", "Open the app, **{}**, and check it",
            "Open the page that lists shows and {}, then check it",
            "Open Settings \u2192 {} and check it", "On the phone {}, open it and check the icon",
            "Play a show. It should even out, and {}.", "Play a show, {}, and confirm it plays",
            "Repeat on the tablet, {}, and check it", "Rerun `npm test`, check it passes, then {}",
            "Check it works, then {}", "Check it works and {}", "Check it works. Please {}.",
            "Confirm it works; {}", "Try the app and {}", "On the Mac, {} and check it")
        actions = ("archive the old list", "unpair the phone", "rotate keys", "email Sam",
                   "plug it in", "switch to beta", "empty trash", "frobnicate the cache",
                   "tap Allow", 'tap the "Remove" button', "process refunds", "say yes")
        for template in templates:
            for action in actions:
                with self.subTest(template=template, action=action):
                    self.assertFalse(handoff.classify_step(template.format(action))[0])

    def test_real_checks_in_plain_wording_are_optional(self):
        for text in (
                "On the Android beta, play a show to its last track. Confirm the prompt appears, "
                "Play starts the next show, Not now dismisses it, and a show with no later date "
                "shows no prompt.",
                "On macOS, play a liked Relisten track from Library and confirm it appears in "
                "Listening/History. Open its History row and resume it; confirm it resolves to "
                "the liked track and resumes from its stored position.",
                "Open the Library on cellular with a weak signal and confirm the local items "
                "still render."):
            with self.subTest(text=text):
                self.assertTrue(handoff.classify_step(text)[0])

    def test_repeat_never_hides_an_earlier_required_step(self):
        install, check = "Install the beta on the iPhone", "Open the app and check it loads"
        for repeat in ("Repeat steps 1 and 2 on the iPad", "Repeat on the iPad"):
            text = f"1. {install}\n2. {check}\n3. {repeat}"
            self.assertEqual([o for o, _ in handoff._classified({"manual_steps": text})],
                             [False, True, False])
        text = f"1. {check}\n2. {check}\n3. Repeat steps 1 and 2 on the iPad"
        self.assertFalse(handoff._classified({"manual_steps": text})[2][0])

    def test_bare_repeat_takes_the_class_of_the_step_before_it(self):
        def classes(*steps):
            text = "\n".join(f"{i}. {s}" for i, s in enumerate(steps, 1))
            return [optional for optional, _ in handoff._classified({"manual_steps": text})]
        self.assertEqual(classes(PHISH_973, PHISH_973_REPEAT), [True, True])
        self.assertEqual(classes(PHISH_973_REPEAT), [False])
        self.assertEqual(classes("Install the beta", PHISH_973_REPEAT), [False, False])
        self.assertEqual(classes(PHISH_973, f"(required) {PHISH_973_REPEAT}"), [True, False])
        self.assertEqual(classes(PHISH_973, "Repeat for the release build"), [True, False])
        self.assertEqual(classes(PHISH_973, "Repeat, then delete the playlist"), [True, False])

    def test_required_tag_beats_a_place_and_check_wording(self):
        text = "(required) On the phone, open the app and check it loads"
        self.assertFalse(handoff.classify_step(text)[0])
        self.assertEqual(handoff.normalize_step(text), text)

    def test_tags(self):
        cases = {"(optional) Try it": (True, "Try it"),
                 "[Optional] Try it": (True, "Try it"),
                 "Optional: Try it": (True, "Try it"),
                 "**Optional:** Try it": (True, "Try it"),
                 "Optional — try it": (True, "try it"),
                 "Required: Set the secret": (False, "Set the secret"),
                 "(required) Deploy": (False, "Deploy"),
                 "Set the secret": (False, "Set the secret"),
                 "Optionally, nothing": (False, "Optionally, nothing"),
                 "(optional)": (False, "(optional)")}
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(handoff.classify_step(text), want)

    def test_unreadable_placeholder_is_optional(self):
        from mahler import finalize
        item = {"manual_steps": finalize.MANUAL_STEPS_UNREADABLE}
        self.assertEqual(handoff.steps_of(item), [])
        self.assertEqual(handoff._classified(item), [(True, handoff.UNREADABLE_STEP)])

    def test_verification_only_steps_are_optional(self):
        for text in ("Confirm the Mac beta plays audio", "Run test X", "Run tests",
                     "Read the Diagnostics line", "Post before/after timings",
                     "Try shipped feature on Android", "Check the page", "Verify it works",
                     "Play-test the level", "Look at the card", "Observe the log"):
            with self.subTest(text=text):
                self.assertTrue(handoff.classify_step(text)[0])
        self.assertEqual(handoff.classify_step("Try it"), (True, "Try it"))

    def test_keep_required_markers_stay_required(self):
        for text in ("Paste the API token into the env", "Grant Full Disk Access",
                     "Deploy to production", "Confirm the payment of $5",
                     "Verify your 2FA code", "Check the password manager",
                     "Confirm DNS record", "Try to sign in", "Verify the .env file",
                     "Approve the release", "Confirm and merge the PR",
                     "Set the secret", "Decide which option"):
            with self.subTest(text=text):
                self.assertFalse(handoff.classify_step(text)[0])

    def test_explicit_tags_override_detector(self):
        self.assertEqual(handoff.classify_step("(required) Confirm the beta works"),
                         (False, "Confirm the beta works"))
        self.assertEqual(handoff.classify_step("(optional) Deploy it"), (True, "Deploy it"))

    def test_parser_normalizes_tags(self):
        from mahler import finalize
        report = ("## Manual steps for the owner\n"
                  "1. Required: Set the secret\n"
                  "2. **Optional:** Try it on the phone\n")
        self.assertEqual(finalize.parse_manual_steps(report),
                         "1. (required) Set the secret\n2. (optional) Try it on the phone")

    def test_normalize_keeps_explicit_required_tag(self):
        # Explicit required intent survives normalization so handoff's
        # re-classification cannot demote it to verification-only (mahler#2099).
        self.assertEqual(handoff.normalize_step("(required) Confirm the beta works"),
                         "(required) Confirm the beta works")
        self.assertEqual(handoff.normalize_step("Required: Set the secret"),
                         "(required) Set the secret")
        self.assertEqual(handoff.normalize_step("**Required:** Tap Save"),
                         "(required) Tap Save")
        self.assertEqual(handoff.normalize_step("Set the API_KEY secret"),
                         "Set the API_KEY secret")
        self.assertEqual(handoff.normalize_step("Confirm the beta works"),
                         "(optional) Confirm the beta works")


JUKEBOX_103 = ("Decide on https://github.com/mkny13/mental-jukebox/issues/104 whether to add a "
               "`macos-latest` CI job to build `Mental Jukebox.app` (and update "
               "`CLAUDE.md`/`AGENTS.md` if adding a job beyond `verify.yml`/`main.yml`).")
PHISH_1126 = ("Decide whether to update `verify.fast` in `~/.mahler/config.toml` to include "
              "`&& (cd sync && npm run typecheck && npm test)` as proposed in "
              "docs/GATE_COVERAGE_AUDIT.md (or leave `verify` unchanged and rely on `#1127`).")
SWITCHBOARD_18 = ("Follow `docs/s0-runbook.md` on mk-sb, then paste the results table as a "
                  "comment on #16.")
SWITCHBOARD_22_4 = ("Comment pass or fail for each client on #16 or #22. A client that can't add "
                    "or call the connector counts as fail, with a note on why.")
MANAGED = {"mental-jukebox": "mkny13/mental-jukebox", "phish-in": "mkny13/couch-tour",
           "switchboard": "mkny13/switchboard"}


class LinkedIssueGrammar(unittest.TestCase):
    """mahler#2399: which issues settle a step. Read as switchboard#22's own step."""

    def links(self, text, project="switchboard", number=22):
        projects = [{"name": n, "repo": r, "enabled": True} for n, r in MANAGED.items()]
        return handoff.linked_issues(text, project, number, projects)

    def check(self, cases):
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.links(text), want)

    def test_reported_steps(self):
        self.assertEqual(self.links(JUKEBOX_103, "mental-jukebox", 103),
                         (False, [("mental-jukebox", 104)]))
        self.assertEqual(self.links(PHISH_1126, "phish-in", 1126), (True, [("phish-in", 1127)]))
        self.assertEqual(self.links(SWITCHBOARD_18, number=18), (False, [("switchboard", 16)]))
        self.assertEqual(self.links(SWITCHBOARD_22_4), (False, [("switchboard", 16)]))

    def test_place_to_answer(self):
        place = (False, [("switchboard", 16)])
        self.check({
            "On issue #16, say yes or no to the new name": place,
            "Read the notes, then on `#16` say yes or no": place,
            "Say yes or no on #16": place,
            "Reply in issue `#16` with the option you want": place,
            "Choose A or B at mkny13/switchboard#16": place,
            "Answer the question in https://github.com/MKNY13/Switchboard/issues/16#issuecomment-9.": place,
            "Decide on [the issue](https://github.com/mkny13/switchboard/issues/16) which one": place,
            "Post the timings on <https://github.com/mkny13/switchboard/issues/16>": place,
            "Leave a comment on #16 with your pick": place,
            "Decide on switchboard#16, as we did for #12": place,
            "Comment whether the app passed or failed on #16": place,
            "Comment on #16, #17 and phish-in#3":
                (False, [("switchboard", 16), ("switchboard", 17), ("phish-in", 3)]),
            "Comment pass on #16 and fail on #17": (False, [("switchboard", 16), ("switchboard", 17)]),
            "Comment on #16/#17": (False, [("switchboard", 16), ("switchboard", 17)]),
            "Comment on #16\u2013#17": (False, [("switchboard", 16), ("switchboard", 17)]),
            "Decide on #16 whether to rotate the token": place,
        })

    def test_decision_that_mentions_an_issue(self):
        self.check({
            "Decide X now that #50 is done": (True, [("switchboard", 50)]),
            "Pick a colour (see #50 and mkny13/couch-tour#7)":
                (True, [("switchboard", 50), ("phish-in", 7)]),
            "Decide whether to keep the flag in #50": (True, [("switchboard", 50)]),
            "Choose the option proposed in #50": (True, [("switchboard", 50)]),
            "Decide X, see https://github.com/mkny13/switchboard/pull/9 and #50":
                (True, [("switchboard", 50)]),
        })

    def test_in_accepts_answer_destinations_but_not_compound_words(self):
        place = (False, [("switchboard", 16)])
        self.check({
            "Reply in #16": place,
            "Post a comment in #16": place,
            "Post an answer in #16": place,
            "Post your reply in #16": place,
            "Answer the question in #16": place,
            "Comment your choice on sign-in issue #16": None,
            "Comment your choice on opt-in issue #16": None,
            "Comment your choice on add-on issue #16": None,
        })

    def test_steps_no_issue_settles(self):
        self.check(dict.fromkeys((
            "Paste the token from #12 into Settings",
            "Paste the token shown in #12",
            "Paste the value in #12 into Settings",
            "Paste the values in #12 and #13 into Settings",
            "Set the API_KEY secret, then comment on #16",
            "Comment on #16, then set the API_KEY secret",
            "Turn on the flag using the answer in #12",
            "Turn on the flag per the comment on #12",
            "Install the app from #12",
            "Decide on a name",
            "Decide on #22 which name to use",
            "Decide on #22 which name to use, now that #50 is done",
            "Comment on https://github.com/mkny13/switchboard/pull/16",
            "Comment on PR #16",
            "Decide X now that https://github.com/mkny13/switchboard/pull/50 is merged",
            "Decide on https://github.com/someone/else/issues/16 whether to go",
            "Comment on #16 or someone/else#4",
            "Decide X per someone/else#4 and #50",
            "Decide on https://example.com/issues/16",
        )))

    def test_disabled_project_is_not_looked_up(self):
        projects = [{"name": "phish-in", "repo": "mkny13/couch-tour", "enabled": False}]
        self.assertIsNone(handoff.linked_issues(
            "Decide on mkny13/couch-tour#7", "switchboard", 22, projects))

    def test_only_standalone_pr_closure_questions_match(self):
        projects = [{"name": n, "repo": r, "enabled": True} for n, r in MANAGED.items()]
        for text in ("Check whether PR #233 is closed",
                     "Verify if pull request mkny13/couch-tour#233 is closed or superseded"):
            with self.subTest(text=text):
                want = ("phish-in" if "couch-tour" in text else "switchboard", 233)
                self.assertEqual(handoff.linked_pr(text, "switchboard", projects), want)
                self.assertFalse(handoff.classify_step(text)[0])
        for text in ("Check whether PR #233 is closed and grant permission",
                     "Check whether PR #233 is closed or approve the change",
                     "Check whether PR #233 is closed and paste your token"):
            with self.subTest(text=text):
                self.assertIsNone(handoff.linked_pr(text, "switchboard", projects))


class GitHub:
    """The one read the reconciler makes, for one repo; unlisted issues are open."""

    def __init__(self):
        self.closed, self.asked, self.error = {}, [], None
        self.prs, self.pr_asked = {}, []

    def issue_closure(self, number):
        self.asked.append(number)
        if self.error:
            raise self.error
        return ("CLOSED", self.closed[number]) if number in self.closed else ("OPEN", None)

    def pr_closure(self, number):
        self.pr_asked.append(number)
        if self.error:
            raise self.error
        return self.prs.get(number, ("OPEN", None))


class ListedFake(Fake):
    """Lists Your move cards with their checklists, as the real client does."""

    def list_cards(self, list_name):
        cards = [dict(c) for c in super().list_cards(list_name)]
        if list_name == "Your move":
            for card in cards:
                card["checklists"] = Fake.get_checklists(self, card["id"])
                self.calls.pop()
        return cards


class LinkedIssues(Base):
    """mahler#2399: a step stops holding its card once the issue it waits on closes."""

    SHIPPED = datetime.datetime(2026, 12, 20, 12, 0, tzinfo=datetime.timezone.utc)

    def setUp(self):
        super().setUp()
        self.now = self.SHIPPED
        self.ctx.trello_client = self.fake = ListedFake()
        self.gh = {}
        for name, repo in MANAGED.items():
            self.ctx.cfg["projects"][name] = {"repo": repo, "path": "/unused", "enabled": True}
            self.ctx._gh[repo] = self.gh[name] = GitHub()
        self.projects = [{"name": name} for name in MANAGED]

    def ship(self, project, n, *steps, **kw):
        text = "\n".join(f"{i}. {step}" for i, step in enumerate(steps, 1)) or "None"
        self.led.upsert_item(project, n, title=f"T{n}", **kw)
        self.led.set_state(project, n, "shipped", manual_steps=text)
        self.led.event("shipped", project, n, {"pr": 1})

    def later(self, **delta):
        self.now += datetime.timedelta(**(delta or {"minutes": 31}))

    def close(self, project, n, at=None):
        self.gh[project].closed[n] = iso(at or self.now).replace("+00:00", "Z")

    def where(self, project, n):
        card = self.fake.cards[self.led.trello_card(project, n)]
        return {v: k for k, v in LISTS.items()}[card["idList"]]

    def desc(self, project, n):
        return self.fake.cards[self.led.trello_card(project, n)]["desc"]

    def steps(self, project, n):
        """{step: ticked} on the card's Your steps list, or None without one."""
        lists = Fake.get_checklists(self.fake, self.led.trello_card(project, n))
        self.assertLessEqual(len(lists), 1)
        return {i["name"]: i["state"] == "complete" for c in lists for i in c["checkItems"]} \
            if lists else None

    def test_step_holds_its_card_until_the_issue_closes(self):
        for project, n, step, issue in (("mental-jukebox", 103, JUKEBOX_103, 104),
                                        ("phish-in", 1126, PHISH_1126, 1127),
                                        ("switchboard", 18, SWITCHBOARD_18, 16)):
            with self.subTest(project=project):
                self.ship(project, n, step)
                self.tick()
                self.later()
                self.tick()
                self.assertEqual(self.where(project, n), "Your move")
                self.assertNotIn("Cleared", self.desc(project, n))
                self.close(project, issue)
                self.later()
                self.pings.clear()
                self.tick()
                self.assertEqual(self.where(project, n), "Done")
                self.assertEqual(self.pings, [])
                (line,) = [l for l in self.desc(project, n).splitlines() if l.startswith("- ")]
                self.assertTrue(line.startswith(f"- #{n}: {step[:40]}"))
                self.assertTrue(line.endswith(f" \u2014 {project}#{issue} is closed"))
                self.assertIn("Cleared (no longer needed):", self.desc(project, n))
                self.assertIsNone(self.steps(project, n))        # no unticked work left on Done

    def test_pr_closure_only_settles_when_closed(self):
        step = "Confirm PR #233 is closed/superseded after this issue's PR is merged"
        for n, state in ((210, "CLOSED"), (211, "MERGED")):
            with self.subTest(state=state):
                self.gh["switchboard"].prs.clear()
                self.later()
                self.ship("switchboard", n, step)
                self.tick()
                self.assertEqual(self.where("switchboard", n), "Your move")
                self.gh["switchboard"].prs[233] = (state, iso(self.now))
                self.later()
                self.tick()
                self.assertEqual(self.where("switchboard", n), "Done")
                self.assertIn("233", self.desc("switchboard", n))

    def test_reported_cards_leave_your_move_without_ping(self):
        cases = {
            905: REPORTED_CHECKS[:5],
            376: REPORTED_CHECKS[5:6],
            210: (*REPORTED_CHECKS[6:8], "Confirm PR #233 is closed/superseded after this issue's PR is merged"),
            31: (*REPORTED_CHECKS[8:], LEGACY_AGENT_STEP),
        }
        self.gh["switchboard"].prs[233] = ("CLOSED", iso(self.now))
        for n, steps in cases.items():
            self.ship("switchboard", n, *steps)
            card = self.fake.create_card("Your move", f"T{n}", "old")
            self.led.remember_trello_card("switchboard", n, card["id"])
            self.led.set_kv(f"handoff:switchboard#{n}", json.dumps({"list": "Your move"}))
            if n == 31:
                self.led.set_kv("issue-drafts:switchboard#31", json.dumps({
                    "drafts": {"post-merge-steps": {"url": "https://github.com/x/y/issues/999",
                                                    "body": f"> 1. {LEGACY_AGENT_STEP}"}}}))
        self.tick()
        for n in cases:
            with self.subTest(card=n):
                self.assertEqual(self.where("switchboard", n), "Done")
        self.assertEqual(self.pings, [])

    def test_pr_check_with_additional_work_does_not_settle(self):
        for n, step in enumerate(("Confirm PR #233 is closed and paste your token",
                                  "Confirm PR #233 is closed and approve in the portal",
                                  "Confirm PR #233 is closed and choose a colour"), 300):
            self.ship("switchboard", n, step)
        self.gh["switchboard"].prs[233] = ("CLOSED", iso(self.now))
        self.tick()
        for n in range(300, 303):
            self.assertEqual(self.where("switchboard", n), "Your move")

    def test_pr_lookup_is_separate_from_issue_lookup_and_failures_keep_step(self):
        step = "Confirm PR #233 is closed"
        self.ship("switchboard", 300, step)
        self.gh["switchboard"].closed[233] = iso(self.now)
        self.gh["switchboard"].error = GHError("offline")
        self.tick()
        self.assertEqual(self.where("switchboard", 300), "Your move")
        self.gh["switchboard"].error = None
        self.later()
        self.tick()
        self.assertEqual(self.where("switchboard", 300), "Your move")
        self.assertEqual(self.gh["switchboard"].asked, [])
        self.gh["switchboard"].prs[233] = ("MERGED", iso(self.now))
        self.later()
        self.tick()
        self.assertEqual(self.where("switchboard", 300), "Done")

    def test_agent_step_waits_for_follow_up_containing_it(self):
        self.ship("switchboard", 31, LEGACY_AGENT_STEP)
        self.led.set_kv("issue-drafts:switchboard#31", json.dumps({
            "drafts": {"post-merge-steps": {"url": "https://github.com/x/y/issues/999",
                                            "body": "> 1. An unrelated step."}}}))
        self.tick()
        self.assertEqual(self.where("switchboard", 31), "Your move")
        self.led.set_kv("issue-drafts:switchboard#31", json.dumps({
            "drafts": {"post-merge-steps": {"url": "https://github.com/x/y/issues/999",
                                            "body": f"> 1. {LEGACY_AGENT_STEP}"}}}))
        self.pings.clear()
        self.tick()
        self.assertEqual(self.where("switchboard", 31), "Done")
        self.assertEqual(self.pings, [])

    def test_only_the_linked_step_of_several_clears(self):
        others = ["Add the connector in Claude on the phone", "Add it in ChatGPT", "Add it in Gemini"]
        self.ship("switchboard", 22, *others, SWITCHBOARD_22_4)
        self.close("switchboard", 22)                           # shipping closes its own issue
        self.tick()
        self.assertEqual(len(self.steps("switchboard", 22)), 4)
        self.close("switchboard", 16)
        self.later()
        self.tick()
        self.assertEqual(self.where("switchboard", 22), "Your move")
        self.assertEqual(list(self.steps("switchboard", 22)), [f"#22: {s}" for s in others])
        self.assertIn("switchboard#16 is closed", self.desc("switchboard", 22))
        self.assertNotIn(22, self.gh["switchboard"].asked)
        self.assertEqual(self.pings, ["Your move \u2014 switchboard #22"])

    def test_card_from_before_the_rule_goes_to_done_without_a_ping(self):
        self.ship("mental-jukebox", 103, JUKEBOX_103)
        card = self.fake.create_card("Your move", "T103", "old text")
        self.led.remember_trello_card("mental-jukebox", 103, card["id"])
        self.led.set_kv("handoff:mental-jukebox#103", json.dumps({"list": "Your move"}))
        handoff._sync_checklist(self.fake, card["id"], [f"#103: {JUKEBOX_103}"])
        self.close("mental-jukebox", 104)
        self.tick()
        self.assertEqual(self.where("mental-jukebox", 103), "Done")
        self.assertIn("\u2014 mental-jukebox#104 is closed", self.desc("mental-jukebox", 103))
        self.assertEqual(self.pings, [])

    def test_steps_that_stay(self):
        gh = self.gh["switchboard"]
        before = self.SHIPPED - datetime.timedelta(hours=1)
        cases = {
            "decision issue closed before shipping": "Decide X now that #50 is done",
            "only its own issue": "Comment pass or fail on #{n}",
            "one of two still open": "Comment on #16 and #17",
            "pull request": "Comment on https://github.com/mkny13/switchboard/pull/16",
            "unmanaged repo": "Decide on https://github.com/someone/else/issues/16 whether to go",
            "secret": "Paste the token from #12 into Settings",
        }
        gh.closed = {n: "2026-12-20T13:00:00Z" for n in (12, 16, *range(100, 110))}
        self.close("switchboard", 50, at=before)
        self.later(hours=2)
        for n, (why, step) in enumerate(cases.items(), 100):
            self.ship("switchboard", n, step.format(n=n))
        self.led.con.execute("UPDATE events SET at=? WHERE kind='shipped'", (iso(self.SHIPPED),))
        for _ in range(3):
            self.tick()
            self.later()
        for n, why in enumerate(cases, 100):
            with self.subTest(why=why):
                self.assertEqual(self.where("switchboard", n), "Your move")
        self.assertEqual(set(gh.asked), {50, 16, 17})

    def test_unknown_issue_state_leaves_the_step(self):
        gh = self.gh["switchboard"]
        self.ship("switchboard", 18, SWITCHBOARD_18)
        gh.closed[16] = None                                    # closed, but no time given
        self.tick()
        self.assertEqual(self.where("switchboard", 18), "Your move")
        gh.error = GHError("gh issue view: HTTP 502")
        self.later()
        self.tick()
        self.assertEqual(self.where("switchboard", 18), "Your move")
        self.assertTrue(any("switchboard#16 not checked" in line for line in self.ctx.lines))
        gh.error = None                                         # it recovers by itself
        self.close("switchboard", 16)
        self.later()
        self.tick()
        self.assertEqual(self.where("switchboard", 18), "Done")

    def test_github_outage_does_not_hold_up_the_board(self):
        self.gh["switchboard"].error = GHError("offline")
        for n in range(100, 110):
            self.ship("switchboard", n, f"Comment on #{n + 100}")
        self.tick()
        self.assertEqual(len(self.gh["switchboard"].asked), handoff.MAX_FAILURES)
        self.assertEqual(len(self.fake.cards), 10)

    def test_place_step_clears_even_if_the_issue_closed_before_shipping(self):
        self.close("switchboard", 16, at=self.SHIPPED - datetime.timedelta(days=1))
        self.ship("switchboard", 18, SWITCHBOARD_18)
        self.tick()
        self.assertEqual(self.where("switchboard", 18), "Done")
        self.assertEqual(self.pings, [])                        # it never entered Your move
        self.later()
        self.tick()
        self.assertIn("switchboard#16 is closed", self.desc("switchboard", 18))
        self.assertEqual(self.gh["switchboard"].asked, [16])

    def test_in_source_references_do_not_clear_owner_steps(self):
        steps = (
            "Reply to the App Store reviewer that the crash was fixed in #12",
            "Post the release notes for the feature shipped in #12 to the TestFlight group",
            "Answer the App Store privacy questions using the answers in #12",
            "Paste the SQL in #12 in the Supabase editor",
        )
        self.close("switchboard", 12, at=self.SHIPPED - datetime.timedelta(days=3))
        for n, step in enumerate(steps, 100):
            self.ship("switchboard", n, step)
        self.tick()
        for n, step in enumerate(steps, 100):
            with self.subTest(step=step):
                self.assertEqual(self.where("switchboard", n), "Your move")
                self.assertEqual(self.steps("switchboard", n), {f"#{n}: {step}": False})

    def test_hyphenated_name_is_not_a_place_preposition(self):
        step = "Comment your choice on phish-in issue #7"
        self.close("switchboard", 7, at=self.SHIPPED - datetime.timedelta(days=3))
        self.ship("switchboard", 22, step)
        self.tick()
        self.assertEqual(self.where("switchboard", 22), "Your move")
        self.assertEqual(self.steps("switchboard", 22), {f"#22: {step}": False})
        self.assertNotIn(7, self.gh["switchboard"].asked)

    def test_backward_move_during_issue_lookup_keeps_pin(self):
        self.ship("switchboard", 22, "Comment on #16")
        self.tick()
        cid = self.led.trello_card("switchboard", 22)
        self.close("switchboard", 16)
        self.later()
        real = self.gh["switchboard"].issue_closure

        def moved_meanwhile(number):
            self.fake.cards[cid]["idList"] = LISTS["Stuck"]
            board_events._apply(self.ctx, {
                "card_id": cid, "action_type": "updateCard:idList",
                "list_id": LISTS["Stuck"],
                "raw_json": json.dumps({"data": {"listBefore": {"id": LISTS["Your move"]}}}),
            })
            return real(number)

        self.gh["switchboard"].issue_closure = moved_meanwhile
        self.tick()
        self.assertEqual(self.led.item("switchboard", 22)["state"], "needs_you")
        self.assertEqual(self.where("switchboard", 22), "Stuck")
        self.assertEqual(handoff._load(self.led, "switchboard", 22).get("pin"), "Stuck")
        self.tick()
        self.assertEqual(self.where("switchboard", 22), "Stuck")
        self.assertEqual(handoff._load(self.led, "switchboard", 22).get("pin"), "Stuck")

    def test_required_tag_does_not_keep_a_settled_step(self):
        self.close("switchboard", 16)
        self.ship("switchboard", 18, f"(required) {SWITCHBOARD_18}")
        self.tick()
        self.assertEqual(self.where("switchboard", 18), "Done")

    def test_shipping_time_is_the_first_shipment_else_the_state_change(self):
        self.ship("phish-in", 1126, PHISH_1126)
        self.led.upsert_item("phish-in", 1200, title="T", state="done",
                             manual_steps=f"1. {PHISH_1126}")     # no shipped event
        self.later(hours=1)
        self.close("phish-in", 1127)
        self.later(hours=1)
        self.led.event("shipped", "phish-in", 1126, {"pr": 2})     # shipped again later
        self.led.upsert_item("phish-in", 1201, title="T", state="done",
                             manual_steps=f"1. {PHISH_1126}")
        self.tick()
        self.assertEqual([self.where("phish-in", n) for n in (1126, 1200, 1201)],
                         ["Done", "Done", "Your move"])

    def test_goal_uses_the_shipping_time_and_issue_of_the_child(self):
        self.ship("phish-in", 5, "Decide X, see #7 and #6", parent=1)
        self.later(hours=1)
        self.close("phish-in", 7)
        self.close("phish-in", 6)
        self.later(hours=1)
        self.ship("phish-in", 6, "Decide on #6 whether to go", parent=1)
        self.ship("phish-in", 1)
        self.tick()
        self.assertEqual(list(self.steps("phish-in", 1)), ["#6: Decide on #6 whether to go"])
        self.assertIn("#5: Decide X, see #7 and #6 \u2014 phish-in#7 and phish-in#6 are closed",
                      self.desc("phish-in", 1))

    def test_ticks_survive_and_the_rest_still_finish_the_card(self):
        self.ship("switchboard", 22, "Do A", "Do B", SWITCHBOARD_22_4)
        self.tick()
        cid = self.led.trello_card("switchboard", 22)
        self.fake.tick_items(cid, ["#22: Do A"])
        self.close("switchboard", 16)
        self.later()
        self.tick()
        self.assertEqual(self.steps("switchboard", 22), {"#22: Do A": True, "#22: Do B": False})
        self.fake.tick_items(cid, ["#22: Do B"])
        self.tick()
        self.assertEqual(self.where("switchboard", 22), "Done")
        self.assertEqual(self.steps("switchboard", 22), {"#22: Do A": True, "#22: Do B": True})

    def test_last_open_step_clearing_finishes_a_card_whose_others_are_ticked(self):
        self.ship("switchboard", 22, "Do A", SWITCHBOARD_22_4)
        self.tick()
        self.fake.tick_items(self.led.trello_card("switchboard", 22), ["#22: Do A"])
        self.close("switchboard", 16)
        self.later()
        self.tick()
        self.assertEqual(self.where("switchboard", 22), "Done")
        self.assertEqual(self.steps("switchboard", 22), {"#22: Do A": True})

    def test_step_the_owner_already_ticked_is_not_cleared(self):
        self.ship("switchboard", 22, "Do A", SWITCHBOARD_22_4)
        self.tick()
        done = f"#22: {SWITCHBOARD_22_4}"
        self.fake.tick_items(self.led.trello_card("switchboard", 22), [done])
        self.close("switchboard", 16)
        self.later()
        self.tick()
        self.assertEqual(self.steps("switchboard", 22), {"#22: Do A": False, done: True})
        self.assertNotIn("Cleared", self.desc("switchboard", 22))
        self.assertEqual(self.gh["switchboard"].asked, [16])

    def test_tick_made_during_the_pass_is_kept(self):
        self.ship("switchboard", 22, "Do A", "Do B", SWITCHBOARD_22_4)
        self.tick()
        cid = self.led.trello_card("switchboard", 22)
        self.close("switchboard", 16)
        self.later()
        real = self.gh["switchboard"].issue_closure
        def ticked_meanwhile(number):
            self.fake.tick_items(cid, ["#22: Do A"])
            return real(number)
        self.gh["switchboard"].issue_closure = ticked_meanwhile
        self.tick()
        self.assertEqual(self.steps("switchboard", 22), {"#22: Do A": True, "#22: Do B": False})

    def test_interrupted_rebuild_keeps_ticks_and_leaves_one_list(self):
        self.ship("switchboard", 22, "Do A", "Do B", SWITCHBOARD_22_4)
        self.tick()
        cid = self.led.trello_card("switchboard", 22)
        self.fake.tick_items(cid, ["#22: Do A"])
        self.close("switchboard", 16)
        self.later()
        for broken in ("mkitem", "rmchecklist"):
            real = self.fake._go
            def fail(what, broken=broken, real=real):
                real(what)
                if what == broken:
                    raise trello.TrelloError("Trello transport failed or timed out")
            with patch.object(self.fake, "_go", fail):
                self.tick()
            self.assertEqual(self.where("switchboard", 22), "Your move")
            lists = Fake.get_checklists(self.fake, cid)
            self.assertEqual(len(lists), 1 if broken == "mkitem" else 2)
        self.tick()
        self.assertEqual(self.steps("switchboard", 22), {"#22: Do A": True, "#22: Do B": False})
        self.assertEqual(self.gh["switchboard"].asked, [16, 16])

    def test_requests_are_bounded(self):
        gh = self.gh["switchboard"]
        self.ship("switchboard", 18, SWITCHBOARD_18)
        self.ship("switchboard", 19, "Comment on #16")
        for _ in range(4):                                      # ticks at 0, 10, 20 and 29 min
            self.tick()
            self.later(minutes=10 if self.now < self.SHIPPED + datetime.timedelta(minutes=20) else 9)
        self.assertEqual(gh.asked, [16])                        # two cards, one request
        self.close("switchboard", 16)
        self.tick()
        self.assertEqual(gh.asked, [16, 16])
        self.assertEqual(self.where("switchboard", 18), "Done")
        gh.closed.clear()                                       # reopened: it stays cleared
        for _ in range(3):
            self.later(hours=1)
            self.tick()
        self.assertEqual(gh.asked, [16, 16])
        self.assertEqual(self.where("switchboard", 19), "Done")
        self.assertIn("switchboard#16 is closed", self.desc("switchboard", 19))

    def test_no_request_for_cards_that_do_not_wait_on_the_owner(self):
        self.ship("switchboard", 18, SWITCHBOARD_18)
        self.led.upsert_item("switchboard", 30, title="T", state="ready",
                             manual_steps="1. Comment on #16")
        self.tick()
        self.assertEqual(self.gh["switchboard"].asked, [16])
        self.fake.tick_items(self.led.trello_card("switchboard", 18), [f"#18: {SWITCHBOARD_18}"])
        for _ in range(3):
            self.later()
            self.tick()
        self.assertEqual(self.where("switchboard", 18), "Done")
        self.assertEqual(self.gh["switchboard"].asked, [16])

    def test_no_card_is_made_only_for_settled_steps(self):
        self.close("switchboard", 16)
        for n, step in ((18, SWITCHBOARD_18), (19, "(optional) Look at it")):
            self.ship("switchboard", n, step)
        self.later(days=5)
        for _ in range(2):
            self.tick()
            self.later()
        self.assertIsNone(self.led.trello_card("switchboard", 18))
        self.assertIsNotNone(self.led.trello_card("switchboard", 19))
        self.assertEqual(self.gh["switchboard"].asked, [16])
