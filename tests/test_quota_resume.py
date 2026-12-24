"""A quota-stopped build/fix run resumes its saved session once (mahler#2228)."""

import json
import unittest
from datetime import timedelta
from unittest import mock

import tests
from mahler import config, platforms, runner, scheduler, tick
from mahler.ledger import iso
from tests.test_schedule import NOW, item, mk_cfg, proj, seed


class QuotaResumeTests(unittest.TestCase):
    def setUp(self):
        cfg = mk_cfg({"a": proj(max_parallel=2)}, total=2)
        from mahler.ledger import Ledger
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(cfg, self.led)
        item(self.led, "a", 1)
        self.src = self.quota_run("build", "claude")

    def quota_run(self, role, platform, **kw):
        rid = self.led.create_run(project="a", number=1, role=role, platform=platform,
                                  epoch=1, status="ended", session_id="sess-1",
                                  stop_reason="quota", **kw)
        self.led.update_run(rid, ended_at=iso(NOW))
        self.led.set_kv(f"quota-head:{rid}", "f" * 40)
        return rid

    def source(self, role="build", platform="claude"):
        return tick.quota_resume_source(self.ctx, "a", self.led.item("a", 1), role, platform)

    def test_same_platform_resumes(self):
        src, cycle = self.source()
        self.assertEqual(src["id"], self.src)
        self.assertEqual(cycle, f"quota-resume:a#1:{self.src}")

    def test_scheduler_passes_resume_only_for_the_chosen_platform(self):
        seed(self.led, claude=(10, 10))
        with mock.patch.object(platforms, "available", return_value=True), \
                mock.patch.object(tick, "_route", return_value=("claude", False, "s")), \
                mock.patch("mahler.tick.start", return_value=False) as start:
            tick.schedule(self.ctx, list(config.enabled_projects(self.ctx.cfg)))
        self.assertEqual(start.call_args.kwargs["resume_from"], self.src)
        with mock.patch.object(platforms, "available", return_value=True), \
                mock.patch.object(tick, "_route", return_value=("codex", False, "s")), \
                mock.patch("mahler.tick.start", return_value=False) as start:
            tick.schedule(self.ctx, list(config.enabled_projects(self.ctx.cfg)))
        self.assertNotIn("resume_from", start.call_args.kwargs)

    def test_different_platform_or_role_starts_fresh(self):
        self.assertIsNone(self.source(platform="codex"))
        self.assertIsNone(self.source(role="fix"))

    def test_fix_run_resumes_its_own_quota_stop(self):
        self.quota_run("fix", "claude")
        self.assertIsNotNone(self.source(role="fix"))

    def test_other_outcomes_and_later_runs_start_fresh(self):
        self.led.update_run(self.src, stop_reason="timeout")
        self.assertIsNone(self.source())
        self.led.update_run(self.src, stop_reason="quota")
        self.led.create_run(project="a", number=1, role="build", platform="codex",
                            epoch=1, status="ended")
        self.assertIsNone(self.source())

    def test_resort_starts_fresh(self):
        self.led.upsert_item("a", 1, sorted_at=iso(NOW + timedelta(minutes=5)))
        self.assertIsNone(self.source())

    def test_sort_run_after_quota_starts_fresh(self):
        self.led.create_run(project="a", number=1, role="sort", platform="claude",
                            epoch=1, status="ended")
        self.assertIsNone(self.source())

    def test_bounded_to_one_resume_per_chain(self):
        _, cycle = self.source()
        self.led.set_kv(f"{cycle}:resume", "reserved")
        self.assertIsNone(self.source())
        self.led.set_kv(f"{cycle}:resume", None)
        # A quota-stopped run that was itself a quota-resume is not resumed again.
        second = self.quota_run("build", "claude")
        self.led.set_kv(f"resume-run:{second}", json.dumps({"cycle": cycle}))
        self.assertIsNone(self.source())

    def test_no_saved_head_or_session_starts_fresh(self):
        self.led.set_kv(f"quota-head:{self.src}", None)
        self.assertIsNone(self.source())


class StartHeadCheckTests(unittest.TestCase):
    def run_start(self, head):
        from mahler.ledger import Ledger
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        ctx = scheduler.Ctx(mk_cfg({"a": proj(max_parallel=2)}, total=2), led)
        ctx.say = lambda *_: None
        item(led, "a", 1)
        led.upsert_item("a", 1, branch="mahler/snapshot/1-run1")
        src = led.create_run(project="a", number=1, role="build", platform="claude",
                             epoch=1, status="ended", session_id="sess-1", stop_reason="quota")
        led.set_kv(f"quota-head:{src}", "a" * 40)
        prep = {"worktree": "/nowhere", "run_dir": "/nowhere", "branch": "b", "head_sha": head,
                "push_branch": "b", "lessons": {}}
        cycle = f"quota-resume:a#1:{src}"
        with mock.patch.object(runner, "prepare", return_value=prep), \
                mock.patch.object(runner, "launch", return_value={"branch": "b"}) as launch, \
                mock.patch.object(tick.prompt, "build", return_value="p") as build, \
                mock.patch.object(ctx, "gh"):
            tick.start(ctx, "a", led.item("a", 1), "build", "claude",
                       resume_from=src, resume_cycle=cycle)
        return led, src, cycle, launch, build

    def test_unmoved_head_resumes_and_reserves_cycle(self):
        led, src, cycle, launch, build = self.run_start("a" * 40)
        self.assertEqual(launch.call_args.kwargs["resume_from"], src)
        self.assertTrue(led.get_kv(f"{cycle}:resume"))
        self.assertEqual(build.call_args.kwargs["quota_resume"], "mahler/snapshot/1-run1")

    def test_moved_head_starts_fresh_and_keeps_no_reservation(self):
        led, src, cycle, launch, build = self.run_start("b" * 40)
        self.assertNotIn("resume_from", launch.call_args.kwargs)
        self.assertNotIn("quota_resume", build.call_args.kwargs)
        self.assertFalse(led.get_kv(f"{cycle}:resume"))


class ResumeSessionRoleTests(unittest.TestCase):
    def test_codex_ephemeral_build_resume_is_rejected(self):
        import tempfile
        from mahler.ledger import Ledger
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        ctx = scheduler.Ctx(mk_cfg({"a": proj()}), led)
        item(led, "a", 1)
        src = led.create_run(project="a", number=1, role="build", platform="codex",
                             epoch=1, status="ended", session_id="sess-1", stop_reason="quota")
        with tempfile.TemporaryDirectory() as home:
            with self.assertRaises(runner.ResumeUnsupported):
                runner.resume_session(ctx, "a", led.item("a", 1), "build", "codex", src,
                                      {"HOME": home, "CODEX_HOME": home})

    def test_build_may_not_resume_another_roles_session(self):
        from mahler.ledger import Ledger
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        ctx = scheduler.Ctx(mk_cfg({"a": proj()}), led)
        item(led, "a", 1)
        src = led.create_run(project="a", number=1, role="sort", platform="claude",
                             epoch=1, status="ended", session_id="sess-1")
        with self.assertRaises(runner.ResumeUnsupported):
            runner.resume_session(ctx, "a", led.item("a", 1), "build", "claude", src, {})


if __name__ == "__main__":
    unittest.main()
