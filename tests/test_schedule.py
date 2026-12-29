"""Scheduler fairness (mahler#9): one global candidate list across projects,
builds before sorts when headroom is scarce, round-robin slots by project.

Everything runs against an in-memory Ledger with a dry-run context: no GitHub,
no subprocesses, and `platforms.available` is mocked so the tests don't depend
on which agent CLIs are installed on the machine.
"""

import copy
import json
import subprocess
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
import unittest
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from unittest import mock

import tests
from mahler import (config, no_change, platforms, presence, router, scheduler, ship,
                    ship_reserve, sync, tick, usage, waits)
from mahler.ledger import Ledger, RoutedLedger, iso, remote_lease_operation
from mahler.gh import GH, depends_of
from tests.test_ship import FakeGH

NOW = datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)


def proj(**over):
    pol = {"enabled": True, "repo": "x/y", "path": "/tmp/x", "hot_hold": False}
    pol.update(over)
    return pol


def mk_cfg(projects, total=2, max_runs=2):
    cfg = copy.deepcopy(config.DEFAULTS)
    cfg["concurrency"]["total"] = total
    for pc in cfg["platforms"].values():
        pc["max_runs"] = max_runs
    for name, pol in projects.items():
        cfg["projects"][name] = pol
    return cfg


def mk_ctx(projects, **kw):
    cfg = mk_cfg(projects, **kw)
    led = Ledger(":memory:", clock=lambda: NOW)
    # Not every caller closes its ledger; a leaked connection fails the strict runner
    # on CI (mahler#1997). Ledger.close is idempotent, so closing again is harmless.
    unittest.addModuleCleanup(led.close)
    ctx = scheduler.Ctx(cfg, led, dry_run=True)
    return ctx, led


def seed(led, **usage):
    """(5h, weekly) percentages per platform, sampled now, resetting later.
    Reset is 6h out: outside both burst lead windows (weekly_lead 5h,
    session_lead 60m) so the default test scenario is not in a burst."""
    later = iso(NOW + timedelta(hours=6))
    for name, (five, weekly) in usage.items():
        led.record_usage(name, "5h", five, later)
        led.record_usage(name, "weekly", weekly, later)


def item(led, project, number, state="ready", priority=2, age_minutes=0):
    led.upsert_item(project, number, state=state, priority=priority,
                    state_changed_at=iso(NOW - timedelta(minutes=age_minutes)),
                    sorted_at=iso(NOW - timedelta(days=1)) if state == "ready" else None)


def plan(ctx, led):
    """One schedule pass with platform availability faked to True."""
    with mock.patch.object(platforms, "available", return_value=True):
        tick.schedule(ctx, list(config.enabled_projects(ctx.cfg)))
    return [line for line in ctx.lines if ": would " in line]


def seed_burst(led, claude_pct=(85, 85), free_pct=(10, 10)):
    """Seed usage so a weekly burst window is active for claude (D23).
    Resets: 5h in 30min, weekly in 2h — both within burst leads.
    Free tiers reset 6h out (no burst for them)."""
    five_reset = iso(NOW + timedelta(minutes=30))
    weekly_reset = iso(NOW + timedelta(hours=2))
    for name in ("claude", "claude-opus"):
        led.record_usage(name, "5h", claude_pct[0], five_reset)
        led.record_usage(name, "weekly", claude_pct[1], weekly_reset)
    later6 = iso(NOW + timedelta(hours=6))
    for name in ("agy-claude", "agy-gemini"):
        led.record_usage(name, "5h", free_pct[0], later6)
        led.record_usage(name, "weekly", free_pct[1], later6)


class QueueOrderTests(unittest.TestCase):
    def test_explicit_rank_changes_the_next_build_without_bypassing_boost(self):
        ctx, led = mk_ctx({"a": proj(), "b": proj()}, total=1)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "a", 1, priority=1)
        item(led, "b", 2, priority=3)
        led.upsert_item("a", 1, queue_rank=1)
        led.upsert_item("b", 2, queue_rank=0)
        self.assertEqual(plan(ctx, led), ["b#2: would build on agy-claude"])
        ctx.lines.clear()
        led.start_priority_boost("a", "1h")
        self.assertEqual(plan(ctx, led), ["a#1: would build on agy-claude"])

    def test_ranked_lane_follows_owner_order_even_across_fairness_rounds(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=3), "b": proj(max_parallel=3)},
                          total=3, max_runs=3)
        seed(led, **{"agy-claude": (10, 10)})
        for project, number, rank in (("a", 1, 0), ("a", 2, 1), ("b", 3, 2)):
            item(led, project, number)
            led.upsert_item(project, number, queue_rank=rank)
        self.assertEqual(plan(ctx, led),
                         ["a#1: would build on agy-claude",
                          "a#2: would build on agy-claude",
                          "b#3: would build on agy-claude"])

    def test_console_sequence_matches_normal_scheduler_sequence(self):
        from mahler.console import state
        ctx, led = mk_ctx({"a": proj(max_parallel=3), "b": proj(max_parallel=3)},
                          total=3, max_runs=3)
        seed(led, **{"agy-claude": (10, 10)})
        for project, number, priority in (("a", 1, 1), ("a", 2, 2), ("b", 3, 3)):
            item(led, project, number, priority=priority)
        with mock.patch.object(platforms, "available", return_value=True):
            snapshot = state.build(ctx.cfg, led, section="backlog")
            attempted = plan(ctx, led)
        self.assertEqual([row["ref"] for row in snapshot["backlog_queue"]],
                         [line.split(":")[0] for line in attempted])

    def test_console_sequence_tracks_attempts_when_project_is_at_capacity(self):
        from mahler.console import state
        ctx, led = mk_ctx({"a": proj(max_parallel=1), "b": proj(max_parallel=3)},
                          total=3, max_runs=3)
        seed(led, **{"agy-claude": (10, 10)})
        for project, number, priority in (("a", 1, 1), ("a", 2, 2), ("b", 3, 3)):
            item(led, project, number, priority=priority)
        led.create_run(project="a", number=99, role="build", platform="agy-claude", epoch=1)
        attempted = []
        check = tick._check_eligible
        def record(ctx, project, role, item, schedule_state):
            attempted.append(f"{project['name']}#{item['number']}")
            return check(ctx, project, role, item, schedule_state)
        with mock.patch.object(platforms, "available", return_value=True):
            snapshot = state.build(ctx.cfg, led, section="backlog")
            with mock.patch.object(tick, "_check_eligible", side_effect=record):
                plan(ctx, led)
        self.assertEqual([row["ref"] for row in snapshot["backlog_queue"]], attempted)

    def test_console_moves_change_next_pick_and_reject_stale_snapshots(self):
        from mahler.console import actions, state
        for direction, target, expected_first in (("top", 2, "a#2"),
                                                   ("up", 3, "b#3"),
                                                   ("down", 1, "b#3")):
            with self.subTest(direction=direction):
                ctx, led = mk_ctx({"a": proj(max_parallel=3), "b": proj(max_parallel=3)},
                                  total=3, max_runs=3)
                seed(led, **{"agy-claude": (10, 10)})
                for project, number, priority in (("a", 1, 1), ("a", 2, 2), ("b", 3, 3)):
                    item(led, project, number, priority=priority)
                with mock.patch.object(platforms, "available", return_value=True):
                    before = state.build(ctx.cfg, led, section="backlog")["backlog_queue"]
                    lane = [[row["project"], row["number"]] for row in before]
                    target_project = "b" if target == 3 else "a"
                    body = {"project": target_project, "number": target, "direction": direction,
                            "order": lane}
                    actions.run(ctx.cfg, led, "queue_move", body)
                    after = state.build(ctx.cfg, led, section="backlog")["backlog_queue"]
                    self.assertEqual(after[0]["ref"], expected_first)
                    self.assertTrue(plan(ctx, led)[0].startswith(expected_first + ":"))
                    with self.assertRaises(actions.ActionError):
                        actions.run(ctx.cfg, led, "queue_move", body)

    def test_backlog_renders_one_ordered_list_with_controls(self):
        from mahler.console import page, state
        ctx, led = mk_ctx({"a": proj(), "b": proj()}, total=2, max_runs=2)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "a", 1, priority=1)
        item(led, "b", 2, priority=2)
        with mock.patch.object(platforms, "available", return_value=True):
            snapshot = state.build(ctx.cfg, led, section="backlog")
        for html in (page._d_backlog(snapshot), page._p_backlog(snapshot)):
            self.assertIn('data-backlog-filter="a"', html)
            self.assertIn('data-backlog-filter="b"', html)
            self.assertIn('data-act="queue_move"', html)
            self.assertIn('data-op="park"', html)
            self.assertIn('data-act="pause_project"', html)
            self.assertIn('data-act="priority_boost_start"', html)
            self.assertLess(html.index("a#1"), html.index("b#2"))

    def test_paused_project_remains_visible_but_cannot_be_launched(self):
        from mahler.console import actions, page, state
        ctx, led = mk_ctx({"a": proj(), "b": proj()}, total=2, max_runs=2)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "a", 1)
        item(led, "b", 2)
        actions.run(ctx.cfg, led, "pause_project", {"project": "a"})
        with mock.patch.object(platforms, "available", return_value=True):
            snapshot = state.build(ctx.cfg, led, section="backlog")
            self.assertEqual([row["ref"] for row in snapshot["backlog_queue"]], ["b#2"])
            self.assertEqual(plan(ctx, led), ["b#2: would build on agy-claude"])
        html = page._d_backlog(snapshot)
        self.assertIn('data-backlog-held="a#1"', html)
        self.assertIn("project paused", html)
        self.assertIn('data-act="resume_project"', html)
        actions.run(ctx.cfg, led, "resume_project", {"project": "a"})
        ctx.lines.clear()
        with mock.patch.object(platforms, "available", return_value=True):
            self.assertIn("a#1", [row["ref"] for row in
                                 state.build(ctx.cfg, led, section="backlog")["backlog_queue"]])

    def test_ineligible_work_discloses_its_actual_hold(self):
        from mahler.console import page, state
        ctx, led = mk_ctx({"a": proj()}, total=1)
        item(led, "a", 1)
        led.upsert_item("a", 1, sorted_at=iso(NOW))
        with mock.patch.object(platforms, "available", return_value=True):
            html = page._d_backlog(state.build(ctx.cfg, led, section="backlog"))
        self.assertIn('data-backlog-held="a#1"', html)
        self.assertIn("settling", html)

    def test_mixed_projects_follow_scheduler_with_boost_pause_and_background(self):
        from mahler.console import actions, page, state
        ctx, led = mk_ctx({"a": proj(max_parallel=3), "b": proj(max_parallel=3),
                           "background": proj(background=True, max_parallel=3)},
                          total=6, max_runs=6)
        ctx.cfg["scheduling"]["background_reserve_slots"] = 0
        seed(led, **{"agy-claude": (10, 10)})
        for project, number, priority, age in (
                ("a", 1, 1, 60), ("a", 2, 3, 10), ("b", 3, 2, 30),
                ("b", 4, 3, 20), ("background", 5, 1, 90)):
            item(led, project, number, priority=priority, age_minutes=age)
        with mock.patch.object(platforms, "available", return_value=True):
            def matches():
                snapshot = state.build(ctx.cfg, led, section="backlog")
                attempted = []
                tick.schedule(ctx, list(config.enabled_projects(ctx.cfg)),
                              visit=lambda candidate: attempted.append(
                                  f"{candidate[0]['name']}#{candidate[2]['number']}"))
                self.assertEqual([row["ref"] for row in snapshot["backlog_queue"]], attempted)
                return snapshot

            first = matches()
            self.assertEqual(first["backlog_queue"][-1]["ref"], "background#5")
            led.start_priority_boost("b", "1h")
            self.assertEqual(matches()["backlog_queue"][0]["project"], "b")
            actions.run(ctx.cfg, led, "pause_project", {"project": "b"})
            self.assertNotIn("b", [row["project"] for row in matches()["backlog_queue"]])
            actions.run(ctx.cfg, led, "resume_project", {"project": "b"})
            self.assertEqual(matches()["backlog_queue"][0]["project"], "b")
            for _ in range(10):
                start = time.perf_counter()
                page.app(state.build(ctx.cfg, led, section="backlog"), view="backlog")
                self.assertLess(time.perf_counter() - start, 1.0)

    def test_queued_park_holds_work_undo_and_stale_apply(self):
        from mahler.console import actions, outbox
        ctx, led = mk_ctx({"a": proj()}, total=1)
        item(led, "a", 1)
        seed(led, **{"agy-claude": (10, 10)})
        body = {"project": "a", "number": 1, "op": "park", "expect": "ready"}
        action_id = actions.run(ctx.cfg, led, "attention", body)["id"]
        self.assertEqual(plan(ctx, led), [])
        led.claim_action(action_id)             # an interrupted park still holds the item
        self.assertEqual(plan(ctx, led), [])
        led.con.execute("UPDATE console_actions SET status='pending'")
        from mahler.console import page, state
        snapshot = state.build(ctx.cfg, led, section="backlog")
        self.assertIn(f'data-id="{action_id}"', page._d_backlog(snapshot))
        self.assertIn('data-act="attention_undo"', page._d_backlog(snapshot))
        actions.run(ctx.cfg, led, "attention_undo", {"id": action_id})
        self.assertEqual(plan(ctx, led), ["a#1: would build on agy-claude"])
        action_id = actions.run(ctx.cfg, led, "attention", body)["id"]
        row = led.q1("SELECT * FROM console_actions WHERE id=?", (action_id,))
        led.clock = lambda: NOW + timedelta(seconds=1)
        led.set_state("a", 1, "working")
        self.assertEqual(outbox.attention(ctx, row, json.loads(row["payload"]))[0], "skipped")
        led.finish_action(action_id, "skipped")
        led.clock = lambda: NOW + timedelta(seconds=2)
        led.set_state("a", 1, "ready")
        action_id = actions.run(ctx.cfg, led, "attention", body)["id"]
        row = led.q1("SELECT * FROM console_actions WHERE id=?", (action_id,))
        self.assertEqual(outbox.attention(ctx, row, json.loads(row["payload"]))[0], "done")
        self.assertEqual(led.item("a", 1)["state"], "parked")


