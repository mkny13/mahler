import copy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests
from mahler import cline_free, config, finalize, plan_check, platforms, prompt, router, runner, scheduler, sync, tick, waits
from mahler.gh import GHError
from mahler.ledger import Ledger, iso


class FakeGH:
    def __init__(self):
        self.comments = []

    def issue_body(self, number):
        return "## Plan\nissue-specific-plan-5\n## Done when\n- [ ] Done\n"

    def issue_comments(self, number):
        return [{"body": body} for body in self.comments]

    def comment(self, number, body):
        self.comments.append(body)


class PlanCheckFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["defaults"]["settle_minutes"] = 0
        self.cfg["projects"]["x"] = {"path": self.tmp, "repo": "x/y"}
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.gh = FakeGH()
        self.enterContext(mock.patch.object(self.ctx, "gh", return_value=self.gh))
        self.enterContext(mock.patch.object(runner, "remove_worktree"))
        self.snapshot = self.enterContext(mock.patch.object(runner, "snapshot"))
        self.led.upsert_item("x", 5, state="inbox", labels='["size:m"]',
                             issue_body=self.gh.issue_body(5), title="Example")

    def end_run(self, role, text):
        run_id = self.led.create_run(project="x", number=5, role=role,
                                     platform="cline-free", epoch=0, status="running")
        lease, _ = self.led.claim("x", 5, f"run:{run_id}", "auto", 30,
                                  platform="cline-free", run_id=run_id)
        log = Path(self.tmp) / f"{run_id}.log"
        log.write_text(text, encoding="utf-8")
        self.led.update_run(run_id, epoch=lease["epoch"], log_path=str(log),
                            status_path=str(Path(self.tmp) / f"{run_id}.exit"),
                            worktree=str(Path(self.tmp) / f"wt-{run_id}"),
                            started_at=iso(self.led.now()))
        finalize.finalize(self.ctx, self.led.run(run_id))
        return run_id

    def state(self):
        return self.led.item("x", 5)["state"]

    def candidates(self):
        return [(role, row["number"]) for _, role, row in
                tick._candidates(self.ctx, [self.ctx.policy("x")])]

    def work_project(self, route):
        self.cfg["platforms"]["work-copilot"] = copy.deepcopy(self.cfg["platforms"]["cline-free"])
        self.cfg["platforms"]["work-copilot"]["account"] = "work"
        self.cfg["platforms"]["work-copilot"]["enabled"] = True
        self.cfg["projects"]["x"].update(accounts=["work"], account_mode="priority", routing=route)

    def test_sort_skips_when_no_permanent_plan_check_route(self):
        self.work_project({"sort": ["claude"]})
        self.assertEqual(plan_check.sorted_state(self.ctx, "x", 5), "ready")
        record = plan_check.load(self.led, "x", 5)
        self.assertTrue(record["checked"])
        self.assertTrue(record["skipped"])
        self.assertTrue(any(record["skipped"] in line for line in self.ctx.lines))

    def test_existing_plan_check_without_route_moves_to_ready_once(self):
        self.work_project({"sort": ["claude"]})
        self.led.set_state("x", 5, "plan-check")
        self.assertNotIn(("plan-check", 5), self.candidates())
        self.assertEqual(self.state(), "ready")
        record = plan_check.load(self.led, "x", 5)
        self.assertTrue(record["checked"])
        self.assertTrue(record["skipped"])
        self.assertEqual(sum(record["skipped"] in line for line in self.ctx.lines), 1)
        self.candidates()
        self.assertEqual(sum(record["skipped"] in line for line in self.ctx.lines), 1)

    def test_existing_plan_check_uses_work_sort_route(self):
        self.work_project({"sort": ["work-copilot"]})
        self.led.set_state("x", 5, "plan-check")
        self.assertIn(("plan-check", 5), self.candidates())
        pol = self.ctx.policy("x")
        with mock.patch.object(platforms, "available", return_value=True), \
             mock.patch.object(router, "usage_state", return_value=("ok", "")):
            chosen, _, _ = tick._route(self.ctx, pol, "plan-check",
                                       self.led.item("x", 5),
                                       {"busy": set(), "burst_lines": None})
        self.assertEqual(chosen, "work-copilot")

    def test_temporary_blocks_do_not_skip_plan_check(self):
        self.work_project({"sort": ["work-copilot"]})
        self.led.set_state("x", 5, "plan-check")
        pol = self.ctx.policy("x")
        with mock.patch.object(platforms, "available", return_value=True), \
             mock.patch.object(router, "usage_state", return_value=("hard", "quota")):
            chosen, _ = router.pick_for_project(self.cfg, self.led, pol, "plan-check")
        self.assertIsNone(chosen)
        self.assertIn(("plan-check", 5), self.candidates())
        self.assertEqual(self.state(), "plan-check")
        self.assertFalse(plan_check.load(self.led, "x", 5).get("skipped"))

    def test_approval_only_route_skips_check(self):
        self.work_project({"sort": ["work-copilot"]})
        self.cfg["platforms"]["work-copilot"]["approval"] = True
        self.assertEqual(plan_check.sorted_state(self.ctx, "x", 5), "ready")
        self.assertTrue(plan_check.load(self.led, "x", 5)["skipped"])

    def test_existing_plan_check_with_lease_is_not_skipped(self):
        self.work_project({"sort": ["claude"]})
        self.led.set_state("x", 5, "plan-check")
        self.led.claim("x", 5, "human", "manual", 30)
        self.candidates()
        self.assertEqual(self.state(), "plan-check")
        self.assertFalse(plan_check.load(self.led, "x", 5).get("skipped"))

    def test_dry_run_does_not_skip_persistently(self):
        self.work_project({"sort": ["claude"]})
        self.led.set_state("x", 5, "plan-check")
        self.ctx.dry_run = True
        self.assertNotIn(("plan-check", 5), self.candidates())
        self.assertEqual(self.state(), "plan-check")
        self.assertFalse(plan_check.load(self.led, "x", 5).get("skipped"))

    def test_small_non_child_skips_check(self):
        self.led.upsert_item("x", 5, labels='["size:s"]')
        self.end_run("sort", "STATUS: READY\n")
        self.assertEqual(self.state(), "ready")
        self.assertNotIn(("plan-check", 5), self.candidates())
        self.assertIn(("build", 5), self.candidates())

    def test_medium_pass_and_restart(self):
        self.end_run("sort", "STATUS: READY\n")
        self.assertEqual(self.state(), "plan-check")
        self.assertIn(("plan-check", 5), self.candidates())
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.enterContext(mock.patch.object(self.ctx, "gh", return_value=self.gh))
        self.assertIn(("plan-check", 5), self.candidates())
        self.end_run("plan-check", "STATUS: PASS\n")
        self.assertEqual(self.state(), "ready")
        self.assertNotIn(("plan-check", 5), self.candidates())
        self.assertIn(("build", 5), self.candidates())
        self.snapshot.assert_not_called()
        self.end_run("sort", "STATUS: READY\n")
        self.assertEqual(self.state(), "ready")

    def test_goal_child_is_checked_even_when_small_and_born_ready(self):
        self.led.upsert_item("x", 1, state="parent", labels='["type:goal"]')
        self.led.upsert_item("x", 5, parent=1, labels='["size:s"]')
        iss = {"body": "Part of #1\n\n## Plan\nDo it.\n## Done when\n- [ ] Done"}
        sync._born_ready(self.ctx, "x", 5, iss)
        self.assertEqual(self.state(), "plan-check")
        self.assertIn(("plan-check", 5), self.candidates())

    def test_revision_once_then_ready_and_second_revise_posts(self):
        self.end_run("sort", "STATUS: READY\n")
        self.end_run("plan-check", "1. Missing test path\nSTATUS: REVISE\n")
        self.assertEqual(self.state(), "inbox")
        prep = {"worktree": self.tmp, "branch": None, "replayed": False, "kept": None}
        rendered = prompt.build(self.ctx, "x", self.led.item("x", 5), "sort",
                                "cline-free", prep)
        self.assertIn("Missing test path", rendered)
        self.assertTrue(self.gh.comments[0].startswith("<!-- mahler:agent -->"))
        self.end_run("sort", "STATUS: READY\n")
        self.assertEqual(self.state(), "ready")
        self.assertNotIn(("plan-check", 5), self.candidates())
        self.assertIn(("build", 5), self.candidates())
        self.end_run("plan-check", "1. Still missing\nSTATUS: REVISE\n")
        self.assertEqual(self.state(), "ready")
        self.assertIn("Still missing", self.gh.comments[-1])
        self.assertTrue(self.gh.comments[-1].startswith("<!-- mahler:agent -->"))

    def test_missing_status_builds(self):
        self.end_run("sort", "STATUS: READY\n")
        self.end_run("plan-check", "No verdict\n")
        self.assertEqual(self.state(), "ready")
        self.assertNotIn(("plan-check", 5), self.candidates())

    def test_plan_check_prompt_includes_admitted_issue(self):
        prep = {"worktree": self.tmp, "branch": None, "replayed": False, "kept": None}
        text = prompt.build(self.ctx, "x", self.led.item("x", 5), "plan-check",
                            "cline-free", prep)
        self.assertIn("issue-specific-plan-5", text)

    def test_plan_check_never_receives_write_credentials(self):
        with mock.patch.object(runner, "fence_hooks", return_value="/hooks"), \
             mock.patch.object(runner, "isolate_cli_state"), \
             mock.patch.object(config, "RUNS_DIR", self.tmp), \
             mock.patch.object(config, "run_env", return_value={
                 "GH_TOKEN": "write-token", "GITHUB_TOKEN": "write-token",
                 "GH_CONFIG_DIR": "/private", "PATH": "/bin"}), \
             mock.patch.object(runner.github_pat, "agent_token", return_value="write-token") as token:
            env = runner.run_env(self.ctx, "x", 5, "cline-free", 42, 1, role="plan-check")
        token.assert_not_called()
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotEqual(env.get("GH_CONFIG_DIR"), "/private")

    def test_sort_uses_fresh_labels(self):
        self.led.upsert_item("x", 5, labels='["size:m"]')
        self.end_run("sort", "STATUS: READY\n")
        self.assertEqual(self.state(), "plan-check")

    def test_sort_assigned_size_checks_and_saves_baseline(self):
        self.led.upsert_item("x", 5, labels='["size:s"]')
        self.gh.issue_labels = lambda n: ["size:m"]
        self.led.set_kv("launch_head:1", "abc123")
        self.end_run("sort", "STATUS: READY\n")
        self.assertEqual(self.state(), "plan-check")
        self.assertEqual(plan_check.load(self.led, "x", 5).get("baseline"), "abc123")

    def test_revision_sort_clears_revising(self):
        plan_check.save(self.led, "x", 5, {"checked": True, "rounds": 1, "revising": True})
        self.end_run("sort", "STATUS: READY\n")
        self.assertEqual(self.state(), "ready")
        self.assertFalse(plan_check.load(self.led, "x", 5).get("revising"))

    def test_comment_failure_retries_without_repeating_revision(self):
        self.end_run("sort", "STATUS: READY\n")
        with mock.patch.object(self.gh, "comment", side_effect=GHError("offline")):
            run = self.end_run("plan-check", "1. Missing test\nSTATUS: REVISE\n")
        self.assertEqual(self.state(), "inbox")
        self.assertEqual(plan_check.load(self.led, "x", 5)["rounds"], 1)
        plan_check.flush_project(self.ctx, "x")
        plan_check.flush_project(self.ctx, "x")
        self.assertEqual(len(self.gh.comments), 1)
        self.assertIn(f"mahler:plan-check:{run}", self.gh.comments[0])

    def test_launch_failure_wait_resumes_plan_check(self):
        self.end_run("sort", "STATUS: READY\n")
        tick._item_launch_backoff(self.ctx, "x", 5, self.led.item("x", 5), RuntimeError("offline"))
        self.assertEqual(self.state(), "waiting")
        self.assertEqual(waits.load(self.led, "x", 5)["resume"], "plan-check")

    def test_start_routes_plan_check_and_holds_lease(self):
        self.end_run("sort", "STATUS: READY\n")
        prep = {"worktree": self.tmp, "run_dir": self.tmp, "branch": None,
                "base_ref": "base", "replayed": False, "kept": None}
        meta = {"pid": 42, "worktree": self.tmp, "branch": None, "base_ref": "base",
                "log_path": "/unused", "status_path": "/unused"}
        with mock.patch.object(cline_free, "fetch_free_models", return_value=None) as fetch, \
             mock.patch.object(platforms, "probe_cline_model", return_value=True) as probe, \
             mock.patch.object(runner, "prepare", return_value=prep) as prepare, \
             mock.patch.object(runner, "launch", return_value=meta) as launch:
            self.assertTrue(tick.start(self.ctx, "x", self.led.item("x", 5),
                                       "plan-check", "cline-free", size="m"))
        fetch.assert_called_once()
        probe.assert_called_once_with(self.cfg["platforms"]["cline-free"],
                                      self.cfg["platforms"]["cline-free"]["model"])
        self.assertEqual(prepare.call_args.args[3], "plan-check")
        self.assertEqual(launch.call_args.args[3], "plan-check")
        lease = self.led.lease("x", 5)
        self.assertEqual(self.led.run(lease["run_id"])["routing_role"], "plan-check")
        self.assertEqual(self.state(), "plan-check")


if __name__ == "__main__":
    unittest.main()
