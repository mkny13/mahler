"""Launch availability must not consume an item's implementation budget."""

import json
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

import tests
from mahler import capacity, config, platforms, review_stall, runner, scheduler, ship, tick
from mahler.ledger import Ledger, iso
from tests.test_schedule import NOW, item, mk_cfg, proj, seed


class LaunchCapacityTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(config, "RUNS_DIR", tmp))

    def pinned_context(self, state="ready", total=2):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        cfg = mk_cfg({"a": proj(max_parallel=2)}, total=total)
        cfg["platforms"]["claude"]["metered"] = False
        ctx = scheduler.Ctx(cfg, led)
        ctx.ping = mock.Mock()
        gh = mock.Mock()
        gh.find_comment.return_value = None
        ctx.gh = mock.Mock(return_value=gh)
        item(led, "a", 1, state=state)
        led.upsert_item("a", 1, pin="claude")
        return ctx, led, gh

    def schedule_pin(self, ctx):
        with mock.patch.object(platforms, "available", return_value=True), \
                mock.patch("mahler.tick.start", return_value=False) as start:
            tick.schedule(ctx, list(config.enabled_projects(ctx.cfg)))
        return start

    def test_pinned_hard_blocked_platform_alerts_and_comments_after_threshold(self):
        for state in ("ready", "inbox"):
            with self.subTest(state=state):
                ctx, led, gh = self.pinned_context(state)
                reason = "no confirmed grant covers now — spending refused (DESIGN D41)"
                with mock.patch("mahler.router.usage_state", return_value=("hard", reason)):
                    self.schedule_pin(ctx).assert_not_called()
                    self.assertEqual(led.get_kv("pin-blocked:a#1:claude"), iso(NOW))
                    led.now = lambda: NOW + timedelta(hours=4) - timedelta(seconds=1)
                    self.schedule_pin(ctx)
                    gh.comment.assert_not_called()
                    ctx.ping.assert_not_called()
                    led.now = lambda: NOW + timedelta(hours=4)
                    self.schedule_pin(ctx).assert_not_called()
                    self.schedule_pin(ctx)
                gh.comment.assert_called_once()
                body = gh.comment.call_args.args[1]
                for expected in ("<!-- mahler:agent -->", "<!-- mahler:pin-blocked -->",
                                 "claude", reason, "mahler grant", "platform:claude"):
                    self.assertIn(expected, body)
                ctx.ping.assert_called_once()
                self.assertEqual(ctx.ping.call_args.kwargs.get("priority", "default"), "default")
                self.assertIsNotNone(led.get_kv("pin-blocked-alerted:a#1:claude"))
                self.assertEqual(led.item("a", 1)["pin"], "claude")

    def test_pinned_block_cleanup_on_recovery_removal_or_change(self):
        for recovery in ("available", "removed", "changed"):
            with self.subTest(recovery=recovery):
                ctx, led, gh = self.pinned_context()
                ctx.cfg["platforms"]["claude"]["enabled"] = False
                self.schedule_pin(ctx)
                led.now = lambda: NOW + timedelta(hours=4)
                self.schedule_pin(ctx)
                self.assertIsNotNone(led.get_kv("pin-blocked:a#1:claude"))
                self.assertIsNotNone(led.get_kv("pin-blocked-alerted:a#1:claude"))
                if recovery == "available":
                    ctx.cfg["platforms"]["claude"]["enabled"] = True
                else:
                    led.upsert_item("a", 1, pin=None if recovery == "removed" else "agy-claude")
                    ctx.cfg["platforms"]["agy-claude"]["metered"] = False
                self.schedule_pin(ctx).assert_called_once()
                self.assertIsNone(led.get_kv("pin-blocked:a#1:claude"))
                self.assertIsNone(led.get_kv("pin-blocked-alerted:a#1:claude"))

    def test_pinned_refusals_observed_without_slots_and_account_never_crossed(self):
        for refusal in ("disabled", "account", "no_credit", "blocked"):
            with self.subTest(refusal=refusal):
                ctx, led, gh = self.pinned_context(total=0)
                if refusal == "disabled":
                    ctx.cfg["platforms"]["claude"]["enabled"] = False
                elif refusal == "account":
                    ctx.cfg["platforms"]["claude"]["account"] = "work"
                with mock.patch("mahler.router.usage_state", return_value=(
                        refusal if refusal in ("no_credit", "blocked") else "ok", "refused")):
                    self.schedule_pin(ctx)
                    self.assertIsNotNone(led.get_kv("pin-blocked:a#1:claude"))
                    led.now = lambda: NOW + timedelta(hours=4)
                    ctx.cfg["concurrency"]["total"] = 2
                    self.schedule_pin(ctx).assert_not_called()
                gh.comment.assert_called_once()
                ctx.ping.assert_called_once()

    def test_soft_wait_and_dry_run_do_not_record_or_alert(self):
        for dry_run, state in ((False, "soft"), (False, "stale"), (True, "hard")):
            ctx, led, gh = self.pinned_context()
            ctx.dry_run = dry_run
            with mock.patch("mahler.router.usage_state", return_value=(state, "wait")):
                self.schedule_pin(ctx)
                led.now = lambda: NOW + timedelta(hours=5)
                self.schedule_pin(ctx)
            self.assertIsNone(led.get_kv("pin-blocked:a#1:claude"))
            gh.comment.assert_not_called()
            ctx.ping.assert_not_called()

    def test_resume_fix_gets_new_run_lease_and_current_rendered_prompt(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        ctx = scheduler.Ctx(mk_cfg({"a": proj(max_parallel=1)}), led)
        ctx.ping = mock.Mock()
        item(led, "a", 1)
        led.upsert_item("a", 1, branch="mahler/existing-pr", pr=88)
        source = led.create_run(project="a", number=1, role="build", platform="claude",
                                epoch=1, status="ended", session_id="saved-id")
        old, _ = led.claim("a", 1, "conductor", "auto", 30, capacity=False)
        prep = dict(worktree="/new/worktree", run_dir="/new/run",
                    branch="mahler/existing-pr", base_ref="origin/mahler/existing-pr")
        current_prompt = "Full current fix recipe, latest CI log and review findings"
        with mock.patch("mahler.tick.runner.prepare", return_value=prep) as prepare, \
                mock.patch("mahler.tick.prompt.build", return_value=current_prompt) as render, \
                mock.patch("mahler.tick.runner.launch", return_value={
                    "pid": 123, "worktree": prep["worktree"], "branch": prep["branch"],
                    "base_ref": prep["base_ref"], "log_path": "/new/run/agent.log",
                    "status_path": "/new/run/exit"}) as launch, \
                mock.patch("mahler.launch_health.succeeded"), \
                mock.patch.object(ctx, "gh", return_value=mock.Mock()):
            self.assertTrue(tick.start(ctx, "a", led.item("a", 1), "fix", "claude",
                handoff_from=("conductor", old["epoch"]), context="new CI log",
                resume_from=source))
        lease = led.lease("a", 1)
        self.assertNotEqual(lease["run_id"], source)
        self.assertGreater(lease["epoch"], old["epoch"])
        new = led.run(lease["run_id"])
        self.assertEqual(new["role"], "fix")
        self.assertEqual(new["branch"], "mahler/existing-pr")
        self.assertEqual(new["log_path"], "/new/run/agent.log")
        self.assertEqual(prepare.call_args.args[-1], new["id"])
        self.assertEqual(render.call_args.kwargs["context"], "new CI log")
        self.assertEqual(launch.call_args.args[5:],
                         (new["id"], lease["epoch"], current_prompt, prep))
        self.assertEqual(launch.call_args.kwargs, {"resume_from": source})

    def test_fix_launch_external_worktree_conflict_waits(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        cfg = mk_cfg({"a": proj(max_parallel=1)}, total=1)
        ctx = scheduler.Ctx(cfg, led)
        ctx.ping = mock.Mock()
        item(led, "a", 1)
        led.upsert_item("a", 1, state="verifying", branch="pr-head", pr=88)
        old, _ = led.claim("a", 1, "conductor", "auto", 30, capacity=False)
        with mock.patch("mahler.tick.runner.prepare",
                        side_effect=runner.WorktreeConflict("pr-head", "/interactive/tree")) as prepare, \
                mock.patch("mahler.tick.runner.launch") as launch, \
                mock.patch("mahler.launch_health.failed") as failed:
            self.assertFalse(tick.start(ctx, "a", led.item("a", 1), "fix", "claude",
                                      handoff_from=("conductor", old["epoch"])))
            self.assertEqual(led.item("a", 1)["state"], "waiting")
            record = json.loads(led.get_kv("wait:a#1"))
            self.assertEqual((record["cause"], record["resume"]), ("worktree_conflict", "verifying"))
            self.assertIn("/interactive/tree", record["reason"])
            self.assertIn("pr-head", record["reason"])
            self.assertIsNone(led.lease("a", 1))
            for minute in (30, 60, 360):
                led.now = lambda m=minute: NOW + timedelta(minutes=m)
                ship._ship_project(ctx, "a")
                tick.schedule(ctx, list(config.enabled_projects(cfg)))
            self.assertEqual(prepare.call_count, 1)
            launch.assert_not_called()
            failed.assert_not_called()
        ctx.ping.assert_not_called()

    def test_three_launch_failures_preserve_budget_and_retry_after_backoff(self):
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        cfg = mk_cfg({"a": proj(max_parallel=1)}, total=1)
        ctx = scheduler.Ctx(cfg, led)
        ctx.ping = mock.Mock()
        item(led, "a", 1)
        led.upsert_item("a", 1, attempts=2, esc_tier=1, esc_fails=1)
        with mock.patch("mahler.tick.runner.prepare",
                        side_effect=OSError("temporarily unavailable")) as prepare, \
             mock.patch("mahler.launch_health.version._short_head", return_value="abc1234"):
            for _ in range(3):
                self.assertFalse(tick.start(ctx, "a", led.item("a", 1), "build", "claude"))
            current = led.item("a", 1)
            self.assertEqual((current["state"], current["attempts"], current["esc_tier"],
                              current["esc_fails"]), ("parked", 2, 1, 1))   # #1523: third identical failure parks
            self.assertIsNone(led.lease("a", 1))
            self.assertFalse(tick.start(ctx, "a", current, "build", "claude"))
            self.assertEqual(prepare.call_count, 3)
            self.assertIsNotNone(led.get_kv("launch_broken:a"))
            led.now = lambda: NOW + timedelta(minutes=30)
            self.assertFalse(tick.start(ctx, "a", current, "build", "claude"))
            self.assertEqual(prepare.call_count, 4)
            self.assertEqual(led.item("a", 1)["attempts"], 2)


class DependencyWaitSlotTests(unittest.TestCase):
    """A verifying item held on its CI-blocker dependency must not starve it (mahler#2253)."""

    def setUp(self):
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(mk_cfg({"a": proj(max_parallel=1)}, total=3), self.led)
        self.ctx.ping = mock.Mock()
        item(self.led, "a", 1, state="verifying")
        self.led.upsert_item("a", 1, pr=8, files='["pkg.json"]')
        self.led.set_kv("blocked-deps:a#1", "[2]")
        item(self.led, "a", 2)
        self.led.upsert_item("a", 2, files='["pkg.json"]')
        item(self.led, "a", 3)
        seed(self.led, **{"agy-claude": (10, 10)})

    def numbers(self, calls):
        return [c.args[2]["number"] for c in calls]

    def run_tick(self):
        projects = list(config.enabled_projects(self.ctx.cfg))
        with mock.patch.object(platforms, "available", return_value=True), \
                mock.patch("mahler.tick.start", return_value=True) as start:
            tick.schedule(self.ctx, projects)
        return self.numbers(start.call_args_list)

    def test_dependency_builds_despite_overlapping_files_and_full_slot(self):
        self.assertEqual(self.run_tick(), [2])

    def test_unrelated_item_still_waits_for_the_slot(self):
        self.led.set_state("a", 2, "done")
        self.assertEqual(self.run_tick(), [])
        self.assertTrue(any(h["kind"] == "slot" for h in self.ctx.holds))

    def test_shipped_dependency_grants_no_exemption(self):
        self.led.set_state("a", 2, "shipped")
        self.assertEqual(self.run_tick(), [])

    def test_unrelated_item_waits_even_when_dependency_starts(self):
        self.assertEqual(self.run_tick(), [2])
        self.assertNotIn(3, self.run_tick())


class CapacityObservationTests(unittest.TestCase):
    """The scheduler observes waiting work every tick (mahler#734)."""

    def setUp(self):
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)

    def ctx(self, projects=None, total=3, dry_run=False):
        cfg = mk_cfg(projects or {"a": proj(max_parallel=3)}, total=total)
        ctx = scheduler.Ctx(cfg, self.led, dry_run=dry_run)
        ctx.ping = mock.Mock()
        return ctx

    def schedule(self, ctx, start=False):
        projects = [p for p in scheduler.config.enabled_projects(ctx.cfg)]
        with mock.patch.object(platforms, "available", return_value=True), \
             mock.patch("mahler.tick.start", return_value=start) as started:
            tick.schedule(ctx, projects)
        ctx.capacity.flush()
        return started

    def rows(self):
        return {(r["project"], r["number"], r["role"]): r
                for r in map(dict, self.led.capacity_intervals())}

    def test_sort_plan_and_build_waits_are_recorded_with_platform_reasons(self):
        ctx = self.ctx()
        item(self.led, "a", 1, state="inbox")
        item(self.led, "a", 2, state="inbox")
        self.led.upsert_item("a", 2, labels=json.dumps(["type:goal"]))
        item(self.led, "a", 3)
        self.led.upsert_item("a", 3, labels=json.dumps(["size:m"]))
        for name in ("claude", "claude-opus", "agy-gemini", "agy-claude"):
            self.led.record_usage(name, "5h", 100, iso(NOW + timedelta(hours=3)))
            self.led.record_usage(name, "weekly", 100, iso(NOW + timedelta(hours=3)))
        self.schedule(ctx)
        rows = self.rows()
        self.assertEqual(rows[("a", 2, "sort")]["routing_role"], "plan")
        self.assertEqual(rows[("a", 1, "sort")]["routing_role"], "sort")
        build = rows[("a", 3, "build")]
        self.assertEqual((build["size"], build["effective_size"]), ("m", "m"))
        self.assertEqual(json.loads(build["blockers"]), ["no_platform"])
        plats = json.loads(build["platforms"])
        self.assertEqual(plats["agy-claude"]["reasons"], ["quota"])
        self.assertEqual(plats["copilot"]["reasons"], ["size", "unknown"])     # stale, not quota
        self.assertEqual(plats["jetstream"]["reasons"], ["disabled", "route", "size"])
        self.assertEqual(plats["agy-claude"]["cost"], "free")

    def test_launch_is_recorded_only_after_start_succeeds(self):
        ctx = self.ctx()
        item(self.led, "a", 3)
        seed(self.led, **{"agy-claude": (10, 10)})
        self.schedule(ctx, start=False)
        row = self.rows()[("a", 3, "build")]
        self.assertEqual(json.loads(row["blockers"]), ["start_failed"])
        self.assertEqual(json.loads(row["platforms"])["agy-claude"]["reasons"], ["unknown"])
        self.assertIsNone(row["launch_run_id"])

    def test_real_start_marks_the_interval_launched(self):
        ctx = self.ctx()
        item(self.led, "a", 3)
        seed(self.led, **{"agy-claude": (10, 10)})
        self.schedule(ctx)            # one waiting tick first
        ctx.capacity.obs.clear()
        it = self.led.item("a", 3)
        gh = mock.Mock()
        with mock.patch.object(ctx, "gh", return_value=gh), \
             mock.patch("mahler.tick.runner.prepare", return_value={"branch": "b"}), \
             mock.patch("mahler.tick.prompt.build", return_value="p"), \
             mock.patch("mahler.tick.runner.launch", return_value={"branch": "b"}):
            self.assertTrue(tick.start(ctx, "a", it, "build", "agy-claude", size="m"))
        ctx.capacity.flush()
        row = self.rows()[("a", 3, "build")]
        self.assertEqual((row["open"], row["end_reason"], row["launched_platform"]),
                         (0, "launched", "agy-claude"))
        self.assertIsNotNone(row["launch_run_id"])

    def test_paused_tick_stays_observable(self):
        ctx = self.ctx()
        item(self.led, "a", 3)
        item(self.led, "a", 1, state="inbox")
        capacity.of(ctx).observe_paused([{"name": "a"}])
        ctx.capacity.flush()
        rows = self.rows()
        self.assertEqual(json.loads(rows[("a", 3, "build")]["blockers"]), ["paused"])
        self.assertEqual(json.loads(rows[("a", 1, "sort")]["blockers"]), ["paused"])

    def test_full_global_slots_preserve_escalated_routing_metadata_through_launch(self):
        ctx = self.ctx(total=1)
        seed(self.led, **{"agy-claude": (10, 10)})
        item(self.led, "a", 3)
        self.led.upsert_item("a", 3, labels=json.dumps(["size:s"]), esc_tier=2)
        self.led.create_run(project="a", number=9, role="build", platform="agy-gemini",
                            epoch=0, status="running")
        self.schedule(ctx)
        row = self.rows()[("a", 3, "build")]
        self.assertEqual(json.loads(row["blockers"]), ["global_slots"])
        self.assertEqual(json.loads(row["platforms"])["agy-claude"]["reasons"], ["eligible"])
        self.assertEqual((row["size"], row["effective_size"], row["required_tier"]),
                         ("s", "m", 2))

        ctx.capacity.launched("a", 3, "build", 42, "agy-claude")
        ctx.capacity.flush()
        row = self.rows()[("a", 3, "build")]
        self.assertEqual((row["open"], row["end_reason"], row["launch_run_id"]),
                         (0, "launched", 42))
        self.assertEqual((row["size"], row["effective_size"], row["required_tier"]),
                         ("s", "m", 2))

    def test_item_blockers_are_recorded(self):
        ctx = self.ctx({"a": proj(max_parallel=1), "b": proj(max_parallel=2, settle_minutes=30)})
        seed(self.led, **{"agy-claude": (10, 10)})
        item(self.led, "a", 1)
        self.led.create_run(project="a", number=9, role="build", platform="agy-gemini",
                            epoch=0, status="running")
        item(self.led, "b", 2)
        self.led.upsert_item("b", 2, sorted_at=iso(NOW))
        item(self.led, "b", 3)
        self.led.upsert_item("b", 3, depends=json.dumps([{"repo": "x/y", "number": 99}]))
        self.schedule(ctx)
        rows = self.rows()
        self.assertEqual(json.loads(rows[("a", 1, "build")]["blockers"]), ["project_slots"])
        self.assertEqual(json.loads(rows[("b", 2, "build")]["blockers"]), ["settling"])
        self.assertEqual(json.loads(rows[("b", 3, "build")]["blockers"]), ["deps"])

    def test_launch_breaker_is_an_item_blocker(self):
        ctx = self.ctx()
        item(self.led, "a", 3)
        with mock.patch("mahler.tick.launch_health.allowed", return_value=False):
            self.schedule(ctx)
        self.assertEqual(json.loads(self.rows()[("a", 3, "build")]["blockers"]),
                         ["launch_breaker"])

    def test_future_capacity_wait_reserves_immediately_when_busy_slot_frees(self):
        from mahler import ship_reserve, waits

        ctx = self.ctx(total=1)
        ctx.cfg["routing"]["review"] = ["agy-claude"]
        seed(self.led, **{"agy-claude": (10, 10)})
        self.led.upsert_item("a", 8, state="waiting", pr=88, labels='["size:m"]',
                             state_changed_at=iso(NOW))
        self.led.set_kv("ci:a#8:88", json.dumps({"state": "green", "sha": "head"}))
        since = iso(NOW - timedelta(hours=80))
        waits.hold(self.led, "a", 8, "capacity", "older review wait",
                   resume="verifying", wake={"role": "review"}, since=since, checks=7)
        record = waits.load(self.led, "a", 8)
        record["next_at"] = iso(NOW + timedelta(hours=6))
        self.led.set_kv(waits.key("a", 8), json.dumps(record))
        busy_run = self.led.create_run(project="elsewhere", number=1, role="review",
                                       platform="agy-claude", epoch=1, status="running")
        projects = [{"name": "a"}]
        st = tick._init_schedule_state(ctx, projects)
        self.assertEqual(ship_reserve._due_capacity_waits(ctx, "a")[0]["number"], 8)
        self.assertEqual(ship_reserve.reservations(ctx, projects, st), [])

        self.led.update_run(busy_run, status="ended", outcome="DONE", ended_at=iso(NOW))
        st = tick._init_schedule_state(ctx, projects)
        held = ship_reserve.reservations(ctx, projects, st)
        self.assertEqual([(entry["project"], entry["number"], entry["role"])
                          for entry in held], [("a", 8, "review")])
        self.assertEqual(held[0]["platform"], "agy-claude")

    def test_ineligible_oldest_wait_does_not_block_next_project_reservation(self):
        from mahler import ship_reserve, waits

        ctx = self.ctx(
            {"a": proj(max_parallel=2), "b": proj(max_parallel=2)}, total=3)
        seed(self.led, **{"agy-claude": (10, 10)})
        for project, number, pr, state in (
                ("a", 1, 81, "waiting"), ("b", 2, 82, "verifying")):
            self.led.upsert_item(project, number, state=state, pr=pr,
                                 labels='["size:m"]', priority=2)
            self.led.set_kv(f"ci:{project}#{number}:{pr}",
                            json.dumps({"state": "green", "sha": "head"}))
        waits.hold(self.led, "a", 1, "capacity", "older wait", resume="verifying",
                   wake={"role": "review"}, since=iso(NOW - timedelta(hours=5)))
        record = waits.load(self.led, "a", 1)
        record["next_at"] = iso(NOW - timedelta(minutes=1))
        self.led.claim("a", 1, "interactive:mike", "interactive", 30, capacity=False)
        self.led.set_state("a", 1, "waiting")
        record["bound_at"] = self.led.item("a", 1)["state_changed_at"]
        self.led.set_kv(waits.key("a", 1), json.dumps(record))
        projects = [{"name": "a"}, {"name": "b"}]
        st = tick._init_schedule_state(ctx, projects)
        held = ship_reserve.reservations(ctx, projects, st)
        self.assertEqual([(entry["project"], entry["number"]) for entry in held], [("b", 2)])

    def test_dry_run_writes_nothing(self):
        ctx = self.ctx(dry_run=True)
        item(self.led, "a", 3)
        self.schedule(ctx)
        self.assertEqual(self.rows(), {})

    def test_recording_failure_never_breaks_the_tick(self):
        ctx = self.ctx()
        item(self.led, "a", 3)
        with mock.patch.object(Ledger, "capacity_record", side_effect=OSError("disk full")):
            scheduler.capacity.of(ctx).observe("a", 3, "build", blockers=["x"])
            ctx.capacity.flush()
        self.assertTrue(any("couldn't record capacity history" in l for l in ctx.lines))

    def test_diagnosis_failure_never_changes_the_choice(self):
        ctx = self.ctx()
        item(self.led, "a", 3)
        seed(self.led, **{"agy-claude": (10, 10)})
        with mock.patch.object(tick.router, "diagnose", side_effect=RuntimeError("boom")):
            started = self.schedule(ctx, start=True)
        self.assertEqual(started.call_args[0][4], "agy-claude")

    def test_full_tick_flushes_even_when_the_ship_pass_raises(self):
        ctx = self.ctx()
        item(self.led, "a", 3)
        with mock.patch.object(scheduler, "ship", side_effect=RuntimeError("x")), \
             mock.patch.object(ctx.capacity, "flush", wraps=ctx.capacity.flush) as flush:
            scheduler.tick(ctx)
        flush.assert_called_once()
        self.assertIn("ship: pass failed — x", ctx.lines)


class ReviewStallPredicateTests(unittest.TestCase):
    def setUp(self):
        self.now = [NOW]
        self.led = Ledger(":memory:", clock=lambda: self.now[0])
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(mk_cfg({"a": proj(max_parallel=1)}), self.led)

    def prepare(self):
        self.led.upsert_item("a", 1, state="verifying", pr=88)
        self.led.upsert_item("a", 2, state="ready")
        self.led.set_kv("ci:a#1:88", json.dumps({"state": "green", "sha": "head"}))
        self.led.set_kv("review-wait:a#1", json.dumps({
            "state": "capacity_wait", "role": "review", "pr": 88, "head": "head"}))
        self.ctx.holds = [{"kind": "slot", "project": "a", "verifying": [1]}]
        scheduler.record_holds(self.ctx)
        capacity.of(self.ctx).observe("a", 2, "build", blockers=["in_flight"])
        self.ctx.capacity.flush()

    def test_requires_current_wait_full_verifying_occupancy_and_scheduler_queue_hold(self):
        self.prepare()
        self.assertEqual(review_stall.current(self.ctx, "a")["build_numbers"], [2])

        self.led.set_kv("ci:a#1:88", json.dumps({"state": "green", "sha": "new-head"}))
        self.assertIsNone(review_stall.current(self.ctx, "a"))
        self.led.set_kv("ci:a#1:88", json.dumps({"state": "green", "sha": "head"}))

        self.led.create_run(project="a", number=1, role="review", platform="agy-gemini",
                            epoch=1, status="running")
        self.assertIsNone(review_stall.current(self.ctx, "a"))
        self.led.update_run(self.led.active_runs()[0]["id"], status="ended")

        self.ctx.cfg["projects"]["a"]["max_parallel"] = 2
        self.assertIsNone(review_stall.current(self.ctx, "a"))
        self.ctx.cfg["projects"]["a"]["max_parallel"] = 1
        self.led.set_state("a", 2, "done", "queue drained")
        self.ctx.holds = [{"kind": "slot", "project": "a", "verifying": [1]}]
        scheduler.record_holds(self.ctx)
        self.assertIsNone(review_stall.current(self.ctx, "a"))
        self.ctx.holds = []
        scheduler.record_holds(self.ctx)
        self.assertIsNone(review_stall.current(self.ctx, "a"))

    def test_no_checks_ci_state_keeps_review_capacity_wait_current(self):
        self.prepare()
        self.led.set_kv("ci:a#1:88", json.dumps({"state": "none", "sha": "head"}))

        for verdict in (None, "pending", "unknown", "required"):
            with self.subTest(verdict=verdict), \
                    mock.patch.object(review_stall.review, "effective_for_item",
                                      return_value=verdict):
                current = review_stall.current(self.ctx, "a")
                self.assertEqual(current["role"], "review")
                self.assertEqual(current["build_numbers"], [2])

    def test_current_scheduler_observation_starts_episode_before_history_flush(self):
        self.led.upsert_item("a", 1, state="verifying", pr=88)
        self.led.upsert_item("a", 2, state="ready")
        self.led.set_kv("ci:a#1:88", json.dumps({"state": "green", "sha": "head"}))
        self.led.set_kv("review-wait:a#1", json.dumps({
            "state": "capacity_wait", "role": "review", "pr": 88, "head": "head"}))
        self.ctx.holds = [{"kind": "slot", "project": "a", "verifying": [1]}]
        scheduler.record_holds(self.ctx)
        capacity.of(self.ctx).observe("a", 2, "build", blockers=["in_flight"])
        self.assertEqual(review_stall.current(self.ctx, "a")["build_numbers"], [2])
        self.assertEqual(review_stall.refresh(self.ctx, "a")["since"], iso(self.now[0]))

    def test_episode_clock_persists_across_head_change_and_resets_when_stall_ends(self):
        self.prepare()
        first = review_stall.refresh(self.ctx, "a")
        self.now[0] += timedelta(minutes=45)
        self.led.set_kv("ci:a#1:88", json.dumps({"state": "green", "sha": "head-2"}))
        self.led.set_kv("review-wait:a#1", json.dumps({
            "state": "capacity_wait", "role": "review", "pr": 88, "head": "head-2"}))
        self.ctx.holds = [{"kind": "slot", "project": "a", "verifying": [1]}]
        scheduler.record_holds(self.ctx)
        capacity.of(self.ctx).observe("a", 2, "build", blockers=["in_flight"])
        self.ctx.capacity.flush()
        second = review_stall.refresh(self.ctx, "a")
        self.assertEqual(second["since"], first["since"])
        self.ctx.holds = []
        scheduler.record_holds(self.ctx)
        self.assertIsNone(review_stall.refresh(self.ctx, "a"))
        self.assertIsNone(self.led.get_kv(review_stall.EPISODE_KEY + "a"))

    def test_paused_tick_resets_episode_before_resume_restarts_clock(self):
        self.prepare()
        self.assertEqual(review_stall.refresh(self.ctx, "a")["since"], iso(NOW))

        def run_pass(ctx, name, action, **_kwargs):
            if name == "schedule" or name == "ship" or name.startswith("review_stall.refresh:"):
                return action()
            return None

        self.led.set_kv("paused", "1")
        self.now[0] += timedelta(hours=3)
        paused_ctx = scheduler.Ctx(self.ctx.cfg, self.led)
        with mock.patch.object(scheduler, "_project_ok", return_value=True), \
                mock.patch.object(scheduler, "run_pass", side_effect=run_pass):
            scheduler.tick(paused_ctx)
        self.assertEqual(json.loads(self.led.get_kv("schedule_holds"))["holds"],
                         [{"kind": "paused"}])
        self.assertIsNone(self.led.get_kv(review_stall.EPISODE_KEY + "a"))

        self.led.set_kv("paused", "0")
        resumed_ctx = scheduler.Ctx(self.ctx.cfg, self.led)

        def schedule_resumed(ctx, _projects):
            ctx.hold("slot", project="a", verifying=[1])
            capacity.of(ctx).observe("a", 2, "build", blockers=["in_flight"])

        with mock.patch.object(scheduler, "_project_ok", return_value=True), \
                mock.patch.object(scheduler, "run_pass", side_effect=run_pass), \
                mock.patch.object(scheduler, "schedule", side_effect=schedule_resumed), \
                mock.patch.object(scheduler, "ship",
                                  side_effect=lambda ctx, _projects:
                                  review_stall.refresh(ctx, "a")):
            scheduler.tick(resumed_ctx)
        self.assertEqual(review_stall.episode(resumed_ctx, "a")["since"],
                         iso(self.now[0]))

    def test_dry_run_does_not_create_episode_state(self):
        self.prepare()
        self.ctx.dry_run = True
        self.assertIsNone(review_stall.refresh(self.ctx, "a"))
        self.assertIsNone(self.led.get_kv(review_stall.EPISODE_KEY + "a"))