class DependencyTests(unittest.TestCase):
    def setup_dependencies(self, body, extra=None):
        projects = {"a": proj(repo="mkny13/mahler"),
                    "ground": proj(repo="mkny13/groundwork"),
                    "tour": proj(repo="mkny13/couch-tour")}
        projects.update(extra or {})
        ctx, led = mk_ctx(projects)
        self.addCleanup(led.close)
        item(led, "a", 292)
        led.upsert_item("a", 292, depends=json.dumps(depends_of(body)))
        seed(led, **{"agy-claude": (10, 10)})
        return ctx, led

    def test_cross_repo_build_waits_for_both_target_issues(self):
        ctx, led = self.setup_dependencies(
            "Depends on: mkny13/groundwork#125, couch-tour#258")
        item(led, "a", 125, state="done")
        item(led, "a", 258, state="done")
        item(led, "ground", 125, state="parked")
        item(led, "tour", 258, state="verifying")
        self.assertEqual(plan(ctx, led), [])
        self.assertEqual(ctx.holds[0]["on"], [
            {"repo": "mkny13/groundwork", "number": 125},
            {"repo": "couch-tour", "number": 258}])
        led.set_state("ground", 125, "done", "test")
        self.assertEqual(plan(ctx, led), [])
        led.set_state("tour", 258, "done", "test")
        self.assertEqual(plan(ctx, led), ["a#292: would build on agy-claude"])

    def test_shipped_dependency_unblocks_before_uat(self):
        """Merged work satisfies dependents; UAT never gates the next build (mahler#683)."""
        ctx, led = self.setup_dependencies("Depends on: #125")
        item(led, "a", 125, state="verifying")
        self.assertEqual(plan(ctx, led), [])
        led.set_state("a", 125, "shipped", "test")
        self.assertEqual(plan(ctx, led), ["a#292: would build on agy-claude"])

    def test_target_closed_unbuilt_keeps_its_dependent_held(self):
        for ref, target in (("#125", "a"), ("mkny13/groundwork#125", "ground")):
            for reason in ("not_planned", "duplicate"):
                with self.subTest(ref=ref, reason=reason):
                    ctx, led = self.setup_dependencies("Depends on: " + ref)
                    item(led, target, 125, state="done")
                    led.record_close_reason(target, 125, reason)
                    self.assertEqual(plan(ctx, led), [])
                    self.assertEqual([(h["kind"], h["number"], h["on"]) for h in ctx.holds],
                                     [("deps", 292, depends_of("Depends on: " + ref))])
                    led.set_state(target, 125, "ready", "reopened")
                    self.assertEqual(plan(ctx, led)[-1:], [f"{target}#125: would build on agy-claude"])
                    led.set_state(target, 125, "shipped", "test")
                    self.assertEqual(plan(ctx, led)[-1:], ["a#292: would build on agy-claude"])

    def closed_blocker_pings(self, ctx):
        with mock.patch.object(ctx, "ping", return_value=True) as ping:
            tick.notify_closed_blockers(ctx)
            tick.notify_closed_blockers(ctx)
        return ping.call_args_list

    def test_closed_blocker_ping_names_every_dependent_once(self):
        ctx, led = self.setup_dependencies("Depends on: mkny13/groundwork#125",
                                           {"off": proj(repo="mkny13/off", enabled=False)})
        ctx.dry_run = False
        led.upsert_item("a", 292, sorted_at=iso(NOW))                      # still settling
        led.set_kv(config.project_pause_key("tour"), "1")                  # paused project
        for project, number, state, deps in (
                ("tour", 7, "needs_you", [{"repo": "groundwork", "number": 125}]),
                ("ground", 8, "inbox", [125, {"repo": "mkny13/groundwork", "number": 125}]),
                ("ground", 9, "shipped", [125]), ("ground", 10, "done", [125]),
                ("ground", 11, "ready", [126]), ("ground", 12, "ready", [127]),
                ("off", 13, "ready", [{"repo": "groundwork", "number": 125}])):
            led.upsert_item(project, number, state=state, depends=json.dumps(deps))
        for number, reason in ((125, "not_planned"), (126, "completed"), (128, "duplicate")):
            led.upsert_item("ground", number, state="done")
            led.record_close_reason("ground", number, reason)
        call, = self.closed_blocker_pings(ctx)
        title, message = call.args
        self.assertEqual(title, "ground#125 closed as not planned, but others depend on it")
        self.assertIn("Waiting on it: a#292, ground#8, tour#7.", message)
        self.assertIn("remove the dependency, or reopen ground#125 and finish it", message)
        self.assertEqual((call.kwargs["project"], call.kwargs["number"]), ("ground", 125))
        # A configured board drops card pings, and nothing on it shows this hold.
        self.assertFalse(call.kwargs["card"])
        # 128 had nothing waiting on it, so its one ping is still to come.
        led.upsert_item("ground", 14, state="ready", depends="[128]")
        call, = self.closed_blocker_pings(ctx)
        self.assertIn("ground#128 closed as duplicate", call.args[0])

    def test_closed_blocker_ping_names_go_for_a_wait_only_a_run_reported(self):
        """Such an issue has no dependency line to remove (mahler#2446)."""
        ctx, led = self.setup_dependencies("")
        ctx.dry_run = False
        led.upsert_item("a", 125, state="done")
        led.record_close_reason("a", 125, "duplicate")
        led.upsert_item("a", 292, depends="[125]")
        led.set_kv("blocked-deps:a#292", "[125]")
        call, = self.closed_blocker_pings(ctx)
        self.assertIn("comment /mahler go on a#292", call.args[1])
        self.assertIn("or reopen a#125 and finish it", call.args[1])
        self.assertNotIn("remove the dependency", call.args[1])
        # Named in the issue as well, or by another issue: both remedies apply.
        led.set_kv("dep_closed_ping:a:125", None)
        led.upsert_item("a", 293, state="ready", depends="[125]", issue_body="Depends on: #125")
        led.set_kv("blocked-deps:a#293", "[125]")
        call, = self.closed_blocker_pings(ctx)
        self.assertIn("remove the dependency from a#293, comment /mahler go on a#292", call.args[1])

    def test_closed_blocker_ping_waits_for_a_real_tick_and_survives_a_pause(self):
        ctx, led = self.setup_dependencies("Depends on: #125")
        item(led, "a", 125, state="done")
        led.record_close_reason("a", 125, "duplicate")
        self.assertEqual(self.closed_blocker_pings(ctx), [])
        self.assertIsNone(led.get_kv("dep_closed_ping:a:125"))
        ctx.dry_run = False
        led.set_kv("paused", "1")
        with ExitStack() as stack:
            for name in ("compute_burst", "watchdog", "sync", "expire", "close_finished_parents",
                         "ship", "digest.maybe_send", "janitor.maybe_run", "atlas.maybe_scan",
                         "backup.run_ledger", "mirror_labels", "_project_ok"):
                stack.enter_context(mock.patch("mahler.scheduler." + name))
            stack.enter_context(mock.patch("mahler.github_wait_status.reconcile"))
            stack.enter_context(mock.patch.object(ctx, "gh", side_effect=AssertionError("GitHub")))
            stack.enter_context(mock.patch("mahler.host_pressure.os.getloadavg",
                                           return_value=(999999, 999999, 999999)))
            stack.enter_context(mock.patch("mahler.scheduler.host_pressure.evaluate"))
            ping = stack.enter_context(mock.patch.object(ctx, "ping", return_value=True))
            scheduler.tick(ctx)
        self.assertEqual([c.args[0] for c in ping.call_args_list],
                         ["a#125 closed as duplicate, but others depend on it"])

    def test_qualified_shipped_dependency_unblocks(self):
        ctx, led = self.setup_dependencies("Depends on: mkny13/groundwork#125")
        item(led, "ground", 125, state="verifying")
        self.assertEqual(plan(ctx, led), [])
        led.set_state("ground", 125, "shipped", "test")
        self.assertEqual(plan(ctx, led), ["a#292: would build on agy-claude"])

    def test_native_cross_repo_blocker_stays_blocked_until_target_done(self):
        """A native other/repo#12 blocker is not local #12 (mahler#2365)."""
        ctx, led = self.setup_dependencies("", {"other": proj(repo="other/repo")})
        client = GH("mkny13/mahler")
        with mock.patch.object(client, "_gh", return_value=json.dumps({"blockedBy": {"nodes": [
                {"number": 12, "url": "https://github.com/other/repo/issues/12"}]}})):
            led.upsert_item("a", 292, depends=json.dumps(client.blocked_by_of(292)))
        item(led, "a", 12, state="done")
        item(led, "other", 12, state="parked")
        self.assertEqual(plan(ctx, led), [])
        self.assertEqual(ctx.holds[0]["on"], [{"repo": "other/repo", "number": 12}])
        led.set_state("other", 12, "done", "test")
        self.assertEqual(plan(ctx, led), ["a#292: would build on agy-claude"])

    def test_unknown_disabled_and_ambiguous_refs_remain_blocked(self):
        for ref, extra in [
            ("unknown/groundwork#125", {}),
            ("missing#125", {}),
            ("mkny13/groundwork#125", {"ground": proj(
                repo="mkny13/groundwork", enabled=False)}),
            ("groundwork#125", {"other": proj(repo="else/groundwork")}),
        ]:
            with self.subTest(ref=ref, extra=extra):
                ctx, led = self.setup_dependencies("Depends on: " + ref, extra)
                for name in ("a", "ground", "other"):
                    item(led, name, 125, state="done")
                self.assertEqual(plan(ctx, led), [])
                self.assertEqual(ctx.holds[0]["on"], depends_of("Depends on: " + ref))

    def test_bare_dependency_only_uses_current_project(self):
        ctx, led = self.setup_dependencies("Depends on: #125")
        item(led, "ground", 125, state="done")
        self.assertEqual(plan(ctx, led), [])
        item(led, "a", 125, state="done")
        self.assertEqual(plan(ctx, led), ["a#292: would build on agy-claude"])

    def test_qualified_local_ref_and_case_insensitive_matching(self):
        ctx, led = self.setup_dependencies("Depends on: MKNY13/MAHLER#125")
        self.assertEqual(plan(ctx, led), [])
        item(led, "a", 125, state="done")
        self.assertEqual(plan(ctx, led), ["a#292: would build on agy-claude"])

    def test_disabled_duplicate_does_not_make_shorthand_ambiguous(self):
        ctx, led = self.setup_dependencies("Depends on: groundwork#125", {
            "other": proj(repo="else/groundwork", enabled=False)})
        item(led, "ground", 125, state="done")
        self.assertEqual(plan(ctx, led), ["a#292: would build on agy-claude"])

    def test_cycle_members_are_held_without_mutation_and_excluded_from_candidates(self):
        cfg = mk_cfg({
            "aa": proj(repo="owner/aa"),
            "bb": proj(repo="owner/bb"),
        })
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        ctx = scheduler.Ctx(cfg, led, dry_run=False)
        cycles = {
            ("aa", 1): [2], ("aa", 2): [1],
            ("aa", 3): [4], ("aa", 4): [3],
            ("aa", 5): [{"repo": "owner/bb", "number": 6}],
            ("bb", 6): [{"repo": "owner/aa", "number": 5}],
            ("aa", 7): [], ("aa", 8): [7],
            ("aa", 9): [9],
            ("aa", 10): [11], ("aa", 11): [10, 12], ("aa", 12): [11],
        }
        for (project, number), deps in cycles.items():
            state = "inbox" if number in (4, 8) or (project, number) == ("bb", 6) else "ready"
            item(led, project, number, state=state)
            led.upsert_item(project, number, depends=json.dumps(deps))
        led.upsert_item("aa", 8, parent=7)
        item(led, "aa", 13)
        led.upsert_item("aa", 13, depends="[1]")
        item(led, "aa", 14)

        before = {
            (project, number): (
                led.item(project, number)["state"],
                led.item(project, number)["question"],
                led.item(project, number)["depends"],
                led.lease(project, number),
            )
            for project, number in [*cycles, ("aa", 13), ("aa", 14)]
        }
        detected = sync._dependency_cycle_components(
            sync._dependency_graph(led, config.enabled_projects(cfg)))
        expected = {
            frozenset({("aa", 1), ("aa", 2)}),
            frozenset({("aa", 3), ("aa", 4)}),
            frozenset({("aa", 5), ("bb", 6)}),
            frozenset({("aa", 7), ("aa", 8)}),
            frozenset({("aa", 9)}),
            frozenset({("aa", 10), ("aa", 11), ("aa", 12)}),
        }
        self.assertEqual({frozenset(component) for component in detected}, expected)

        with mock.patch.object(ctx, "ping") as ping:
            work = tick._candidates(ctx, config.enabled_projects(cfg))
            ping.assert_not_called()
        held = {(hold["project"], hold["number"]) for hold in ctx.holds
                if hold["kind"] == "cycle_detected"}
        expected_members = set().union(*expected)
        self.assertEqual(held, expected_members)
        for hold in (hold for hold in ctx.holds if hold["kind"] == "cycle_detected"):
            node = (hold["project"], hold["number"])
            component = next(component for component in expected if node in component)
            self.assertEqual(set(hold["on"]), {
                f"{project}#{number}" for project, number in component
            })
        candidates = {(project["name"], candidate["number"])
                      for project, _role, candidate in work}
        self.assertTrue(expected_members.isdisjoint(candidates))
        self.assertIn(("aa", 14), candidates)
        self.assertNotIn(("aa", 13), held)
        self.assertNotIn(("aa", 13), candidates)
        self.assertEqual(before, {
            (project, number): (
                led.item(project, number)["state"],
                led.item(project, number)["question"],
                led.item(project, number)["depends"],
                led.lease(project, number),
            )
            for project, number in [*cycles, ("aa", 13), ("aa", 14)]
        })

        led.upsert_item("aa", 2, depends="[]")
        ctx.holds.clear()
        tick._candidates(ctx, config.enabled_projects(cfg))
        remaining_holds = {(hold["project"], hold["number"])
                           for hold in ctx.holds if hold["kind"] == "cycle_detected"}
        self.assertTrue({("aa", 1), ("aa", 2)}.isdisjoint(remaining_holds))


