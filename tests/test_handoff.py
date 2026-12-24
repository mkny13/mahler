"""Handoff board reconciliation against a fake Trello client (mahler#1878)."""
import copy
import datetime
import json
import unittest
from unittest.mock import patch

import tests
from mahler import config, handoff, redact, scheduler, trello
from mahler.ledger import Ledger

LISTS = {"In flight": "l1", "Stuck": "l2", "Your move": "l3", "Done": "l4"}
MARK = "Mahler issue: https://github.com/x/y/issues/"


class Fake:
    lists = LISTS

    def __init__(self):
        self.cards, self.calls, self.fail = {}, [], False
        self.checklists = {}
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
        k = f"k{len(self.checklists) + 1}"
        self.checklists[k] = {"card": cid, "name": name, "items": []}
        return {"id": k}

    def add_check_item(self, cid, k, name, checked=False):
        self.checklists[k]["items"].append(name)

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
        self.led = Ledger(":memory:")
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


class StepClassification(unittest.TestCase):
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
