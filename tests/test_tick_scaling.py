"""Historical state and backlog must not cause unbounded work on a tick.

The classes after TickScalingTests count the remote calls of one slow pass each
(mahler#2333).
"""

import copy
import json
import os
import subprocess
import tempfile
import unittest
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest import mock

import tests
from mahler import config, handoff, janitor, post_merge, redact, runner, scheduler, ship, sync
from mahler.ledger import Ledger, iso

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
LISTS = {"In flight": "l1", "Stuck": "l2", "Your move": "l3", "Done": "l4"}



class TickScalingTests(unittest.TestCase):
    def test_historical_state_has_bounded_external_work(self):
        with tempfile.TemporaryDirectory() as home:
            runs = os.path.join(home, "runs")
            os.mkdir(runs)
            os.mkdir(os.path.join(home, ".git"))
            db = os.path.join(home, "mahler.db")
            with closing(Ledger(db)) as led:
                old = iso(led.now() - timedelta(days=30))
                for n in range(1, 2001):
                    run_id = led.create_run(project="old", number=n, role="build",
                                            platform="test", epoch=1, status="ended",
                                            started_at=old, ended_at=old)
                    folder = os.path.join(runs, str(run_id))
                    os.mkdir(folder)
                    for name in ("process-marker", "exit"):
                        with open(os.path.join(folder, name), "w") as f:
                            f.write("")
                    if n % 3 == 0:
                        key, value = f"fallback_verify:{run_id}", "1"
                    elif n % 3 == 1:
                        key, value = f"workflow-watch:old:{n}:sha", json.dumps({"since": old})
                    else:
                        key, value = f"launch_fails:old#{n}", "1"
                    led.set_kv(key, value)
                led.set_kv(janitor.KV_KEY, datetime.now().astimezone().date().isoformat())
                cfg = copy.deepcopy(config.DEFAULTS)
                cfg["projects"] = {"old": {"enabled": True, "repo": "example/old",
                                             "path": home, "worktree_root": home}}
                cfg["atlas"]["scan_roots"] = []
                ctx = scheduler.Ctx(cfg, led)
                result = subprocess.CompletedProcess([], 0, stdout="", stderr="")
                with mock.patch.dict(os.environ, {"MAHLER_HOME": home}), \
                        mock.patch.object(config, "STATE", home), \
                        mock.patch.object(config, "DB_PATH", db), \
                        mock.patch.object(config, "RUNS_DIR", runs), \
                        mock.patch.object(config, "DEFAULT_RUNS_DIR", runs), \
                        mock.patch("mahler.atlas._history_dir", return_value=home), \
                        mock.patch.object(ctx, "gh") as gh, \
                        mock.patch("subprocess.run", return_value=result) as process, \
                        mock.patch.object(runner, "cleanup_cli_state",
                                          wraps=runner.cleanup_cli_state) as cleanup, \
                        mock.patch.object(janitor, "_tree_size",
                                          wraps=janitor._tree_size) as walks, \
                        mock.patch.object(post_merge, "_watch_workflows",
                                          wraps=post_merge._watch_workflows) as watch:
                    scheduler.tick(ctx)
                watch.assert_called_once()
                self.assertLessEqual(process.call_count, 10)
                self.assertLessEqual(gh.call_count, 10)
                self.assertLessEqual(len(gh.return_value.method_calls), 12)
                self.assertLessEqual(cleanup.call_count, 200)
                self.assertLessEqual(walks.call_count, 200)
                self.assertEqual(len(os.listdir(runs)), 1800)
                self.assertFalse(any("janitor failed" in line for line in ctx.lines), ctx.lines)
                self.assertLessEqual(2000 - led.q1(
                    "SELECT COUNT(*) AS n FROM kv WHERE key LIKE 'workflow-watch:%'"
                    " OR key LIKE 'fallback_verify:%' OR key LIKE 'launch_fails:%'")["n"], 500)