class RemoteLeaseFailureTests(unittest.TestCase):
    def test_unreachable_canonical_host_skips_project_without_starting(self):
        cfg = mk_cfg({"a": proj(remote_ledger={"host": "mini.example"})})
        local = Ledger(":memory:", clock=lambda: NOW)
        item(local, "a", 1, age_minutes=20)
        seed(local, **{"agy-claude": (10, 10)})

        def failed(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 255, "", "unreachable")

        led = RoutedLedger(local, cfg, run=failed)
        ctx = scheduler.Ctx(cfg, led, dry_run=True)
        with mock.patch.object(platforms, "available", return_value=True), \
                mock.patch.object(tick, "start") as start:
            tick.schedule(ctx, list(config.enabled_projects(cfg)))
        start.assert_not_called()
        self.assertIn("canonical lease host unavailable — project skipped this tick",
                      "\n".join(ctx.lines))


class BurstScheduleTests(unittest.TestCase):
    """D23: burst before a Claude window resets — use the expiring reserve."""

    def test_burst_picks_claude_for_build(self):
        """During a burst, Claude builds first — its quota is expiring."""
        ctx, led = mk_ctx({"a": proj()}, total=1)
        seed_burst(led)  # claude 85%: hard normally, ok under burst soft 90
        item(led, "a", 1, age_minutes=10)
        self.assertEqual(plan(ctx, led), ["a#1: would build on claude"])
        self.assertTrue(any("burst" in l for l in ctx.lines))

    def test_no_burst_picks_free_tier_first(self):
        """Outside a burst, free tiers build before Claude (D8 reserve)."""
        ctx, led = mk_ctx({"a": proj()}, total=1)
        seed(led, **{"claude": (85, 85), "agy-claude": (10, 10)})
        item(led, "a", 1, age_minutes=10)
        self.assertEqual(plan(ctx, led), ["a#1: would build on agy-claude"])
        self.assertFalse(any("burst" in l for l in ctx.lines))

    def test_burst_suppressed_by_human_claude_flag(self):
        """5h usage rose while no Claude run was live → defer burst."""
        ctx, led = mk_ctx({"a": proj()}, total=1)
        seed_burst(led)
        led.set_kv("human:claude", iso(NOW))  # recent human usage signal
        item(led, "a", 1, age_minutes=10)
        self.assertEqual(plan(ctx, led), ["a#1: would build on agy-claude"])
        self.assertTrue(any("deferring" in l for l in ctx.lines))

    def test_burst_suppressed_by_transcript_activity(self):
        """Recent Claude Code transcript activity suppresses the burst."""
        ctx, led = mk_ctx({"a": proj()}, total=1)
        seed_burst(led)
        with mock.patch.object(presence, "human_claude_groups", return_value={"claude"}):
            item(led, "a", 1, age_minutes=10)
            lines = plan(ctx, led)
        self.assertEqual(lines, ["a#1: would build on agy-claude"])

    def test_burst_lets_claude_continue_past_normal_hard_line(self):
        """A running Claude run at 85% (normally hard) is not stopped mid-burst."""
        ctx, led = mk_ctx({"a": proj()}, total=1)
        seed_burst(led)
        usage.compute_burst(ctx, list(config.enabled_projects(ctx.cfg)))
        self.assertIsNotNone(ctx.burst_lines)  # burst detected and not suppressed
        pconf = config.DEFAULTS["platforms"]["claude"]
        # 85% is normally hard (>= 70)
        self.assertEqual(router.usage_state(led, "claude", pconf)[0], "hard")
        # 85% with burst lines (hard 97) → ok, run can continue
        self.assertEqual(router.usage_state(led, "claude", pconf,
                                            burst_lines=ctx.burst_lines)[0], "ok")

    def test_burst_pick_skips_exhausted_claude(self):
        """If Claude is already at 98% (hard even under burst), fall to free tiers."""
        ctx, led = mk_ctx({"a": proj()}, total=1)
        seed_burst(led, claude_pct=(98, 98))
        item(led, "a", 1, age_minutes=10)
        self.assertEqual(plan(ctx, led), ["a#1: would build on agy-claude"])

    def test_burst_disabled_turns_off_burst(self):
        """enabled = false → no burst, no burst note."""
        ctx, led = mk_ctx({"a": proj()}, total=1)
        ctx.cfg["burst"]["enabled"] = False
        seed_burst(led)
        item(led, "a", 1, age_minutes=10)
        self.assertEqual(plan(ctx, led), ["a#1: would build on agy-claude"])
        self.assertFalse(any("burst" in l for l in ctx.lines))


class DesignRoleTests(unittest.TestCase):
    def test_design_routes_through_plan_but_records_design_identity(self):
        self.enterContext(mock.patch.object(platforms, "available", return_value=True))
        ctx, led = mk_ctx({"a": proj(routing={
            "sort": ["agy-claude"], "plan": ["claude-opus"],
            "build": ["cline-free"],
        })})
        self.addCleanup(led.close)
        seed(led, **{"claude-opus": (10, 10), "agy-claude": (10, 10)})
        project = config.project_policy(ctx.cfg, "a")
        item = {"project": "a", "number": 714, "title": "Design result", "labels": "[]",
                "attempts": 0,
                "pr": 42, "branch": "mahler/714-design"}
        schedule_state = tick._init_schedule_state(ctx, [project])
        platform, _, _ = tick._route(ctx, project, "design", item, schedule_state)
        self.assertEqual(platform, "claude-opus")
        direct, _ = router.pick_for_project(ctx.cfg, led, project, "design", size="m")
        self.assertEqual(direct, "claude-opus")

        platform_cfg = ctx.cfg["platforms"]["claude-opus"]
        platform_cfg.update(sort_model="planning-model", build_model="builder-model",
                            sort_effort="high")
        led.upsert_item("a", 714, title=item["title"], state="working",
                        pr=42, branch=item["branch"])
        prep = {"run_dir": "/tmp/design-run", "worktree": "/tmp/design-wt",
                "branch": item["branch"], "base_ref": "origin/mahler/714-design",
                "replayed": False, "kept": None, "head_sha": "a" * 40}
        with mock.patch.object(tick.runner, "prepare", return_value=prep), \
                mock.patch.object(tick.runner, "launch",
                                  return_value={"pid": 123, "worktree": prep["worktree"],
                                                "branch": item["branch"], "base_ref": prep["base_ref"],
                                                "log_path": "/tmp/design.log",
                                                "status_path": "/tmp/design.exit"}):
            self.assertTrue(tick.start(ctx, "a", item, "design", platform,
                                       context="complete prior findings"))
        run = led.last_run("a", 714)
        self.assertEqual(run["role"], "design")
        self.assertEqual(run["routing_role"], "plan")
        self.assertEqual(run["model"], "planning-model")
        self.assertEqual(run["effort"], "high")
        saved = json.loads(led.get_kv(f"designinput:a#714:42:{run['id']}"))
        self.assertEqual(saved, {"head": "a" * 40, "evidence": "complete prior findings"})


class FairnessTests(unittest.TestCase):
    def test_opted_in_codex_route_is_scheduled(self):
        ctx, led = mk_ctx({"a": proj()}, total=1)
        ctx.cfg["routing"]["build"] = ["codex"]
        seed(led, codex=(10, 10))
        item(led, "a", 1, age_minutes=10)
        self.assertEqual(plan(ctx, led), ["a#1: would build on codex"])

    def test_round_robin_across_projects(self):
        """Three items in project a and one newer in project b, three slots:
        b's item is not left waiting behind a's whole queue."""
        ctx, led = mk_ctx({"a": proj(max_parallel=3), "b": proj(max_parallel=3)},
                          total=3, max_runs=3)
        seed(led, **{p: (10, 10) for p in ("claude", "agy-claude", "agy-gemini")})
        item(led, "a", 1, age_minutes=30)
        item(led, "b", 7, age_minutes=25)
        item(led, "a", 2, age_minutes=20)
        item(led, "a", 3, age_minutes=10)
        self.assertEqual(plan(ctx, led),
                         ["a#1: would build on agy-claude",
                          "b#7: would build on agy-claude",
                          "a#2: would build on agy-claude"])

    def test_builds_beat_sorts_when_one_platform_is_left(self):
        """The live failure (mahler#9): one free builder, an older inbox sort
        and a younger ready build — the build gets the slot, not the sort."""
        ctx, led = mk_ctx({"a": proj()}, total=1)
        seed(led, **{"claude": (75, 85), "agy-claude": (95, 95), "agy-gemini": (10, 10)})
        item(led, "a", 1, state="inbox", age_minutes=60)
        item(led, "a", 2, age_minutes=10)          # younger than the sort
        self.assertEqual(plan(ctx, led),
                         ["a#2: would build on agy-gemini"])

    def test_sorts_are_not_deferred_when_headroom_is_plenty(self):
        """With room everywhere the tiebreak is age again: the older sort
        still goes first."""
        # This is a fairness test, so keep deterministic D33 exploration from
        # changing which otherwise-equivalent sort platform is selected.
        ctx, led = mk_ctx({"a": proj(max_parallel=2, explore=False)}, total=2, max_runs=2)
        seed(led, **{p: (10, 10) for p in ("claude", "agy-claude", "agy-gemini")})
        item(led, "a", 1, state="inbox", age_minutes=60)
        item(led, "a", 2, age_minutes=10)
        self.assertEqual(plan(ctx, led),
                         ["a#1: would sort on claude",
                          "a#2: would build on agy-claude"])

    def test_pinned_inbox_sort_uses_the_pin(self):
        """A platform pin on an inbox issue routes the sort to that platform."""
        ctx, led = mk_ctx({"a": proj()}, total=1)
        seed(led, **{"agy-claude": (10, 10), "claude": (10, 10)})
        led.upsert_item("a", 1, state="inbox", priority=2, pin="agy-claude",
                        state_changed_at=iso(NOW - timedelta(minutes=60)))
        self.assertEqual(plan(ctx, led), ["a#1: would sort on agy-claude"])

    def test_pinned_plan_sort_still_uses_the_pin(self):
        """A platform pin on a planning item overrides the default plan route."""
        ctx, led = mk_ctx({"a": proj()}, total=1)
        seed(led, **{"agy-claude": (10, 10), "claude-opus": (10, 10)})
        led.upsert_item("a", 1, state="inbox", priority=2, pin="agy-claude",
                        labels='["size:l"]',
                        state_changed_at=iso(NOW - timedelta(minutes=60)))
        self.assertEqual(plan(ctx, led), ["a#1: would sort on agy-claude"])

    def test_priority_comes_first_across_projects(self):
        ctx, led = mk_ctx({"a": proj(), "b": proj()}, total=1)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "a", 1, age_minutes=60)                    # default priority 2
        item(led, "b", 9, priority=1, age_minutes=10)        # p1, but newer
        self.assertEqual(plan(ctx, led),
                         ["b#9: would build on agy-claude"])

    def test_max_parallel_still_applies(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=1), "b": proj()}, total=4, max_runs=2)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "a", 1, age_minutes=30)
        item(led, "b", 5, age_minutes=20)
        item(led, "a", 2, age_minutes=10)
        self.assertEqual(plan(ctx, led),
                         ["a#1: would build on agy-claude",
                          "b#5: would build on agy-claude"])
        self.assertIn("a: at capacity (1 running or planned)", ctx.lines)

    def _live_run(self, led, number, role, state, platform):
        """A running run holding its lease as `tick.start` claims it: sorts
        take no project build slot (D19)."""
        led.upsert_item("a", number, state=state, priority=2)
        run_id = led.create_run(project="a", number=number, role=role,
                                platform=platform, epoch=0)
        lease, _ = led.claim("a", number, f"run:{run_id}", "auto", 60, platform=platform,
                             run_id=run_id, capacity=role != "sort")
        self.assertIsNotNone(lease)

    def test_live_sort_does_not_block_a_build(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=1, explore=False)}, total=2)
        seed(led, **{"agy-claude": (10, 10), "claude": (10, 10)})
        self._live_run(led, 1, "sort", "inbox", "claude")
        item(led, "a", 2, age_minutes=10)
        self.assertEqual(plan(ctx, led), ["a#2: would build on agy-claude"])

    def test_live_build_does_not_block_a_sort(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=1, explore=False)}, total=2)
        seed(led, **{"agy-claude": (10, 10), "claude": (10, 10)})
        self._live_run(led, 1, "build", "working", "agy-claude")
        item(led, "a", 2, state="inbox", age_minutes=10)
        self.assertEqual(plan(ctx, led), ["a#2: would sort on claude"])

    def test_sort_and_build_start_in_the_same_tick(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=1, explore=False)}, total=2)
        seed(led, **{p: (10, 10) for p in ("claude", "agy-claude", "agy-gemini")})
        item(led, "a", 1, state="inbox", age_minutes=60)
        item(led, "a", 2, age_minutes=10)
        self.assertEqual(plan(ctx, led),
                         ["a#1: would sort on claude",
                          "a#2: would build on agy-claude"])

    def test_unmerged_change_holds_the_build_slot(self):
        """The live failure (mahler#27): with max_parallel 1, three builds ran
        back to back while none had merged, each on a base missing the others."""
        ctx, led = mk_ctx({"a": proj(max_parallel=1), "b": proj()}, total=4, max_runs=2)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "a", 1, state="verifying", age_minutes=40)
        item(led, "a", 2, age_minutes=30)
        item(led, "b", 5, age_minutes=20)
        self.assertEqual(plan(ctx, led), ["b#5: would build on agy-claude"])
        self.assertIn("a: builds wait — 1 finished change(s) not merged yet", ctx.lines)

    def test_unmerged_change_does_not_hold_sorts(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=1)}, total=2, max_runs=2)
        seed(led, **{p: (10, 10) for p in ("claude", "agy-claude", "agy-gemini")})
        item(led, "a", 1, state="verifying", age_minutes=40)
        item(led, "a", 2, age_minutes=30)
        item(led, "a", 3, state="inbox", age_minutes=20)
        self.assertEqual(plan(ctx, led), ["a#3: would sort on claude"])

    def test_room_beside_an_unmerged_change(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=2)}, total=2, max_runs=2)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "a", 1, state="verifying", age_minutes=40)
        item(led, "a", 2, age_minutes=30)
        item(led, "a", 3, age_minutes=20)
        self.assertEqual(plan(ctx, led), ["a#2: would build on agy-claude"])

    def test_per_platform_max_runs_still_applies(self):
        ctx, led = mk_ctx({"a": proj(), "b": proj()}, total=4, max_runs=1)
        seed(led, **{"agy-claude": (10, 10), "agy-gemini": (10, 10)})
        item(led, "a", 1, age_minutes=30)
        item(led, "b", 5, age_minutes=20)
        self.assertEqual(plan(ctx, led),
                         ["a#1: would build on agy-claude",
                          "b#5: would build on agy-gemini"])

    def test_settle_and_dependencies_still_gate_builds(self):
        ctx, led = mk_ctx({"a": proj()}, total=4, max_runs=4)
        seed(led, **{"agy-claude": (10, 10)})
        led.upsert_item("a", 1, state="ready", priority=2,          # freshly sorted
                        state_changed_at=iso(NOW), sorted_at=iso(NOW))
        led.upsert_item("a", 2, state="ready", state_changed_at=iso(NOW),
                        sorted_at=iso(NOW - timedelta(days=1)), depends="[3]")
        item(led, "a", 4, age_minutes=10)
        self.assertEqual(plan(ctx, led),
                         ["a#4: would build on agy-claude"])

    def test_mahler_project_prioritized_over_other_projects_all_else_equal(self):
        """All else being equal (same priority, both builds), mahler work is
        prioritized over other projects even if the other project has older items."""
        ctx, led = mk_ctx({"other": proj(), "mahler": proj()}, total=1)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "other", 1, priority=2, age_minutes=60)   # older item in other project
        item(led, "mahler", 42, priority=2, age_minutes=10)  # younger item in mahler
        self.assertEqual(plan(ctx, led),
                         ["mahler#42: would build on agy-claude"])

    def test_higher_priority_in_other_project_still_beats_mahler(self):
        """When not equal (p1 vs p2), issue priority still wins."""
        ctx, led = mk_ctx({"other": proj(), "mahler": proj()}, total=1)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "other", 1, priority=1, age_minutes=10)   # p1 in other project
        item(led, "mahler", 42, priority=2, age_minutes=60)  # p2 in mahler
        self.assertEqual(plan(ctx, led),
                         ["other#1: would build on agy-claude"])

    def test_custom_priority_projects_configuration(self):
        ctx, led = mk_ctx({"other": proj(), "mahler": proj(), "custom": proj()}, total=1)
        ctx.cfg["scheduling"]["priority_projects"] = ["custom", "mahler"]
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "other", 1, priority=2, age_minutes=60)
        item(led, "mahler", 2, priority=2, age_minutes=40)
        item(led, "custom", 3, priority=2, age_minutes=10)
        self.assertEqual(plan(ctx, led),
                         ["custom#3: would build on agy-claude"])

    def test_boost_precedes_priority_labels_and_static_priority_projects(self):
        ctx, led = mk_ctx({"boosted": proj(), "p1": proj(), "custom": proj()}, total=1)
        ctx.cfg["scheduling"]["priority_projects"] = ["custom", "boosted"]
        led.start_priority_boost("boosted", "1h")
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "boosted", 1, priority=3, age_minutes=60)
        item(led, "p1", 2, priority=1, age_minutes=50)
        item(led, "custom", 3, priority=2, age_minutes=40)
        self.assertEqual(plan(ctx, led), ["boosted#1: would build on agy-claude"])

    def test_boost_does_not_bypass_project_capacity(self):
        ctx, led = mk_ctx({"boosted": proj(max_parallel=1), "other": proj()}, total=2)
        led.start_priority_boost("boosted", "1h")
        led.create_run(project="boosted", number=99, role="build",
                       platform="agy-claude", epoch=1)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "boosted", 1, age_minutes=60)
        item(led, "other", 2, age_minutes=50)
        self.assertEqual(plan(ctx, led), ["other#2: would build on agy-claude"])

    def test_expired_boost_does_not_affect_candidate_order(self):
        ctx, led = mk_ctx({"boosted": proj(), "p1": proj()}, total=1)
        led.start_priority_boost("boosted", "1h")
        led.clock = lambda: NOW + timedelta(hours=1)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "boosted", 1, priority=3, age_minutes=60)
        item(led, "p1", 2, priority=1, age_minutes=50)
        self.assertEqual(plan(ctx, led), ["p1#2: would build on agy-claude"])


