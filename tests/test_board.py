"""`mahler board` against a fake Trello client (mahler#1987); no live secrets."""
import contextlib
import copy
import io
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import tests
from mahler import board, cli, config, handoff, redact, scheduler, trello
from mahler.ledger import Ledger
from tests.test_handoff import Fake as HandoffFake, LISTS

LABELS = {"Session · mini": "lb1", "Session · work MBP": "lb2", "Mahler · mini": "lb3"}


class Fake(HandoffFake):
    def __init__(self):
        super().__init__()
        self.labels = {}

    def label_id(self, name):
        if name not in LABELS:
            raise trello.TrelloError("Trello label not found or ambiguous")
        return LABELS[name]

    def add_label(self, cid, name):
        self.labels.setdefault(cid, []).append(name)

    def board_cards(self):
        return [dict(c) for c in self.cards.values()]

    def update_card(self, cid, name=None, desc=None):
        if name is not None:
            self.cards[cid]["name"] = name
        if desc is not None:
            self.cards[cid]["desc"] = desc


def args(**kw):
    return SimpleNamespace(**{"link": None, "note": None, "steps": None, **kw})


class BoardTests(unittest.TestCase):
    def setUp(self):
        reg = patch.object(redact, "_REGISTERED", set())
        reg.start()
        self.addCleanup(reg.stop)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.fake = Fake()
        self.pings = []
        p = patch("mahler.notify.send", lambda cfg, title, *a, **k: self.pings.append(title) or True)
        p.start()
        self.addCleanup(p.stop)

    def run_cmd(self, **kw):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = board.run(args(**kw), self.cfg, client=self.fake)
        return code, out.getvalue(), err.getvalue()

    def add(self, title="Ship X", source="Session · mini"):
        code, out, _ = self.run_cmd(board_cmd="add", title=title, source=source, repo="o/r")
        self.assertEqual(code, 0)
        return out.strip()

    def test_add_creates_labelled_card_in_flight_and_prints_id(self):
        cid = self.add(source="Session · work MBP")
        card = self.fake.cards[cid]
        self.assertEqual(card["idList"], LISTS["In flight"])
        self.assertIn(board.SESSION_MARK, card["desc"])
        self.assertIn("Repo: o/r", card["desc"])
        self.assertEqual(self.fake.labels[cid], ["Session · work MBP"])
        self.assertEqual(self.pings, [])

    def test_add_unknown_label_creates_nothing(self):
        code, _, err = self.run_cmd(board_cmd="add", title="t", source="Nope", repo="o/r")
        self.assertEqual((code, self.fake.cards), (1, {}))
        self.assertEqual(len(err.strip().splitlines()), 1)

    def test_move_each_list_and_ping_on_entry_only(self):
        cid = self.add()
        for target, pings in (("stuck", 1), ("stuck", 1), ("your-move", 2),
                              ("in-flight", 2), ("done", 2)):
            kw = {"note": "need a key"} if target == "stuck" else {}
            self.assertEqual(self.run_cmd(board_cmd="move", card_id=cid, list=target, **kw)[0], 0)
            self.assertEqual(self.fake.cards[cid]["idList"], LISTS[board.LISTS[target]])
            self.assertEqual(len(self.pings), pings, target)
        self.assertIn("Needs you: need a key", self.fake.cards[cid]["desc"])

    def test_steps_become_your_steps_checklist(self):
        cid = self.add()
        self.run_cmd(board_cmd="move", card_id=cid, list="your-move", steps=["one", "two"])
        (cl,) = self.fake.checklists.values()
        self.assertEqual((cl["name"], cl["items"]), ("Your steps", ["one", "two"]))
        self.fake.tick_items(cid, ["one"])
        self.run_cmd(board_cmd="move", card_id=cid, list="your-move", steps=["one", "three"])
        (cl,) = self.fake.checklists.values()
        self.assertEqual((cl["items"], cl["ticked"]), (["one", "three"], {"one"}))
        self.run_cmd(board_cmd="move", card_id=cid, list="your-move", steps=["three"])
        (cl,) = self.fake.checklists.values()
        self.assertEqual(cl["items"], ["three"])

    def test_steps_or_note_on_wrong_list_rejected(self):
        cid = self.add()
        self.assertEqual(self.run_cmd(board_cmd="move", card_id=cid, list="done", steps=["x"])[0], 1)
        self.assertEqual(self.run_cmd(board_cmd="move", card_id=cid, list="done", note="x")[0], 1)

    def test_refuses_non_session_cards(self):
        c = self.fake.create_card("In flight", "Mahler card", "Mahler issue: https://x/1")
        code, _, err = self.run_cmd(board_cmd="move", card_id=c["id"], list="done")
        self.assertEqual(code, 1)
        self.assertEqual(self.fake.cards[c["id"]]["idList"], LISTS["In flight"])
        self.assertIn("not a session card", err)

    def test_find_open_and_archived_without_false_positives(self):
        a = self.add("Alpha rollout")
        b = self.add("Beta thing")
        self.fake.cards[b]["closed"] = True
        self.run_cmd(board_cmd="move", card_id=a, list="done")
        _, out, _ = self.run_cmd(board_cmd="find", text="alpha")
        self.assertEqual([r.split("\t")[0] for r in out.splitlines()], [a])
        _, out, _ = self.run_cmd(board_cmd="find", text="BETA")
        self.assertEqual(out.split("\t")[:2], [b, "archived"])
        self.assertEqual(self.run_cmd(board_cmd="find", text="gamma")[1], "")
        _, out, _ = self.run_cmd(board_cmd="find", text="o/r")   # matches description
        self.assertEqual(len(out.splitlines()), 2)

    def test_reconciler_leaves_session_cards_alone(self):
        cid = self.add()
        before = copy.deepcopy(self.fake.cards[cid])
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["x"] = {"repo": "x/y", "path": "/unused"}
        cfg["trello"] = {"board_id": "b", "key": "synthetic-key", "token": "synthetic-token",
                         "lists": dict(LISTS)}
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        led.upsert_item("x", 1, state="ready", title="T1")
        ctx = scheduler.Ctx(cfg, led)
        ctx.trello_client = self.fake
        handoff.reconcile(ctx, [{"name": "x"}])
        self.assertEqual(self.fake.cards[cid], before)
        self.assertEqual(len(self.fake.cards), 2)      # only the Mahler root got its own card

    def test_missing_trello_config_is_one_line_error(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = board.run(args(board_cmd="find", text="x"), self.cfg)
        self.assertEqual(code, 1)
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1)
        self.assertIn("not configured", err.getvalue())

    def test_unresolvable_board_error_has_no_credentials(self):
        self.fake.resolve_error = trello.TrelloError("Trello board mismatch")
        code, _, err = self.run_cmd(board_cmd="find", text="x")
        self.assertEqual((code, err.strip()), (1, "mahler board: Trello board mismatch"))

    def test_cli_parses_repeatable_steps_as_data(self):
        a = cli.build_parser().parse_args(
            ["board", "move", "c1", "your-move", "--steps", "a; rm -rf /", "--steps", "$(x)"])
        self.assertEqual(a.steps, ["a; rm -rf /", "$(x)"])