class Trello:
    lists = LISTS

    def __init__(self):
        self.cards, self.checklists, self.calls = {}, {}, Counter()

    def resolve(self):
        self.calls["resolve"] += 1

    def create_card(self, list_name, name, desc=""):
        self.calls["create"] += 1
        cid = f"c{len(self.cards) + 1}"
        self.cards[cid] = {"id": cid, "idList": LISTS[list_name], "name": name, "desc": desc}
        return self.cards[cid]

    def get_card(self, cid):
        self.calls["get"] += 1
        return dict(self.cards[cid])

    def update_card(self, cid, name=None, desc=None):
        self.calls["update"] += 1
        self.cards[cid].update(name=name, desc=desc)

    def move_card(self, cid, list_name):
        self.calls["move"] += 1
        self.cards[cid]["idList"] = LISTS[list_name]

    def list_cards(self, list_name):
        self.calls["list"] += 1
        out = []
        for card in self.cards.values():
            if card["idList"] != LISTS[list_name] or card.get("closed"):
                continue
            card = dict(card)
            if list_name == "Your move":            # as the real client requests
                card["checklists"] = self._checklists(card["id"])
            out.append(card)
        return out

    def archive_card(self, cid):
        self.cards[cid]["closed"] = True

    def _checklists(self, cid):
        return [{"id": k, "name": v["name"],
                 "checkItems": [{"name": i, "state": "incomplete"} for i in v["items"]]}
                for k, v in self.checklists.items() if v["card"] == cid]

    def get_checklists(self, cid):
        self.calls["checklists"] += 1
        return self._checklists(cid)

    def create_checklist(self, cid, name):
        k = f"k{len(self.checklists) + 1}"
        self.checklists[k] = {"card": cid, "name": name, "items": []}
        return {"id": k}

    def add_check_item(self, cid, k, name, checked=False):
        self.checklists[k]["items"].append(name)

    def delete_checklist(self, cid, k):
        del self.checklists[k]