class BackgroundScheduleTests(unittest.TestCase):
    """#1955: background projects use only spare slots and quota."""

    def setUp(self):
        self.addCleanup(lambda: led.close() if (led := getattr(self, "led", None)) else None)

    def mk(self, total=3, **fg):
        projects = {"fg": proj(max_parallel=3), "bg": proj(background=True, max_parallel=3)}
        ctx, led = mk_ctx(projects, total=total, max_runs=3)
        self.led = led
        return ctx, led

    def hold_rules(self, ctx):
        return [(h["project"], h["rule"], h.get("group")) for h in ctx.holds
                if h["kind"] == "background_yield"]

    def test_ordering_background_after_foreground_unless_boosted(self):
        ctx, led = self.mk()
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "bg", 1, priority=1)
        item(led, "fg", 2, priority=3)
        projects = list(config.enabled_projects(ctx.cfg))
        st = {}
        work = tick._candidates(ctx, projects)
        with mock.patch.object(platforms, "available", return_value=True):
            tick._order_candidates(ctx, work, tick._init_schedule_state(ctx, projects), projects)
        self.assertEqual([c[0]["name"] for c in work], ["fg", "bg"])
        led.start_priority_boost("bg", "1h")
        with mock.patch.object(platforms, "available", return_value=True):
            tick._order_candidates(ctx, work, tick._init_schedule_state(ctx, projects), projects)
        self.assertEqual([c[0]["name"] for c in work], ["bg", "fg"])

    def test_slot_reserve_gate(self):
        ctx, led = self.mk(total=3)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "bg", 1)
        self.assertEqual(plan(ctx, led), ["bg#1: would build on agy-claude"])
        ctx, led = self.mk(total=2)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "bg", 1)
        self.assertEqual(plan(ctx, led), [])
        self.assertEqual(self.hold_rules(ctx), [("bg", "slot_reserve", None)])

    def test_same_quota_group_yields_even_when_foreground_start_fails(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                ctx, led = self.mk(total=4)
                seed(led, **{p: (10, 10) for p in ("agy-claude", "agy-gemini")})
                item(led, "fg", 1)
                item(led, "bg", 2)
                if fail:
                    ctx.dry_run = False
                    with mock.patch.object(tick, "start", return_value=False) as st:
                        with mock.patch.object(platforms, "available", return_value=True):
                            tick.schedule(ctx, list(config.enabled_projects(ctx.cfg)))
                    self.assertEqual([c.args[1] for c in st.call_args_list], ["fg"])
                    lines = []
                else:
                    lines = plan(ctx, led)
                    self.assertEqual(lines, ["fg#1: would build on agy-claude"])
                self.assertEqual(self.hold_rules(ctx), [("bg", "quota_group", "agy-claude")])

    def test_background_gets_no_round_robin_turn(self):
        ctx, led = self.mk(total=6)
        ctx.cfg["scheduling"]["background_reserve_slots"] = 0
        seed(led, **{p: (10, 10) for p in ("claude", "agy-claude", "agy-gemini")})
        for n in (1, 2):
            item(led, "fg", n, age_minutes=30 - n)
        item(led, "bg", 3, age_minutes=100)
        lines = plan(ctx, led)
        # bg (oldest, so it would lead a shared round-robin) is attempted only
        # after both foreground items: it yields to the group they filled.
        self.assertEqual([l.split(":")[0] for l in lines], ["fg#1", "fg#2"])
        self.assertEqual(self.hold_rules(ctx), [("bg", "quota_group", "agy-claude")])

    def test_no_background_key_keeps_round_robin(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=3), "b": proj(max_parallel=3)},
                          total=3, max_runs=3)
        self.led = led
        seed(led, **{p: (10, 10) for p in ("claude", "agy-claude", "agy-gemini")})
        item(led, "a", 1, age_minutes=30)
        item(led, "b", 7, age_minutes=25)
        item(led, "a", 2, age_minutes=20)
        self.assertEqual([l.split(":")[0] for l in plan(ctx, led)], ["a#1", "b#7", "a#2"])
        self.assertEqual(self.hold_rules(ctx), [])

    def margin_ctx(self, weekly):
        ctx, led = mk_ctx({"bg": proj(background=True)}, total=3, max_runs=3)
        self.led = led
        ctx.cfg["routing"]["build"] = ["claude"]
        ctx.cfg["platforms"]["claude"]["soft"] = {"5h": 70, "weekly": 70}
        ctx.cfg["platforms"]["claude"]["hard"] = {"5h": 90, "weekly": 90}
        seed(led, claude=(10, weekly))
        item(led, "bg", 1)
        return ctx, led

    def test_quota_margin_boundary(self):
        ctx, led = self.margin_ctx(49)
        self.assertEqual(plan(ctx, led), ["bg#1: would build on claude"])
        ctx, led = self.margin_ctx(50)
        self.assertEqual(plan(ctx, led), [])
        self.assertEqual(self.hold_rules(ctx), [("bg", "quota_margin", None)])

    def test_burst_soft_line_skips_margin(self):
        ctx, led = self.margin_ctx(50)
        st = {"burst_lines": {"5h": (70, 90), "weekly": (70, 90)}}
        self.assertTrue(tick._background_margin_ok(ctx, "claude", st))
        st["burst_lines"] = None
        self.assertFalse(tick._background_margin_ok(ctx, "claude", st))

    def test_free_route_has_no_margin_gate_but_router_gates_apply(self):
        ctx, led = mk_ctx({"bg": proj(background=True)}, total=3, max_runs=3)
        self.led = led
        ctx.cfg["routing"]["build"] = ["agy-claude"]
        item(led, "bg", 1)
        seed(led, **{"agy-claude": (84, 84)})
        self.assertEqual(plan(ctx, led), ["bg#1: would build on agy-claude"])
        led.record_usage("agy-claude", "5h", 95, iso(NOW + timedelta(hours=6)))
        ctx.lines.clear()
        self.assertEqual(plan(ctx, led), [])
        self.assertEqual(self.hold_rules(ctx), [])


class SchedulerPriorityBoostExpiryTests(unittest.TestCase):
    def test_tick_expires_boost_with_no_candidates_and_ignores_corruption(self):
        ctx, led = mk_ctx({})
        self.addCleanup(led.close)
        led.start_priority_boost("gone", "1h")
        led.clock = lambda: NOW + timedelta(hours=1)
        with ExitStack() as stack:
            for name in ("watchdog", "compute_burst", "sync", "expire",
                         "recheck_blocked", "close_finished_parents",
                         "refresh_usage", "warmup_pass", "queue_maintenance",
                         "schedule", "record_holds", "ship"):
                stack.enter_context(mock.patch.object(scheduler, name))
            for module, method in (
                    (scheduler.failures, "backfill"),
                    (scheduler.resets, "spend_banked"),
                    (scheduler.platform_audit, "queue"),
                    (scheduler.practices_audit, "queue"),
                    (scheduler.digest, "maybe_send"),
                    (scheduler.janitor, "maybe_run")):
                stack.enter_context(mock.patch.object(module, method))
            stack.enter_context(mock.patch.object(scheduler, "relearn_due", return_value=False))
            stack.enter_context(mock.patch.object(scheduler.post_merge, "advance"))
            scheduler.tick(ctx)
            scheduler.tick(ctx)
            led.set_kv("priority_boost", "not json")
            scheduler.tick(ctx)
        self.assertIsNone(led.priority_boost())
        self.assertEqual([row["kind"] for row in led.q(
            "SELECT kind FROM events WHERE kind='priority_boost_expired'")],
            ["priority_boost_expired"])
        self.assertIsNone(led.get_kv("priority_boost"))