if __name__ == "__main__":
    unittest.main()


class ForceDone(unittest.TestCase):
    """mahler#2065: `board move <id> done --force` for Mahler-owned cards."""

    def setUp(self):
        reg = patch.object(redact, "_REGISTERED", set())
        reg.start()
        self.addCleanup(reg.stop)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        self.fake = Fake()
        p = patch("mahler.notify.send", lambda *a, **k: True)
        p.start()
        self.addCleanup(p.stop)
        self.cid = self.fake.create_card("Your move", "T1 (x#1)", "Mahler issue: u")["id"]
        self.led.remember_trello_card("x", 1, self.cid)

    def run_cmd(self, force=True):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = board.run(args(board_cmd="move", card_id=self.cid, list="done", force=force),
                             self.cfg, client=self.fake, led=self.led)
        return code, err.getvalue()

    def where(self):
        return {v: k for k, v in LISTS.items()}[self.fake.cards[self.cid]["idList"]]

    def test_without_force_still_refused(self):
        self.led.upsert_item("x", 1, state="shipped", manual_steps="None")
        code, err = self.run_cmd(force=False)
        self.assertEqual((code, self.where()), (1, "Your move"))
        self.assertIn("not a session card", err)

    def test_force_done_not_blocked_by_verification_only_steps(self):
        self.led.upsert_item("x", 1, state="shipped",
                             manual_steps="1. Confirm the Mac beta plays audio\n2. Run test X")
        code, _ = self.run_cmd()
        self.assertEqual((code, self.where()), (0, "Done"))

    def test_refuses_unfinished_issue_or_unticked_required_step(self):
        self.led.upsert_item("x", 1, state="working")
        code, err = self.run_cmd()
        self.assertEqual((code, self.where()), (1, "Your move"))
        self.assertIn("not finished", err)
        self.led.upsert_item("x", 1, state="shipped", manual_steps="1. Set the secret")
        code, err = self.run_cmd()
        self.assertEqual((code, self.where()), (1, "Your move"))
        self.assertIn("required owner steps", err)

    def test_closes_finished_card_with_only_optional_or_ticked_steps(self):
        self.led.upsert_item("x", 1, state="shipped", manual_steps="1. (optional) Look")
        self.assertEqual(self.run_cmd(), (0, ""))
        self.assertEqual(self.where(), "Done")
        self.assertEqual(handoff._load(self.led, "x", 1).get("list"), "Done")

    def test_closes_when_required_steps_all_ticked(self):
        self.led.upsert_item("x", 1, state="shipped", manual_steps="1. Set the secret")
        handoff._sync_checklist(self.fake, self.cid, ["#1: Set the secret"])
        self.fake.tick_items(self.cid, ["#1: Set the secret"])
        self.assertEqual(self.run_cmd(), (0, ""))
        self.assertEqual(self.where(), "Done")

    def test_steps_settled_by_a_closed_issue_do_not_block(self):
        self.led.upsert_item("x", 1, state="shipped",
                             manual_steps="1. Set the flag\n2. Comment on #16")
        steps = ["#1: Set the flag", "#1: Comment on #16"]
        handoff._sync_checklist(self.fake, self.cid, steps)
        self.fake.tick_items(self.cid, steps[:1])
        code, err = self.run_cmd()                   # nothing recorded yet: still the owner's
        self.assertEqual((code, self.where()), (1, "Your move"))
        self.assertIn("required owner steps", err)
        settled = {steps[1]: "x#16 is closed"}
        handoff._save(self.led, "x", 1, {"list": "Your move", "settled": settled})
        self.assertEqual(self.run_cmd(), (0, ""))
        self.assertEqual(self.where(), "Done")
        (cl,) = self.fake.get_checklists(self.cid)
        self.assertEqual(cl["checkItems"], [{"name": steps[0], "state": "complete"}])
        self.assertEqual(handoff._load(self.led, "x", 1), {"list": "Done", "settled": settled})

    def test_settled_step_does_not_excuse_an_unticked_one(self):
        self.led.upsert_item("x", 1, state="shipped",
                             manual_steps="1. Set the flag\n2. Comment on #16")
        steps = ["#1: Set the flag", "#1: Comment on #16"]
        handoff._sync_checklist(self.fake, self.cid, steps)
        handoff._save(self.led, "x", 1, {"settled": {steps[1]: "x#16 is closed"}})
        self.assertEqual(self.run_cmd()[0], 1)
        self.assertEqual(self.where(), "Your move")

    def test_old_checklist_is_removed_when_every_step_is_settled(self):
        self.led.upsert_item("x", 1, state="shipped", manual_steps="1. Comment on #16")
        handoff._sync_checklist(self.fake, self.cid, ["#1: Comment on #16"])
        handoff._save(self.led, "x", 1, {"settled": {"#1: Comment on #16": "x#16 is closed"}})
        self.assertEqual(self.run_cmd(), (0, ""))
        self.assertEqual((self.where(), self.fake.get_checklists(self.cid)), ("Done", []))

    def test_force_only_for_done(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = board.run(args(board_cmd="move", card_id=self.cid, list="stuck", force=True),
                             self.cfg, client=self.fake, led=self.led)
        self.assertEqual(code, 1)
        self.assertIn("--force only applies", err.getvalue())