class Base(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.led = Ledger(":memory:", clock=lambda: self.now)
        self.addCleanup(self.led.close)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["x"] = {"repo": "x/y", "path": "/unused"}
        cfg["trello"] = {"board_id": "b", "key": "synthetic-key",
                         "token": "synthetic-token", "lists": dict(LISTS)}
        self.ctx = scheduler.Ctx(cfg, self.led)
        self.ctx.ping = mock.Mock()
        self.gh = mock.Mock()
        self.ctx._gh["x/y"] = self.gh


class Handoff(Base):
    def setUp(self):
        super().setUp()
        reg = mock.patch.object(redact, "_REGISTERED", set())
        reg.start()
        self.addCleanup(reg.stop)
        self.ctx.trello_client = self.trello = Trello()

    def tick(self):
        self.trello.calls.clear()
        handoff.reconcile(self.ctx, [{"name": "x"}])

    def ship_roots(self, numbers, steps=None):
        for n in numbers:
            self.led.upsert_item("x", n, state="shipped", title=f"T{n}", manual_steps=steps)

    def test_unchanged_cards_cost_no_per_card_calls(self):
        for count in (10, 200):
            with self.subTest(count=count):
                self.ship_roots(range(1, count + 1))
                self.tick()
                for n, card in enumerate(self.trello.cards.values()):
                    card["closed"] = n % 2 == 0          # archived by the monthly sweep
                self.tick()
                self.assertEqual(self.trello.calls["get"], 0)
                self.assertLessEqual(self.trello.calls["list"], 4)

    def test_unchanged_your_move_cards_do_not_refetch_checklists(self):
        self.ship_roots(range(1, 51), steps="1. Deploy it")
        self.tick()
        self.tick()
        self.assertEqual(self.trello.calls["checklists"], 0)
        self.assertEqual(self.trello.calls["get"], 0)

    def test_owner_move_is_still_seen(self):
        self.led.upsert_item("x", 1, state="needs_you", title="T", question="Q?")
        self.tick()
        self.trello.cards["c1"]["idList"] = LISTS["In flight"]
        self.tick()
        self.assertEqual(json.loads(self.led.get_kv("handoff:x#1"))["pin"], "In flight")


class Parents(Base):
    def setUp(self):
        super().setUp()
        self.rows = []
        self.gh.parent_issue_inventory.side_effect = lambda: self.rows
        self.gh.issue_body.return_value = "## Done when\n- [ ] Works"
        self.gh.issue_state.side_effect = lambda n: "OPEN"
        self.gh.sub_issues.return_value = []
        self.gh.issue_comments.return_value = []

    def add(self, count):
        for n in range(1, count + 1):
            self.led.upsert_item("x", n, state="parent")
            self.led.upsert_item("x", 1000 + n, state="ready", parent=n)
            for number in (n, 1000 + n):
                self.rows.append({"number": number, "state": "open", "body": "",
                                  "title": "t", "updated_at": "2026-12-01T00:00:00Z"})

    def tick(self):
        self.gh.issue_body.reset_mock()
        self.now += timedelta(minutes=6)
        sync.close_finished_parents(self.ctx, [{"name": "x"}])
        return {call.args[0] for call in self.gh.issue_body.call_args_list}

    def test_unchanged_parents_are_rechecked_a_few_at_a_time(self):
        self.add(40)
        self.assertEqual(len(self.tick()), 40)          # first sight of each
        seen = set()
        for _ in range(10):
            got = self.tick()
            self.assertEqual(len(got), sync.PARENT_RECHECKS)
            seen |= got
        self.assertEqual(len(seen), 40)                 # nobody is starved
        self.gh.issue_comments.assert_not_called()      # waiting parents need none

    def test_finished_parents_do_not_take_recheck_slots(self):
        self.add(12)
        self.tick()
        for n in range(1, 9):
            self.led.set_state("x", n, "done", "test")
        self.tick()                                     # drops their records
        self.assertEqual(self.tick(), {9, 10, 11, 12})

    def test_a_changed_child_is_evaluated_at_once(self):
        self.add(40)
        self.tick()
        next(r for r in self.rows if r["number"] == 1037)["updated_at"] = "2026-12-23T00:00:00Z"
        self.assertIn(37, self.tick())

    def test_failed_evaluation_is_retried_next_tick(self):
        self.add(20)
        self.gh.issue_body.side_effect = ValueError("offline")
        self.tick()
        self.assertEqual(len(self.tick()), 20)


class Workflows(Base):
    def setUp(self):
        super().setUp()
        self.gh.default_branch_settings.return_value = {"default_branch": "main"}
        self.gh.workflow_runs_for_branch.return_value = []
        self.gh.workflow_runs_for_commit.return_value = []
        self.gh.actions_run_jobs.return_value = []

    def watch(self, number, age_hours=48, project="x"):
        sha = f"{number:040x}"
        post_merge._register_workflows(self.ctx, project, number, {
            "mergeCommit": {"oid": sha}, "mergedAt": iso(NOW - timedelta(hours=age_hours))})
        return sha

    def tick(self):
        self.gh.workflow_runs_for_commit.reset_mock()
        post_merge._watch_workflows(self.ctx, "x", {})
        return self.gh.workflow_runs_for_commit.call_count

    def test_old_settled_watches_are_not_polled_every_tick(self):
        for number in range(1, 31):
            self.watch(number)
        self.assertEqual(self.tick(), 20)
        self.assertEqual(self.tick(), 10)               # the remainder, carried over
        self.assertEqual(self.tick(), 0)
        self.now += post_merge.WORKFLOW_RECHECK
        self.assertEqual(self.tick(), 20)

    @mock.patch("mahler.failures.report_post_merge")
    @mock.patch("mahler.post_merge._recover_workflow")
    def test_backed_off_failure_still_outranks_an_older_success(self, recover, report):
        old, new = self.watch(1), self.watch(2)
        runs = {sha: [{"id": n, "workflow_id": 7, "name": "CI", "head_sha": sha,
                       "head_branch": "main", "event": "push", "status": status,
                       "conclusion": conclusion}]
                for sha, n, status, conclusion in (
                    (old, 1, "in_progress", None), (new, 2, "completed", "failure"))}
        self.gh.workflow_runs_for_commit.side_effect = lambda sha: runs[sha]
        self.tick()
        runs[old][0].update(status="completed", conclusion="success")
        self.assertEqual(self.tick(), 1)                # only the unsettled one
        recover.assert_not_called()


class Ship(Base):
    def setUp(self):
        super().setUp()
        self.gh.open_prs.return_value = []
        self.gh.branch_sha.return_value = "a" * 40
        self.gh.base_checks.return_value = [
            {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}]
        self.gh.required_status_checks.return_value = []

    def tick(self):
        self.gh.open_prs.reset_mock()
        self.gh.base_checks.reset_mock()
        ship.ship(self.ctx, [{"name": "x"}])
        self.now += timedelta(minutes=8)

    def test_open_prs_are_listed_once_per_project_per_tick(self):
        self.tick()                                     # unowned scan is due too
        self.gh.open_prs.assert_called_once()

    def test_unchanged_green_base_is_not_rechecked_every_tick(self):
        calls = []
        for _ in range(5):
            self.tick()
            calls.append(self.gh.base_checks.call_count)
        self.assertLessEqual(sum(calls), 3, calls)
        self.gh.branch_sha.return_value = "b" * 40      # a new base commit
        self.tick()
        self.gh.base_checks.assert_called_once()

    def test_red_base_is_checked_every_tick(self):
        self.gh.base_checks.return_value = [
            {"name": "ci", "status": "IN_PROGRESS", "conclusion": ""}]
        for _ in range(4):
            self.tick()
            self.gh.base_checks.assert_called_once()

    def test_a_single_dependency_pr_needs_no_group_lookup(self):
        self.gh.open_prs.return_value = [{"number": 5, "headRefName": "dependabot/pip/a"}]
        ship._close_superseded_dependency_groups(self.ctx, "x", self.gh)
        self.gh.dependency_pr_view.assert_not_called()


if __name__ == "__main__":
    unittest.main()