class QuotaGroupTests(unittest.TestCase):
    """DESIGN D21: claude and claude-opus share one run slot via
    a shared quota_group. A run on either platform blocks both."""

    def test_claude_run_blocks_claude_opus(self):
        """With a claude run active, claude-opus is marked busy
        (shared quota group at max_runs=1), so a size:l item skips it."""
        ctx, led = mk_ctx({"a": proj()}, total=2, max_runs=1)
        seed(led, **{"claude": (10, 10), "claude-opus": (10, 10)})
        led.create_run(project="a", number=1, role="build", platform="claude",
                       epoch=1)
        with mock.patch.object(platforms, "available", return_value=True):
            busy = tick.busy_platforms(ctx.cfg, led.active_runs())
        self.assertIn("claude", busy)
        self.assertIn("claude-opus", busy)
        with mock.patch.object(platforms, "available", return_value=True):
            platform, reasons = router.pick(ctx.cfg, led, "build", None, busy,
                                                size="l")
        self.assertNotEqual(platform, "claude-opus")
        self.assertIn("claude-opus: busy", reasons)

    def test_claude_opus_starts_when_free(self):
        """With nothing active, the size:l item starts on claude-opus."""
        ctx, led = mk_ctx({"a": proj()}, total=2)
        seed(led, **{"claude": (10, 10), "claude-opus": (10, 10)})
        led.upsert_item("a", 1, state="ready", priority=2,
                          state_changed_at=iso(NOW - timedelta(minutes=10)),
                          sorted_at=iso(NOW - timedelta(days=1)),
                          labels='["size:l"]')
        self.assertEqual(plan(ctx, led),
                         ["a#1: would build on claude-opus"])

    def test_different_groups_dont_block_each_other(self):
        """agy-gemini and claude are in different quota groups: with
        an agy-gemini run active, claude is still free (different group),
        and agy-gemini's own max_runs=2 allows a second agy-gemini run."""
        ctx, led = mk_ctx({"a": proj(max_parallel=4)}, total=4, max_runs=2)
        seed(led, **{"agy-gemini": (10, 10), "claude": (10, 10)})
        led.create_run(project="a", number=1, role="build", platform="agy-gemini",
                       epoch=1)
        with mock.patch.object(platforms, "available", return_value=True):
            busy = tick.busy_platforms(ctx.cfg, led.active_runs())
        # agy-gemini has max_runs=2, 1 run → NOT at capacity
        self.assertNotIn("agy-gemini", busy)
        # claude is different group → NOT blocked by agy-gemini
        self.assertNotIn("claude", busy)
        # max_runs=2 for agy-gemini → second run on same platform is fine
        led.create_run(project="a", number=10, role="build", platform="agy-gemini",
                        epoch=2)
        with mock.patch.object(platforms, "available", return_value=True):
            busy2 = tick.busy_platforms(ctx.cfg, led.active_runs())
        self.assertIn("agy-gemini", busy2)
        self.assertNotIn("claude", busy2)
        item(led, "a", 3, age_minutes=5)
        self.assertIn("a#3: would build on claude", plan(ctx, led))

    def test_red_ci_respects_quota_group(self):
        """_red_ci uses busy_platforms: a fix run doesn't start on
        claude while claude-opus is busy (same quota group)."""
        ctx, led = mk_ctx({"a": proj()}, total=4, max_runs=1)
        self.addCleanup(led.close)
        seed(led, **{"claude": (10, 10), "claude-opus": (10, 10)})
        led.create_run(project="a", number=1, role="build", platform="claude-opus",
                       epoch=1)
        # Simulate red CI on item 2
        ctx.led.upsert_item("a", 2, state="verifying", pr=88, branch="mahler/2",
                              labels='[]', title="fix")
        fake_start = mock.MagicMock(return_value=True)
        with mock.patch.object(ship, "start", side_effect=fake_start):
            ship._red_ci(ctx, "a", ctx.led.item("a", 2), 88,
                                {"headRefName": "fix/2", "headRefOid": "red1",
                                 "state": "FAILURE", "mergeable": "MERGEABLE",
                                 "statusCheckRollup": [{"state": "FAILURE"}]})
        # start should NOT be called with claude — group is busy
        for call in fake_start.call_args_list:
            platform = call.args[3]
            self.assertNotEqual(platform, "claude",
                                "fix run started on claude while claude-opus is busy")


    def test_orphan_working_item_reclaimed_on_tick(self):
        ctx, led = mk_ctx({"a": proj()})
        # mahler#162: item stuck in 'working' with no lease and no run
        item(led, "a", 124, state="working")
        led.upsert_item("a", 124, sorted_at=iso(NOW))
        self.assertEqual(led.item("a", 124)["state"], "working")
        self.assertIsNone(led.lease("a", 124))

        # On the next tick, expire/sweep_orphans returns it to ready
        tick.expire(ctx)
        self.assertEqual(led.item("a", 124)["state"], "ready")
        self.assertTrue(any("orphan working item (no lease, no active run) returned to ready" in line
                            for line in ctx.lines))
        evs = led.q("SELECT * FROM events WHERE project='a' AND number=124 AND kind='orphan_recovered'")
        self.assertEqual(len(evs), 1)

    def test_orphan_lease_on_ready_and_done_items_reaped_on_tick(self):
        ctx, led = mk_ctx({"a": proj()})
        item(led, "a", 10, state="ready")
        led.claim("a", 10, "stale:holder", "auto", 30)
        item(led, "a", 20, state="done")
        led.claim("a", 20, "stale:holder2", "auto", 30)
        self.assertIsNotNone(led.lease("a", 10))
        self.assertIsNotNone(led.lease("a", 20))

        tick.expire(ctx)
        self.assertIsNone(led.lease("a", 10))
        self.assertIsNone(led.lease("a", 20))
        self.assertEqual(led.item("a", 10)["state"], "ready")
        self.assertEqual(led.item("a", 20)["state"], "done")
        self.assertTrue(any("orphan lease by stale:holder on ready item released" in line
                            for line in ctx.lines))
        self.assertTrue(any("orphan lease by stale:holder2 on done item released" in line
                            for line in ctx.lines))

    def test_canonical_orphan_sweep_preserves_remote_claim_on_inbox_item(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=1)})
        result = remote_lease_operation({
            "version": 1, "operation": "claim", "project": "a", "number": 30,
            "holder": "work-laptop/run:7", "kind": "auto", "ttl_minutes": 10,
        }, ctx.cfg, led)
        lease = result["lease"]
        self.assertEqual(led.item("a", 30)["state"], "inbox")
        self.assertEqual(lease["external"], 1)

        tick.expire(ctx)

        self.assertEqual(led.lease("a", 30)["epoch"], lease["epoch"])
        self.assertTrue(remote_lease_operation({
            "version": 1, "operation": "heartbeat", "project": "a", "number": 30,
            "holder": "work-laptop/run:7", "epoch": lease["epoch"],
            "ttl_minutes": 10,
        }, ctx.cfg, led))


class VariantQuotaGroupTests(unittest.TestCase):
    """Issue #420 (D33): several model x effort variants on one platform
    slot share its quota_group and its one run slot — max_runs must be
    counted across every variant together, not per variant name."""

    def variant_cfg(self, variants, max_runs):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["concurrency"]["total"] = 10
        cfg["platforms"] = {"kilo": cfg["platforms"]["kilo"]}
        cfg["platforms"]["kilo"]["variants"] = variants
        cfg["platforms"]["kilo"]["max_runs"] = max_runs
        cfg["platforms"]["kilo"].pop("max_size", None)
        cfg = config.resolve_platforms(cfg)
        names = [n for n in cfg["platforms"] if n != "kilo"]
        cfg["routing"]["build"] = names
        cfg["projects"]["a"] = proj(max_parallel=10)
        return cfg, names

    def test_group_max_runs_caps_total_starts_across_variants_in_one_tick(self):
        """Three variants, max_runs=2 on their shared slot, each item pinned
        to a different variant: a naive count per variant name (each
        individually under 2) would let all three start; the group total
        across variants must stop at 2."""
        cfg, names = self.variant_cfg(["model-a", "model-b", "model-c"], max_runs=2)
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        ctx = scheduler.Ctx(cfg, led, dry_run=True)
        for i, name in zip(range(1, 4), names):
            item(led, "a", i, age_minutes=5 - i)
            led.upsert_item("a", i, pin=name)
        with mock.patch.object(platforms, "available", return_value=True):
            tick.schedule(ctx, list(config.enabled_projects(ctx.cfg)))
        started = [line for line in ctx.lines if ": would " in line]
        self.assertEqual(len(started), 2, started)

    def test_a_running_variant_blocks_a_sibling_variant_at_max_runs_one(self):
        cfg, names = self.variant_cfg(["model-a", "model-b"], max_runs=1)
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        led.create_run(project="a", number=99, role="build", platform=names[0], epoch=1)
        with mock.patch.object(platforms, "available", return_value=True):
            busy = tick.busy_platforms(cfg, led.active_runs())
        self.assertIn(names[0], busy)
        self.assertIn(names[1], busy)          # the sibling shares the group

    def test_group_under_max_runs_leaves_the_sibling_free(self):
        cfg, names = self.variant_cfg(["model-a", "model-b"], max_runs=2)
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        led.create_run(project="a", number=99, role="build", platform=names[0], epoch=1)
        with mock.patch.object(platforms, "available", return_value=True):
            busy = tick.busy_platforms(cfg, led.active_runs())
        self.assertNotIn(names[1], busy)

    def test_two_variants_sharing_one_slot_still_defer_sorts_to_builds(self):
        """Two healthy variants share one quota_group slot (max_runs=1): that
        is one builder, not two. An older inbox sort must not be preferred
        over a younger ready build just because two variant names show up as
        'free' (the live bug: _headroom counted variant names, not distinct
        available quota groups, so sorts_wait came out False)."""
        cfg, names = self.variant_cfg(["model-a", "model-b"], max_runs=1)
        cfg["concurrency"]["total"] = 1
        cfg["routing"]["sort"] = names
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        ctx = scheduler.Ctx(cfg, led, dry_run=True)
        item(led, "a", 1, state="inbox", age_minutes=60)
        item(led, "a", 2, age_minutes=10)          # younger than the sort
        with mock.patch.object(platforms, "available", return_value=True):
            tick.schedule(ctx, list(config.enabled_projects(ctx.cfg)))
        started = [line for line in ctx.lines if ": would " in line]
        self.assertEqual(started, ["a#2: would build on " + names[0]], started)


class AreaLabelTests(unittest.TestCase):
    """mahler#197: items sharing an `area:` label aren't run concurrently
    (DESIGN Layer 3, D6) — soft mutual exclusion, distinct from `depends`."""

    def test_same_area_serializes_only_one_starts(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=2)}, total=2, max_runs=2)
        seed(led, **{"agy-claude": (10, 10)})
        led.upsert_item("a", 1, state="ready", priority=2, labels='["area:router"]',
                        state_changed_at=iso(NOW - timedelta(minutes=30)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        led.upsert_item("a", 2, state="ready", priority=2, labels='["area:router"]',
                        state_changed_at=iso(NOW - timedelta(minutes=10)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        lines = plan(ctx, led)
        self.assertEqual(lines, ["a#1: would build on agy-claude"])
        self.assertIn("a#2: waiting — area:router already in progress", ctx.lines)

    def test_different_areas_both_start(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=2)}, total=2, max_runs=2)
        seed(led, **{p: (10, 10) for p in ("claude", "agy-claude", "agy-gemini")})
        led.upsert_item("a", 1, state="ready", priority=2, labels='["area:router"]',
                        state_changed_at=iso(NOW - timedelta(minutes=30)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        led.upsert_item("a", 2, state="ready", priority=2, labels='["area:scheduler"]',
                        state_changed_at=iso(NOW - timedelta(minutes=10)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        lines = plan(ctx, led)
        self.assertEqual(len(lines), 2)
        self.assertTrue(any("a#1: would build" in l for l in lines))
        self.assertTrue(any("a#2: would build" in l for l in lines))

    def test_verifying_item_holds_its_area_against_a_ready_item(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=2)}, total=2, max_runs=2)
        seed(led, **{"agy-claude": (10, 10)})
        led.upsert_item("a", 1, state="verifying", priority=2, labels='["area:router"]',
                        state_changed_at=iso(NOW - timedelta(minutes=40)))
        led.upsert_item("a", 2, state="ready", priority=2, labels='["area:router"]',
                        state_changed_at=iso(NOW - timedelta(minutes=10)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        lines = plan(ctx, led)
        self.assertEqual(lines, [])
        self.assertIn("a#2: waiting — area:router already in progress", ctx.lines)

    def test_unlabeled_item_is_never_blocked(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=2)}, total=2, max_runs=2)
        seed(led, **{"agy-claude": (10, 10)})
        led.upsert_item("a", 1, state="verifying", priority=2, labels='["area:router"]',
                        state_changed_at=iso(NOW - timedelta(minutes=40)))
        led.upsert_item("a", 2, state="ready", priority=2, labels="[]",
                        state_changed_at=iso(NOW - timedelta(minutes=10)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        lines = plan(ctx, led)
        self.assertEqual(lines, ["a#2: would build on agy-claude"])


class FileOverlapTests(unittest.TestCase):
    """mahler#210: the `## Plan` Files: list, parsed at sync time into the
    `files` column, gives mutual exclusion the same shape as `area:` labels
    but mechanically — no label, no judgment call needed from the sort
    agent."""

    def test_overlapping_files_serializes_only_one_starts(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=2)}, total=2, max_runs=2)
        seed(led, **{"agy-claude": (10, 10)})
        led.upsert_item("a", 1, state="ready", priority=2,
                        files='["mahler/tick.py"]',
                        state_changed_at=iso(NOW - timedelta(minutes=30)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        led.upsert_item("a", 2, state="ready", priority=2,
                        files='["mahler/tick.py", "mahler/gh.py"]',
                        state_changed_at=iso(NOW - timedelta(minutes=10)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        lines = plan(ctx, led)
        self.assertEqual(lines, ["a#1: would build on agy-claude"])
        self.assertIn("a#2: waiting — files already in progress: mahler/tick.py", ctx.lines)

    def test_disjoint_files_both_start(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=2)}, total=2, max_runs=2)
        seed(led, **{p: (10, 10) for p in ("claude", "agy-claude", "agy-gemini")})
        led.upsert_item("a", 1, state="ready", priority=2,
                        files='["mahler/tick.py"]',
                        state_changed_at=iso(NOW - timedelta(minutes=30)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        led.upsert_item("a", 2, state="ready", priority=2,
                        files='["mahler/router.py"]',
                        state_changed_at=iso(NOW - timedelta(minutes=10)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        lines = plan(ctx, led)
        self.assertEqual(len(lines), 2)
        self.assertTrue(any("a#1: would build" in l for l in lines))
        self.assertTrue(any("a#2: would build" in l for l in lines))

    def test_verifying_item_holds_its_files_against_a_ready_item(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=2)}, total=2, max_runs=2)
        seed(led, **{"agy-claude": (10, 10)})
        led.upsert_item("a", 1, state="verifying", priority=2,
                        files='["mahler/tick.py"]',
                        state_changed_at=iso(NOW - timedelta(minutes=40)))
        led.upsert_item("a", 2, state="ready", priority=2,
                        files='["mahler/tick.py"]',
                        state_changed_at=iso(NOW - timedelta(minutes=10)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        lines = plan(ctx, led)
        self.assertEqual(lines, [])
        self.assertIn("a#2: waiting — files already in progress: mahler/tick.py", ctx.lines)

    def test_item_with_no_files_is_never_blocked(self):
        ctx, led = mk_ctx({"a": proj(max_parallel=2)}, total=2, max_runs=2)
        seed(led, **{"agy-claude": (10, 10)})
        led.upsert_item("a", 1, state="verifying", priority=2,
                        files='["mahler/tick.py"]',
                        state_changed_at=iso(NOW - timedelta(minutes=40)))
        led.upsert_item("a", 2, state="ready", priority=2, files="[]",
                        state_changed_at=iso(NOW - timedelta(minutes=10)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        lines = plan(ctx, led)
        self.assertEqual(lines, ["a#2: would build on agy-claude"])


class ProjectExclusionTests(unittest.TestCase):
    """mahler#231: area and file exclusions belong to one project."""

    def test_exclusions_are_project_scoped_for_every_seed_path(self):
        for field, value, waiting in (
            ("labels", '["area:router"]', "area:router already in progress"),
            ("files", '["README.md"]', "files already in progress: README.md"),
        ):
            for state in ("working", "verifying", "ready"):
                for candidate_project in ("a", "b"):
                    with self.subTest(field=field, state=state,
                                      candidate_project=candidate_project):
                        ctx, led = mk_ctx({
                            "a": proj(repo="x/a", path="/tmp/a", max_parallel=2),
                            "b": proj(repo="x/b", path="/tmp/b", max_parallel=2),
                        }, total=3, max_runs=3)
                        self.addCleanup(led.close)
                        seed(led, **{"agy-claude": (10, 10)})
                        item(led, "a", 1, state=state, age_minutes=30)
                        led.upsert_item("a", 1, **{field: value})
                        if state == "working":
                            led.create_run(project="a", number=1, role="build",
                                           platform="agy-claude", epoch=1)
                        item(led, candidate_project, 2, age_minutes=10)
                        led.upsert_item(candidate_project, 2, **{field: value})

                        lines = plan(ctx, led)

                        expected = (["a#1: would build on agy-claude"]
                                    if state == "ready" else [])
                        if candidate_project == "b":
                            expected.append("b#2: would build on agy-claude")
                            self.assertFalse(any("waiting —" in line for line in ctx.lines))
                        else:
                            self.assertIn(f"a#2: waiting — {waiting}", ctx.lines)
                        self.assertEqual(lines, expected)


class TierBudgetUnitTests(unittest.TestCase):
    """mahler#200: tick.tier_budget_busy() in isolation — the pure function
    behind concurrency.by_tier, before it's wired into a full schedule()
    pass. Tiers here are config.py's current cline-free/kilo=1, agy-claude/
    codex/copilot=2, agy-gemini/claude/codex-high/copilot-high=3, claude-opus=4."""

    def test_absent_by_tier_blocks_nothing(self):
        cfg = mk_cfg({"a": proj()})
        self.assertEqual(tick.tier_budget_busy(cfg, [1, 1, 3, 4]), set())

    def test_below_cap_blocks_nothing(self):
        cfg = mk_cfg({"a": proj()})
        cfg["concurrency"]["by_tier"] = {1: 3}
        self.assertEqual(tick.tier_budget_busy(cfg, [1, 1]), set())

    def test_at_cap_blocks_its_own_tier(self):
        cfg = mk_cfg({"a": proj()})
        cfg["concurrency"]["by_tier"] = {3: 1}
        busy = tick.tier_budget_busy(cfg, [3])
        self.assertIn("claude", busy)
        self.assertIn("agy-gemini", busy)

    def test_at_cap_also_blocks_tiers_above_it(self):
        """'At or above': a budget keyed at tier 3 also blocks tier 4
        (claude-opus) — a scarcer run can't dodge a laxer cap."""
        cfg = mk_cfg({"a": proj()})
        cfg["concurrency"]["by_tier"] = {3: 1}
        busy = tick.tier_budget_busy(cfg, [3])
        self.assertIn("claude-opus", busy)

    def test_at_cap_leaves_lower_tiers_free(self):
        cfg = mk_cfg({"a": proj()})
        cfg["concurrency"]["by_tier"] = {3: 1}
        busy = tick.tier_budget_busy(cfg, [3])
        self.assertNotIn("cline-free", busy)
        self.assertNotIn("kilo", busy)
        self.assertNotIn("agy-claude", busy)

    def test_a_scarcer_run_counts_against_a_laxer_budget(self):
        """A tier-4 (claude-opus) run also counts against a tier-'2 and up'
        budget — it can't evade the cap by running at an even scarcer tier."""
        cfg = mk_cfg({"a": proj()})
        cfg["concurrency"]["by_tier"] = {2: 1}
        busy = tick.tier_budget_busy(cfg, [4])
        self.assertIn("claude-opus", busy)   # tier 4
        self.assertIn("claude", busy)        # tier 3, >= 2
        self.assertIn("agy-claude", busy)    # tier 2
        self.assertNotIn("cline-free", busy)  # tier 1, below the budget's floor


class TierBudgetScheduleTests(unittest.TestCase):
    """mahler#200: concurrency.by_tier wired into tick.schedule() — a
    finer-grained cap layered under the existing concurrency.total ceiling,
    never a replacement for it."""

    def test_absent_by_tier_reproduces_current_behavior(self):
        """Regression guard: with no by_tier configured, two active
        cline-free (tier 1) runs don't stop a third from starting."""
        ctx, led = mk_ctx({"a": proj(max_parallel=6)}, total=6, max_runs=5)
        ctx.cfg["platforms"]["cline-free"]["enabled"] = True
        ctx.cfg["routing"]["build"].insert(2, "cline-free")
        self.addCleanup(led.close)
        led.create_run(project="a", number=1, role="build", platform="cline-free", epoch=1)
        led.create_run(project="a", number=2, role="build", platform="cline-free", epoch=2)
        led.upsert_item("a", 3, state="ready", priority=2, labels='["size:s"]',
                        state_changed_at=iso(NOW - timedelta(minutes=10)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        self.assertEqual(plan(ctx, led), ["a#3: would build on cline-free"])

    def test_by_tier_budget_allows_up_to_its_cap(self):
        """by_tier = {1: 3}: two active tier-1 runs (cline-free) leave room
        for a third — the budget isn't reached yet."""
        ctx, led = mk_ctx({"a": proj(max_parallel=6)}, total=6, max_runs=5)
        ctx.cfg["platforms"]["cline-free"]["enabled"] = True
        ctx.cfg["routing"]["build"].insert(2, "cline-free")
        self.addCleanup(led.close)
        ctx.cfg["concurrency"]["by_tier"] = {1: 3}
        led.create_run(project="a", number=1, role="build", platform="cline-free", epoch=1)
        led.create_run(project="a", number=2, role="build", platform="cline-free", epoch=2)
        led.upsert_item("a", 3, state="ready", priority=2, labels='["size:s"]',
                        state_changed_at=iso(NOW - timedelta(minutes=10)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        self.assertEqual(plan(ctx, led), ["a#3: would build on cline-free"])

    def test_by_tier_budget_blocks_once_its_cap_is_reached(self):
        """by_tier = {1: 3}: three active tier-1 runs (cline-free + kilo)
        block a fourth, even though each platform's own max_runs has
        headroom left."""
        ctx, led = mk_ctx({"a": proj(max_parallel=6)}, total=6, max_runs=5)
        ctx.cfg["platforms"]["cline-free"]["enabled"] = True
        ctx.cfg["routing"]["build"].insert(2, "cline-free")
        self.addCleanup(led.close)
        ctx.cfg["concurrency"]["by_tier"] = {1: 3}
        led.create_run(project="a", number=1, role="build", platform="cline-free", epoch=1)
        led.create_run(project="a", number=2, role="build", platform="cline-free", epoch=2)
        led.create_run(project="a", number=3, role="build", platform="kilo", epoch=1)
        led.upsert_item("a", 4, state="ready", priority=2, labels='["size:s"]',
                        state_changed_at=iso(NOW - timedelta(minutes=10)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        self.assertEqual(plan(ctx, led), [])
        self.assertTrue(any("a#4: no platform for build" in l for l in ctx.lines))

    def test_by_tier_budget_blocks_a_second_concurrent_scarce_run(self):
        """by_tier = {4: 1}: a size:l item that would otherwise route to
        claude-opus (the only size:l-fitting platform seeded here) is
        blocked while one claude-opus run is already active."""
        ctx, led = mk_ctx({"a": proj(max_parallel=4)}, total=4, max_runs=5)
        self.addCleanup(led.close)
        ctx.cfg["concurrency"]["by_tier"] = {4: 1}
        seed(led, **{"claude": (10, 10), "claude-opus": (10, 10)})
        led.create_run(project="a", number=1, role="build", platform="claude-opus", epoch=1)
        led.upsert_item("a", 2, state="ready", priority=2, labels='["size:l"]',
                        state_changed_at=iso(NOW - timedelta(minutes=10)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        self.assertEqual(plan(ctx, led), [])

    def test_total_still_wins_even_when_by_tier_allows_more(self):
        """concurrency.total stays the hard outer ceiling: a generous
        by_tier budget (10) doesn't let a second run start past total=2."""
        ctx, led = mk_ctx({"a": proj(max_parallel=6)}, total=2, max_runs=5)
        self.addCleanup(led.close)
        ctx.cfg["concurrency"]["by_tier"] = {1: 10}
        led.create_run(project="a", number=1, role="build", platform="cline-free", epoch=1)
        led.upsert_item("a", 2, state="ready", priority=2, labels='["size:s"]',
                        state_changed_at=iso(NOW - timedelta(minutes=20)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        led.upsert_item("a", 3, state="ready", priority=2, labels='["size:s"]',
                        state_changed_at=iso(NOW - timedelta(minutes=10)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        lines = plan(ctx, led)
        self.assertEqual(len(lines), 1)


class HotHoldTests(unittest.TestCase):
    """D6 layer 2: recent Claude transcript activity in a project holds its
    new builds (not sorts, not running work) until hot_hold_minutes pass.
    The hold lifts `hot_hold_minutes` after the last activity; a project can
    opt out with hot_hold: false, and --no-hot-hold lifts every hold."""

    def hold(self, minutes_ago=5, hot_hold=True, **over):
        ctx, led = mk_ctx({"a": proj(hot_hold=hot_hold, **over)})
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "a", 1)
        last = None if minutes_ago is None else NOW - timedelta(minutes=minutes_ago)
        with mock.patch.object(presence, "last_claude_activity", return_value=last):
            lines = plan(ctx, led)
        return lines, ctx.lines

    def test_transcript_edits_gate_builds_but_ops_chat_does_not(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / presence.encode("/tmp/x")
            folder.mkdir()
            transcript = folder / "session.jsonl"
            for tool, cmd, minutes, held in [
                ("Read", None, 1, False),
                ("Bash", "python3 - <<'EOF'\nprint(\"It's a test\")\nEOF", 1, False),
                ("Edit", None, 1, True),
                ("Bash", "git commit -F - <<'EOF'\nFix Mike's bug\nEOF", 1, True),
                ("Edit", None, 25, False),
            ]:
                with self.subTest(tool=tool, command=cmd, minutes=minutes):
                    inp = {"command": cmd} if cmd else {}
                    transcript.write_text(json.dumps({
                        "type": "assistant", "cwd": "/tmp/x",
                        "timestamp": (NOW - timedelta(minutes=minutes)).isoformat(),
                        "message": {"content": [{"type": "tool_use", "name": tool,
                                                   "input": inp}]},
                    }))
                    ctx, led = mk_ctx({"a": proj(hot_hold=True)})
                    self.addCleanup(led.close)
                    seed(led, **{"agy-claude": (10, 10)})
                    item(led, "a", 1)
                    with mock.patch.object(presence, "CLAUDE_PROJECTS", root):
                        lines = plan(ctx, led)
                    self.assertEqual(lines, [] if held else ["a#1: would build on agy-claude"])

    def test_end_session_action_to_scheduler_journey(self):
        """Click End session, then A keeps writing (+1s, >20 min past the
        click) without re-arming; a new session B still holds."""
        import os
        import shutil
        import tempfile
        from pathlib import Path
        from mahler.console import actions
        now = [NOW]
        ctx, led = mk_ctx({"a": proj(hot_hold=True)})
        led.now = lambda: now[0]
        self.addCleanup(led.close)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "a", 1)
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        d = os.path.join(root, presence.encode("/tmp/x"))
        os.makedirs(d)

        def write(name, when):
            f = Path(d, name + ".jsonl")
            f.write_text("{}")
            os.utime(f, (when.timestamp(), when.timestamp()))

        def run():
            ctx.lines.clear()
            seed(led, **{"agy-claude": (10, 10)})            # keep usage fresh
            return plan(ctx, led)

        built = ["a#1: would build on agy-claude"]
        with mock.patch.object(presence, "CLAUDE_PROJECTS", root):
            write("A", NOW - timedelta(minutes=2))
            self.assertEqual(run(), [])                      # hold is on
            actions.run(ctx.cfg, led, "end_session", {"project": "a"})
            self.assertEqual(run(), built)
            now[0] = NOW + timedelta(seconds=1)
            write("A", now[0])                                # +1s write
            self.assertEqual(run(), built)
            now[0] = NOW + timedelta(minutes=25)
            write("A", now[0] - timedelta(minutes=1))         # >20 min, still watching
            self.assertEqual(run(), built)
            write("B", now[0] - timedelta(minutes=1))         # new session B holds
            self.assertEqual(run(), [])
            now[0] = NOW + timedelta(minutes=60)              # everything quiet
            self.assertEqual(run(), built)

    def test_concurrent_exempt_sessions_retire_independently(self):
        """A and C both exist at End session. A goes quiet for the full
        window while C keeps writing: A retires on its own, so when A resumes
        it holds again; C stays exempt the whole time."""
        import os
        import shutil
        import tempfile
        from pathlib import Path
        from mahler.console import actions
        now = [NOW]
        ctx, led = mk_ctx({"a": proj(hot_hold=True)})
        led.now = lambda: now[0]
        self.addCleanup(led.close)
        item(led, "a", 1)
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        d = os.path.join(root, presence.encode("/tmp/x"))
        os.makedirs(d)

        def write(name, when):
            f = Path(d, name + ".jsonl")
            f.write_text("{}")
            os.utime(f, (when.timestamp(), when.timestamp()))

        def run():
            ctx.lines.clear()
            seed(led, **{"agy-claude": (10, 10)})
            return plan(ctx, led)

        built = ["a#1: would build on agy-claude"]
        with mock.patch.object(presence, "CLAUDE_PROJECTS", root):
            write("A", NOW - timedelta(minutes=1))
            write("C", NOW - timedelta(minutes=1))
            self.assertEqual(run(), [])
            actions.run(ctx.cfg, led, "end_session", {"project": "a"})
            self.assertEqual(run(), built)
            for minutes in (5, 10, 15, 19):                   # C watches
                now[0] = NOW + timedelta(minutes=minutes)
                write("C", now[0] - timedelta(seconds=30))
                self.assertEqual(run(), built)
            now[0] = NOW + timedelta(minutes=21)              # A quiet >= window
            write("C", now[0] - timedelta(seconds=30))
            self.assertEqual(run(), built)
            presence.hot_hold_activity(                       # a live tick sees
                led, "a", "/tmp/x", timedelta(minutes=20), retire=True)
            self.assertEqual(json.loads(led.get_kv("hot_hold_end:a"))["files"],
                             [os.path.join(d, "C.jsonl")])    # A retired, C kept
            now[0] += timedelta(minutes=1)
            write("C", now[0] - timedelta(seconds=30))
            write("A", now[0])                                # A resumes
            self.assertEqual(run(), [])                       # A blocks again
            write("A", now[0] - timedelta(hours=2))           # (A quiet again)
            write("C", now[0])
            self.assertEqual(run(), built)                    # C still exempt

    def test_equal_priority_builds_start_oldest_state_changed_first(self):
        """Same project, equal priority: oldest state_changed_at wins, not the
        lower issue number and not a pin preference."""
        ctx, led = mk_ctx({"a": proj()}, total=1, max_runs=1)
        self.addCleanup(led.close)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "a", 1, age_minutes=5)
        item(led, "a", 2, age_minutes=60)
        led.upsert_item("a", 1, pin="agy-claude")
        self.assertEqual(plan(ctx, led), ["a#2: would build on agy-claude"])

    def test_recent_activity_holds_new_builds(self):
        lines, said = self.hold(minutes_ago=5)
        self.assertEqual(lines, [])
        self.assertIn("a#1: hot hold — a Claude session is active in this project", said)

    def test_activity_older_than_the_window_lets_builds_start(self):
        lines, _ = self.hold(minutes_ago=25)          # default window is 20 min
        self.assertEqual(lines, ["a#1: would build on agy-claude"])

    def test_no_activity_at_all_lets_builds_start(self):
        lines, _ = self.hold(minutes_ago=None)
        self.assertEqual(lines, ["a#1: would build on agy-claude"])

    def test_a_raised_window_holds_longer(self):
        lines, _ = self.hold(minutes_ago=25, hot_hold_minutes=30)
        self.assertEqual(lines, [])

    def test_a_project_can_opt_out_of_the_hot_hold(self):
        lines, _ = self.hold(hot_hold=False)
        self.assertEqual(lines, ["a#1: would build on agy-claude"])

    def test_no_hot_hold_let_starts_through_everywhere(self):
        cfg = mk_cfg({"a": proj(hot_hold=True)})
        led = Ledger(":memory:", clock=lambda: NOW)
        ctx = scheduler.Ctx(cfg, led, dry_run=True, hot_hold=False)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "a", 1)
        with mock.patch.object(presence, "last_claude_activity",
                               return_value=NOW - timedelta(minutes=1)):
            lines = plan(ctx, led)
        self.assertEqual(lines, ["a#1: would build on agy-claude"])

    def test_sorts_are_not_gated_by_the_hot_hold(self):
        # sorts are read-only triage: no worktree, no files, so a human
        # session in the project never collides with one
        ctx, led = mk_ctx({"a": proj(hot_hold=True)})
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "a", 1, state="inbox")
        with mock.patch.object(presence, "last_claude_activity",
                               return_value=NOW - timedelta(minutes=1)):
            lines = plan(ctx, led)
        self.assertEqual(lines, ["a#1: would sort on agy-claude"])


class InteractiveLeaseRenewalTests(unittest.TestCase):
    """D6: an interactive lease whose TTL lapses is renewed from Claude
    transcript activity (presence stands in for the hooks), and released
    back to ready when the activity is gone."""

    def setUp(self):
        self.t = {"now": NOW}
        self.led = Ledger(":memory:", clock=lambda: self.t["now"])
        self.addCleanup(self.led.close)
        cfg = mk_cfg({"a": proj()})
        self.ctx = scheduler.Ctx(cfg, self.led, dry_run=True)

    def expired_lease(self):
        self.led.upsert_item("a", 1, state="working", sorted_at=iso(NOW))
        self.led.claim("a", 1, "interactive:you", "interactive", 30)
        self.t["now"] = NOW + timedelta(minutes=45)     # past the 30-min TTL

    def test_recent_claude_activity_renews_the_lease(self):
        self.expired_lease()
        with mock.patch.object(presence, "last_claude_activity",
                               return_value=self.t["now"] - timedelta(minutes=5)):
            tick.expire(self.ctx)
        lease = self.led.lease("a", 1)
        self.assertIsNotNone(lease)
        self.assertEqual(lease["holder"], "interactive:you")
        self.assertEqual(self.led.item("a", 1)["state"], "working")

    def test_no_activity_releases_the_expired_lease(self):
        self.expired_lease()
        with mock.patch.object(presence, "last_claude_activity", return_value=None):
            tick.expire(self.ctx)
        self.assertIsNone(self.led.lease("a", 1))
        self.assertEqual(self.led.item("a", 1)["state"], "ready")

    def test_recent_activity_cannot_revive_a_lease_whose_slot_was_taken(self):
        self.expired_lease()
        self.led.claim("a", 2, "run:2", "auto", 30, max_parallel=1)
        with mock.patch.object(presence, "last_claude_activity",
                               return_value=self.t["now"] - timedelta(minutes=5)):
            tick.expire(self.ctx)
        self.assertIsNone(self.led.lease("a", 1))
        self.assertEqual(self.led.item("a", 1)["state"], "ready")

    def test_relay_heartbeat_does_not_revive_an_expired_lease(self):
        request = {"version": 1, "project": "a", "number": 30,
                   "holder": "work-laptop/run:7", "ttl_minutes": 10}
        lease = remote_lease_operation(
            {**request, "operation": "claim", "kind": "auto"}, self.ctx.cfg, self.led)["lease"]
        self.t["now"] = NOW + timedelta(minutes=11)
        self.assertFalse(remote_lease_operation(
            {**request, "operation": "heartbeat", "epoch": lease["epoch"]},
            self.ctx.cfg, self.led))


class ScheduleHoldTests(unittest.TestCase):
    def test_candidate_holds(self):
        ctx, led = mk_ctx({"a": proj(settle_minutes=10)})
        self.addCleanup(led.close)
        item(led, "a", 1)
        led.upsert_item("a", 1, sorted_at=iso(NOW - timedelta(minutes=2)))
        item(led, "a", 2)
        led.upsert_item("a", 2, depends="[3, 4]")
        item(led, "a", 3, state="done")
        plan(ctx, led)
        self.assertEqual(ctx.holds, [
            {"kind": "settling", "project": "a", "number": 1,
             "until": iso(NOW + timedelta(minutes=8))},
            {"kind": "deps", "project": "a", "number": 2, "on": [4]}])

    def test_schedule_branches(self):
        for kind in ("capacity", "slot", "area", "files", "hot_hold", "lease_host", "no_platform"):
            with self.subTest(kind=kind):
                ctx, led = mk_ctx({"a": proj(max_parallel=2, hot_hold=kind == "hot_hold")}, total=4)
                self.addCleanup(led.close)
                item(led, "a", 1)
                if kind == "capacity":
                    for n in (2, 3):
                        led.create_run(project="a", number=n, role="build", platform="kilo", epoch=1)
                elif kind in ("slot", "area", "files"):
                    item(led, "a", 2, state="verifying")
                    if kind == "slot":
                        item(led, "a", 3, state="verifying")
                    else:
                        field, value = (("labels", '["area:console"]') if kind == "area"
                                        else ("files", '["mahler/tick.py"]'))
                        for n in (1, 2):
                            led.upsert_item("a", n, **{field: value})
                with mock.patch.object(presence, "last_claude_activity", return_value=NOW), \
                     mock.patch.object(led, "remote_error", create=True,
                                       return_value="offline" if kind == "lease_host" else None), \
                     mock.patch.object(router, "pick_for_project", return_value=(None, ["kilo: busy"])):
                    plan(ctx, led)
                expected = {"kind": kind, "project": "a"}
                expected.update({
                    "capacity": {"max_parallel": 2, "holders": []}, "slot": {"verifying": [2, 3]},
                    "area": {"number": 1, "area": "console"},
                    "files": {"number": 1, "files": ["mahler/tick.py"]},
                    "hot_hold": {"number": 1}, "lease_host": {},
                    "no_platform": {"number": 1, "role": "build", "size": "m",
                                    "blockers": {"busy": ["kilo"]}},
                }[kind])
                self.assertEqual(ctx.holds, [expected])

    def test_tick_records_paused_and_scheduled_holds_and_survives_failed_write(self):
        from contextlib import ExitStack
        for paused, fail in ((False, False), (True, False), (False, True)):
            with self.subTest(paused=paused, fail=fail):
                ctx, led = mk_ctx({})
                self.addCleanup(led.close)
                ctx.dry_run = False
                if paused:
                    led.set_kv("paused", "1")
                with ExitStack() as stack:
                    for name in ("compute_burst", "watchdog", "expire", "close_finished_parents",
                                 "refresh_usage", "queue_maintenance", "platform_audit.queue",
                                 "practices_audit.queue",
                                 "ship", "digest.maybe_send", "janitor.maybe_run"):
                        stack.enter_context(mock.patch("mahler.scheduler." + name))
                    stack.enter_context(mock.patch("mahler.scheduler.schedule", side_effect=lambda c, p:
                                                   c.hold("lease_host", project="a")))
                    if fail:
                        stack.enter_context(mock.patch.object(led, "set_kv", side_effect=RuntimeError("disk")))
                    scheduler.tick(ctx)
                if fail:
                    self.assertTrue(any("couldn't record schedule holds" in line for line in ctx.lines))
                else:
                    self.assertEqual(json.loads(led.get_kv("schedule_holds")), {
                        "at": iso(NOW), "holds": [{"kind": "paused"}] if paused else
                        [{"kind": "lease_host", "project": "a"}]})

    def test_post_merge_runs_after_shipping_and_respects_pause(self):
        from contextlib import ExitStack
        for paused in (False, True):
            ctx, led = mk_ctx({})
            self.addCleanup(led.close)
            ctx.dry_run = False
            if paused:
                led.set_kv("paused", "1")
            calls = []
            with ExitStack() as stack:
                for name in ("compute_burst", "watchdog", "expire", "close_finished_parents",
                             "refresh_usage", "queue_maintenance", "platform_audit.queue",
                             "practices_audit.queue", "schedule", "warmup_pass",
                             "relearn_due", "resets.spend_banked", "outbox.drain",
                             "backup.run_ledger", "digest.maybe_send", "janitor.maybe_run"):
                    stack.enter_context(mock.patch("mahler.scheduler." + name, return_value=False))
                stack.enter_context(mock.patch("mahler.scheduler.ship",
                                               side_effect=lambda *a: calls.append("ship")))
                stack.enter_context(mock.patch("mahler.scheduler.post_merge.advance",
                                               side_effect=lambda *a: calls.append("post_merge")))
                scheduler.tick(ctx)
            self.assertEqual(calls, [] if paused else ["ship", "post_merge"])

    def test_snapshot_is_bounded_and_dry_run_does_not_write(self):
        ctx, led = mk_ctx({})
        self.addCleanup(led.close)
        for n in range(205):
            ctx.hold("deps", project="a", number=n, on=[300])
        scheduler.record_holds(ctx)
        self.assertIsNone(led.get_kv("schedule_holds"))
        ctx.dry_run = False
        scheduler.record_holds(ctx)
        self.assertEqual(len(json.loads(led.get_kv("schedule_holds"))["holds"]), 200)

class AccountStartTests(unittest.TestCase):
    """_account_start updates all counters in one place; verify each one."""

    def _make_state(self, cfg):
        return {"total": 0, "in_project": {}, "per_group": {},
                "busy": set(), "tiers": [], "busy_areas": defaultdict(set),
                "busy_files": defaultdict(set), "in_flight": {},
                "hot": {}, "burst_lines": None}

    def test_total_and_project_count_increment(self):
        cfg = mk_cfg({"a": proj()})
        st = self._make_state(cfg)
        tick._account_start(cfg, "agy-claude", "a", None, [], st)
        self.assertEqual(st["total"], 1)
        self.assertEqual(st["in_project"]["a"], 1)
        tick._account_start(cfg, "agy-claude", "a", None, [], st)
        self.assertEqual(st["total"], 2)
        self.assertEqual(st["in_project"]["a"], 2)

    def test_sort_takes_no_project_slot(self):
        cfg = mk_cfg({"a": proj()})
        st = self._make_state(cfg)
        tick._account_start(cfg, "agy-claude", "a", None, [], st, role="sort")
        self.assertEqual(st["total"], 1)
        self.assertEqual(st["in_project"], {})

    def test_area_added_to_busy_areas(self):
        cfg = mk_cfg({"a": proj()})
        st = self._make_state(cfg)
        tick._account_start(cfg, "agy-claude", "a", "router", [], st)
        self.assertIn("router", st["busy_areas"]["a"])

    def test_none_area_not_added(self):
        cfg = mk_cfg({"a": proj()})
        st = self._make_state(cfg)
        tick._account_start(cfg, "agy-claude", "a", None, [], st)
        self.assertEqual(st["busy_areas"]["a"], set())

    def test_files_added_to_busy_files(self):
        cfg = mk_cfg({"a": proj()})
        st = self._make_state(cfg)
        tick._account_start(cfg, "agy-claude", "a", None, ["mahler/tick.py", "mahler/gh.py"], st)
        self.assertEqual(st["busy_files"]["a"], {"mahler/tick.py", "mahler/gh.py"})

    def test_quota_group_incremented_and_busy_set_updated(self):
        cfg = mk_cfg({"a": proj()}, max_runs=1)
        st = self._make_state(cfg)
        tick._account_start(cfg, "claude", "a", None, [], st)
        group = cfg["platforms"]["claude"].get("quota_group", "claude")
        self.assertEqual(st["per_group"][group], 1)
        # claude and claude-opus share the "claude" quota_group with max_runs=1
        self.assertIn("claude", st["busy"])
        self.assertIn("claude-opus", st["busy"])

    def test_tier_appended(self):
        cfg = mk_cfg({"a": proj()})
        st = self._make_state(cfg)
        self.assertEqual(st["tiers"], [])
        tick._account_start(cfg, "agy-claude", "a", None, [], st)
        self.assertEqual(len(st["tiers"]), 1)
        tier = router.tier_of(cfg["platforms"]["agy-claude"])
        self.assertEqual(st["tiers"][0], tier)


class ScheduleStateUpdateTests(unittest.TestCase):
    """schedule() updates accounting after a successful start but not
    after a rejected or failed start — the issue's Done-when #3."""

    def test_successful_dry_run_updates_accounting(self):
        """A dry-run 'would build' still counts toward totals so later
        candidates see accurate headroom within the same schedule pass."""
        ctx, led = mk_ctx({"a": proj(max_parallel=1)}, total=2)
        self.addCleanup(led.close)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "a", 1, age_minutes=30)
        item(led, "a", 2, age_minutes=10)
        lines = plan(ctx, led)
        # max_parallel=1 so only one starts
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0], "a#1: would build on agy-claude")
        # The second item is held back by capacity, proving accounting was updated
        self.assertTrue(any("a: at capacity" in l for l in ctx.lines))

    def test_failed_start_does_not_update_accounting(self):
        """When start() returns False (e.g. lease conflict), the item's slot
        is not consumed — a later candidate in the same project can still start."""
        ctx, led = mk_ctx({"a": proj(max_parallel=2), "b": proj()}, total=3, max_runs=3)
        self.addCleanup(led.close)
        ctx.dry_run = False  # need real start path
        seed(led, **{p: (10, 10) for p in ("claude", "agy-claude", "agy-gemini")})
        item(led, "a", 1, age_minutes=30)
        item(led, "a", 2, age_minutes=20)
        item(led, "b", 3, age_minutes=10)
        # Mock start: first call fails (returns False), rest succeed
        call_count = [0]
        def mock_start(ctx, project, item_arg, role, platform, **kw):
            call_count[0] += 1
            if call_count[0] == 1:
                return False
            return True  # pretend it succeeded
        with mock.patch.object(platforms, "available", return_value=True), \
             mock.patch.object(tick, "start", side_effect=mock_start):
            tick.schedule(ctx, list(config.enabled_projects(ctx.cfg)))
        # start was called at least twice — the first failure didn't consume
        # the slot, so subsequent candidates were still attempted
        self.assertGreaterEqual(call_count[0], 2)

    def test_rejected_candidate_does_not_pollute_busy_areas(self):
        """An ineligible candidate (e.g. area collision) must not add its
        area to busy_areas — only successful starts update collision sets."""
        ctx, led = mk_ctx({"a": proj(max_parallel=2)}, total=2, max_runs=2)
        self.addCleanup(led.close)
        seed(led, **{"agy-claude": (10, 10)})
        # Item 1 is running with area:router → seeds busy_areas
        led.upsert_item("a", 1, state="working", labels='["area:router"]')
        led.create_run(project="a", number=1, role="build", platform="agy-claude", epoch=1)
        # Item 2 also has area:router → should be held by collision
        led.upsert_item("a", 2, state="ready", priority=2, labels='["area:router"]',
                        state_changed_at=iso(NOW - timedelta(minutes=20)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        # Item 3 has area:scheduler → should NOT be blocked
        led.upsert_item("a", 3, state="ready", priority=2, labels='["area:scheduler"]',
                        state_changed_at=iso(NOW - timedelta(minutes=10)),
                        sorted_at=iso(NOW - timedelta(days=1)))
        lines = plan(ctx, led)
        # Item 2 is blocked, item 3 starts — the rejected item 2 did not
        # accidentally add "router" a second time or pollute anything
        self.assertTrue(any("a#2: waiting — area:router" in l for l in ctx.lines))
        self.assertEqual(lines, ["a#3: would build on agy-claude"])


if __name__ == "__main__":
    unittest.main()


class ProjectPauseTests(unittest.TestCase):
    def test_paused_project_starts_nothing_and_other_project_takes_the_slot(self):
        ctx, led = mk_ctx({"a": proj(repo="x/a", path="/tmp/a", max_parallel=2),
                           "b": proj(repo="x/b", path="/tmp/b", max_parallel=2)},
                          total=2, max_runs=3)
        self.addCleanup(led.close)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "a", 1, state="working")
        led.create_run(project="a", number=1, role="build", platform="agy-claude", epoch=1)
        item(led, "a", 2, age_minutes=30)
        item(led, "a", 3, state="inbox", age_minutes=30)
        item(led, "b", 4, age_minutes=5)
        led.set_kv(config.project_pause_key("a"), "1")

        lines = plan(ctx, led)

        self.assertEqual(lines, ["b#4: would build on agy-claude"])
        self.assertIn({"kind": "project_paused", "project": "a"}, ctx.holds)
        self.assertEqual(len(led.active_runs("a")), 1)  # still running, still counted

    def test_resumed_project_is_eligible_again(self):
        ctx, led = mk_ctx({"a": proj(repo="x/a", path="/tmp/a")})
        self.addCleanup(led.close)
        seed(led, **{"agy-claude": (10, 10)})
        item(led, "a", 2)
        led.set_kv(config.project_pause_key("a"), "0")
        self.assertEqual(plan(ctx, led), ["a#2: would build on agy-claude"])

class CodexDefaultRunTests(unittest.TestCase):
    """Default-model Codex runs record the account's configured model (mahler#1972)."""

    def test_default_model_codex_run_records_model_and_configures_empty(self):
        import tempfile
        import os
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "config.toml"), "w") as f:
                f.write('model = "gpt-5.6-sol"\n')
            ctx, led = mk_ctx({"a": proj(routing={"build": ["codex"]})})
            self.addCleanup(led.close)
            ctx.cfg["platforms"]["codex"] = {"enabled": True, "kind": "codex", "model": "",
                                             "env": {"CODEX_HOME": tmp}}
            ctx.cfg.setdefault("prices", {})["gpt-5.6-sol"] = {"in": 1.0, "out": 2.0}
            item(led, "a", 1)
            prep = {"run_dir": "/tmp/r", "worktree": "/tmp/w", "branch": "b",
                    "base_ref": "origin/main", "replayed": False, "kept": None,
                    "head_sha": "a" * 40}
            launched = {"pid": 1, "worktree": "/tmp/w", "branch": "b", "base_ref": "origin/main",
                        "log_path": "/tmp/l", "status_path": "/tmp/e"}
            with mock.patch.object(tick.runner, "prepare", return_value=prep), \
                    mock.patch.object(tick.runner, "launch", return_value=launched), \
                    mock.patch.dict(os.environ, {"CODEX_HOME": tmp}):
                ok = tick.start(ctx, "a", {"project": "a", "number": 1, "title": "t",
                                           "labels": "[]", "attempts": 0}, "build", "codex")
                self.assertTrue(ok, "codex run should launch")
            run = led.last_run("a", 1)
            self.assertEqual(run["model"], "gpt-5.6-sol")
            self.assertEqual(run["configured_model"], "")
            from mahler import run_usage
            cols = run_usage.columns({"tokens": {"in": 1000000, "out": 1000000}}, run, ctx.cfg)
            self.assertEqual(cols["model"], "gpt-5.6-sol")
            self.assertAlmostEqual(cols["cost_usd"], 3.0)


class ShipReservationTests(unittest.TestCase):
    """D63 (mahler#2328): fixes and reviews that can launch get slots ahead of
    sorts and plan-checks. Each `tick` here runs the scheduler's passes in tick
    order: schedule, ship, then the backfill of whatever ship did not use."""

    def setUp(self):
        from mahler import cline_free
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(mock.patch.object(config, "RUNS_DIR", tmp.name))
        self.enterContext(mock.patch.object(cline_free, "fetch_free_models", return_value=None))
        self.enterContext(mock.patch.object(platforms, "probe_cline_model", return_value=None))
        self.enterContext(mock.patch.object(platforms, "available", return_value=True))
        self.gh = FakeGH()
        self.enterContext(mock.patch.object(scheduler.Ctx, "gh", return_value=self.gh))
        self.enterContext(mock.patch.object(scheduler.Ctx, "ping"))
        self.enterContext(mock.patch.object(tick, "start", side_effect=self.fake_start))
        self.enterContext(mock.patch.object(ship, "start", side_effect=self.fake_start))
        self.started = []

    def fake_start(self, ctx, project, item, role, platform, handoff_from=None, **_kw):
        n = item["number"]
        run_id = ctx.led.create_run(project=project, number=n, role=role,
                                    platform=platform, epoch=0, status="running")
        lease, _ = ctx.led.claim(project, n, f"run:{run_id}", "auto", 60,
                                 platform=platform, run_id=run_id,
                                 capacity=role != "sort", handoff_from=handoff_from)
        if lease is None:
            ctx.led.update_run(run_id, status="ended", outcome="not claimed")
            return False
        self.started.append((role, f"{project}#{n}", platform))
        return True

    def mk(self, names=("pr", "a", "b", "c", "d", "e"), max_runs=6, **over):
        projects = {name: proj(path=f"/tmp/{name}", **over) for name in names}
        cfg = mk_cfg(projects, total=4, max_runs=max_runs)
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        seed(led, **{p: (10, 10) for p in ("claude", "agy-claude", "agy-gemini")})
        return scheduler.Ctx(cfg, led, dry_run=False), led

    def red_pr(self, led, project="pr", number=5, ci="red"):
        """A verifying item whose PR the last ship pass saw with this CI state."""
        led.upsert_item(project, number, state="verifying", priority=2, title="red",
                        branch="mahler/5-x", sorted_at=iso(NOW))
        led.upsert_item(project, number, pr=88)
        led.set_kv(f"ci:{project}#{number}:88",
                   json.dumps({"state": ci, "base": "main", "sha": "abc123"}))
        self.gh.rollup = [{"state": {"red": "FAILURE", "pending": "PENDING"}[ci]}]

    def queue_triage(self, led, projects="abcde"):
        for i, name in enumerate(projects):
            item(led, name, 10 + i, state="inbox", age_minutes=60)
            item(led, name, 20 + i, state="plan-check", age_minutes=60)

    def busy(self, led, *names):
        """Unrelated runs already holding slots."""
        for name in names:
            led.create_run(project=name, number=900, role="sort",
                           platform="agy-gemini", epoch=0, status="running")

    def tick(self, ctx):
        projects = list(config.enabled_projects(ctx.cfg))
        tick.schedule(ctx, projects)
        before_ship = list(self.started)
        ship.ship(ctx, projects)
        ship_reserve.backfill(ctx)
        return before_ship

    def roles(self):
        return [role for role, _ref, _platform in self.started]

    def held(self, ctx):
        return {(f"{h['project']}#{h['number']}", h["rule"])
                for h in ctx.holds if h["kind"] == "ship_reserved"}

    def test_red_ci_fix_starts_ahead_of_queued_sorts(self):
        ctx, led = self.mk()
        self.red_pr(led)
        self.queue_triage(led)
        before_ship = self.tick(ctx)
        self.assertEqual(len(before_ship), 3, self.started)
        self.assertNotIn("fix", [role for role, *_ in before_ship])
        self.assertEqual([ref for role, ref, _ in self.started if role == "fix"], ["pr#5"])
        self.assertEqual(len(led.active_runs()), 4)
        self.assertTrue(self.held(ctx))

    def test_sorts_fill_every_slot_when_no_fix_or_review_can_launch(self):
        ctx, led = self.mk()
        self.red_pr(led, ci="pending")
        self.queue_triage(led)
        before_ship = self.tick(ctx)
        self.assertEqual(len(before_ship), 4, self.started)
        self.assertNotIn("fix", self.roles())
        self.assertEqual(self.held(ctx), set())

    def test_fix_blocked_by_a_launch_breaker_or_lease_reserves_nothing(self):
        def breaker(led):
            led.set_kv("launch_broken:pr", json.dumps(
                {"retry_at": iso(NOW + timedelta(hours=1))}))

        def session(led):
            led.claim("pr", 5, "session:mike", "interactive", 60)

        for name, block in (("none", None), ("breaker", breaker), ("lease", session)):
            with self.subTest(name):
                ctx, led = self.mk()
                self.red_pr(led)
                if block:
                    block(led)
                projects = list(config.enabled_projects(ctx.cfg))
                held = ship_reserve.reservations(
                    ctx, projects, tick._init_schedule_state(ctx, projects))
                self.assertEqual([e["number"] for e in held], [] if block else [5])

    def test_sort_in_the_blocked_project_never_takes_the_last_slot(self):
        ctx, led = self.mk()
        self.red_pr(led)
        self.busy(led, "d", "e")
        item(led, "pr", 9, state="inbox", priority=1)
        item(led, "a", 10, state="inbox", priority=3)
        self.tick(ctx)
        self.assertEqual(sorted((role, ref) for role, ref, _ in self.started),
                         [("fix", "pr#5"), ("sort", "a#10")])
        self.assertEqual(self.held(ctx), {("pr#9", "build_slot")})

    def test_sort_cannot_take_the_reserved_platform_slot(self):
        ctx, led = self.mk(max_runs=1)
        ctx.cfg["routing"] = {role: ["agy-claude"]
                              for role in ("sort", "plan", "build", "fix", "review")}
        self.red_pr(led)
        item(led, "a", 10, state="inbox", priority=1)
        before_ship = self.tick(ctx)
        self.assertEqual(before_ship, [])
        self.assertEqual(self.started, [("fix", "pr#5", "agy-claude")])
        self.assertEqual(self.held(ctx), {("a#10", "platform")})

    def test_unused_reservation_goes_back_to_a_sort_in_the_same_tick(self):
        ctx, led = self.mk()
        self.red_pr(led)
        self.queue_triage(led)
        # CI went pending since the last ship pass: the reserved fix never starts.
        self.gh.rollup = [{"state": "PENDING"}]
        before_ship = self.tick(ctx)
        self.assertEqual(len(before_ship), 3, self.started)
        self.assertEqual(len(self.started), 4)
        self.assertNotIn("fix", self.roles())

    def test_waiting_no_change_review_holds_the_only_slot(self):
        """The host cap can fall to 1; a review parked for capacity still wins."""
        ctx, led = self.mk(names=("pr", "a"))
        ctx.cfg["concurrency"]["total"] = 1
        led.upsert_item("pr", 5, state="verifying", title="no change", sorted_at=iso(NOW))
        no_change.save(led, "pr", 5, {"phase": "waiting", "base_sha": "base0",
                                      "inconclusive": 0, "run_id": 1})
        waits.hold(led, "pr", 5, "capacity", "every run slot is busy",
                   resume="verifying", wake={"role": "review"})
        led.clock = lambda: NOW + timedelta(days=1)
        seed(led, **{p: (10, 10) for p in ("claude", "agy-claude", "agy-gemini")})
        item(led, "a", 10, state="inbox", priority=1)
        projects = list(config.enabled_projects(ctx.cfg))
        tick.schedule(ctx, projects)
        self.assertEqual(self.started, [])
        self.assertEqual(self.held(ctx), {("a#10", "slot")})
