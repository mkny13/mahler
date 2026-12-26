from contextlib import closing
"""Project CI holds use only isolated ledger state."""
import copy
import json
import tempfile
import unittest
from unittest import mock
import tests
from mahler import config, scheduler, sync, tick
from mahler.ledger import Ledger

tests.install_runner_guard()


class DependencyCycleTickTests(unittest.TestCase):
    def test_unchanged_poll_still_reports_and_deduplicates_cycles(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"] = {"x": {"repo": "x/y", "path": "/unused", "scope": "all",
                                 "enabled": True}}
        with closing(Ledger(":memory:")) as led:
            ctx = scheduler.Ctx(cfg, led)
            ctx.ping = mock.Mock(return_value=True)
            gh = mock.Mock()
            ctx._gh["x/y"] = gh
            gh.issues_changed.return_value = (False, "etag")
            for key, value in (("release_baseline_checked:x", "1"), ("depends_format:x", sync.DEPENDS_FORMAT),
                               ("unmerged_reconciled:x", "1"), ("intake_trust_format:x", "1"),
                               ("plan_admission_format:x", "2")):
                led.set_kv(key, value)
            led.upsert_item("x", 607, state="verifying", depends="[609]")
            led.upsert_item("x", 609, state="ready", depends="[607]")

            def selected_pass(ctx, name, action, **kwargs):
                if name in ("sync:x", "dependency_cycles"):
                    return action()

            with mock.patch.object(scheduler, "_project_ok", return_value=True), \
                 mock.patch.object(scheduler, "run_pass", side_effect=selected_pass), \
                 mock.patch.object(scheduler, "_sync_access_result"), \
                 mock.patch.object(scheduler, "record_holds"), \
                 mock.patch.object(ctx.capacity, "flush"):
                scheduler.tick(ctx)
                scheduler.tick(ctx)
                self.assertEqual(ctx.ping.call_count, 1)
                led.upsert_item("x", 609, depends="[]")
                scheduler.tick(ctx)
                led.upsert_item("x", 609, depends="[607]")
                scheduler.tick(ctx)
            self.assertTrue(any("GitHub unchanged" in line for line in ctx.lines))
            self.assertEqual(ctx.ping.call_count, 2)
            self.assertIn("x#607", str(ctx.ping.call_args))
            self.assertIn("x#609", str(ctx.ping.call_args))
            gh.open_issues.assert_not_called()


class CIHoldTests(unittest.TestCase):
    def test_only_blocker_builds_until_shipped(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["x"] = {"repo": "x/y", "path": "/unused"}
        with closing(Ledger(":memory:")) as led:
            ctx = scheduler.Ctx(cfg, led, dry_run=False)
            for n in (1, 289):
                led.upsert_item("x", n, state="ready")
            led.set_kv("ci_blocker:x", json.dumps({"number": 289}))
            work = tick._candidates(ctx, [ctx.policy("x")])
            self.assertEqual([it["number"] for _, _, it in work], [289])
            self.assertIn({"kind": "ci_blocker", "project": "x", "number": 1, "on": [289]}, ctx.holds)
            led.set_state("x", 289, "shipped")
            self.assertEqual([it["number"] for _, _, it in tick._candidates(ctx, [ctx.policy("x")])], [1])
            self.assertIsNone(led.get_kv("ci_blocker:x"))

    def test_fact_based_hold_without_item_holds_every_build(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["x"] = {"repo": "x/y", "path": "/unused"}
        with closing(Ledger(":memory:")) as led:
            ctx = scheduler.Ctx(cfg, led, dry_run=False)
            led.upsert_item("x", 1, state="ready")
            led.set_kv("ci_blocker:x", json.dumps({"number": None, "bot_pr": 292, "check": "checks"}))
            self.assertEqual(tick._candidates(ctx, [ctx.policy("x")]), [])
            self.assertIn({"kind": "ci_blocker", "project": "x", "number": 1, "on": [292]}, ctx.holds)


class OpenChildrenTests(unittest.TestCase):
    def test_ready_parent_with_open_children_is_not_built(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["x"] = {"repo": "x/y", "path": "/unused"}
        with closing(Ledger(":memory:")) as led:
            ctx = scheduler.Ctx(cfg, led, dry_run=False)
            led.upsert_item("x", 1, state="ready")
            led.upsert_item("x", 2, state="ready", parent=1)
            led.upsert_item("x", 3, state="shipped", parent=1)
            nums = [it["number"] for _, _, it in tick._candidates(ctx, [ctx.policy("x")])]
            self.assertEqual(nums, [2])
            self.assertIn({"kind": "open_children", "project": "x", "number": 1, "on": [2]}, ctx.holds)
            led.set_state("x", 2, "done")
            ctx.holds.clear()
            nums = [it["number"] for _, _, it in tick._candidates(ctx, [ctx.policy("x")])]
            self.assertEqual(nums, [1])
            self.assertFalse([h for h in ctx.holds if h["kind"] == "open_children"])


class PassBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(config, "RUNS_DIR", tmp))

    def test_stalled_pass_yields_and_reaps_exited_run(self):
        import time
        from unittest.mock import patch
        with closing(Ledger(':memory:')) as led:
            ctx = scheduler.Ctx(copy.deepcopy(config.DEFAULTS), led)
            run = led.create_run(project='x', number=1, role='build',
                                 platform='test', epoch=0, pid=123,
                                 log_path='/unused/log', status_path='/unused/status')
            def finalize(ctx, row):
                ctx.led.update_run(row['id'], status='done')
            with patch('mahler.runner.alive', return_value=False), \
                 patch('mahler.runner.kill'), \
                 patch('mahler.watchdog.finalize', side_effect=finalize), \
                 patch('builtins.print') as output:
                scheduler.run_pass(ctx, 'sync:x', lambda: time.sleep(1), budget=.02)
            self.assertEqual(led.run(run)['status'], 'done')
            warning = next(c for c in output.call_args_list if 'stalled' in str(c))
            self.assertIn('sync:x', str(warning))
            self.assertIn('operation=', str(warning))
            self.assertTrue(warning.kwargs['flush'])

    def test_timeout_error_reaps_and_allows_next_pass(self):
        from unittest.mock import patch
        import subprocess
        with closing(Ledger(':memory:')) as led:
            ctx = scheduler.Ctx(copy.deepcopy(config.DEFAULTS), led)
            def slow():
                raise subprocess.TimeoutExpired('gh', 90)
            with patch('mahler.scheduler.watchdog') as reap:
                scheduler.run_pass(ctx, 'sync', slow)
                reap.assert_called_once_with(ctx)
            self.assertEqual(scheduler.run_pass(ctx, 'next', lambda: 42), 42)

    def test_tick_finalizes_before_sync_and_again_after_budget_or_timeout(self):
        import signal
        import subprocess
        import tempfile
        import time
        from pathlib import Path
        from contextlib import ExitStack
        from unittest.mock import patch
        for failure in ('budget', 'timeout'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp, \
                 closing(Ledger(':memory:')) as led, ExitStack() as stack:
                cfg = copy.deepcopy(config.DEFAULTS)
                cfg['projects'] = {'x': {'repo': 'x/y', 'path': tmp, 'enabled': True}}
                ctx = scheduler.Ctx(cfg, led)
                runs = []
                for n in (1, 2):
                    log, status = Path(tmp) / f'{n}.log', Path(tmp) / f'{n}.status'
                    log.write_text('STATUS: READY sorted\n')
                    status.write_text('0\n')
                    led.upsert_item('x', n, state='working')
                    runs.append(led.create_run(project='x', number=n, role='sort',
                        platform='cline-free', epoch=0, pid=n,
                        log_path=str(log), status_path=str(status)))
                    epoch, _ = led.claim('x', n, f'run:{runs[-1]}', 'auto', 30,
                                         platform='cline-free', run_id=runs[-1])
                    led.update_run(runs[-1], epoch=epoch["epoch"])
                exited = {1}
                def slow(ctx, project):
                    self.assertEqual(led.run(runs[0])['status'], 'ended')
                    self.assertEqual(led.run(runs[1])['status'], 'running')
                    exited.add(2)
                    if failure == 'timeout':
                        raise subprocess.TimeoutExpired('gh', 90)
                    signal.setitimer(signal.ITIMER_REAL, .02)
                    time.sleep(1)
                for name in ('reconcile_priority_boost', 'outbox.drain', 'compute_burst',
                             'failures.backfill', 'expire', 'recheck_blocked',
                             'close_finished_parents', 'refresh_usage', 'resets.spend_banked',
                             'warmup_pass', 'queue_maintenance', 'platform_audit.queue',
                             'practices_audit.queue', 'schedule', 'record_holds', 'ship',
                             'post_merge.advance', 'mirror_labels', 'backup.run_ledger',
                             'digest.maybe_send', 'janitor.maybe_run', 'capacity.Observer.flush'):
                    stack.enter_context(patch('mahler.scheduler.' + name))
                stack.enter_context(patch('mahler.scheduler.relearn_due', return_value=False))
                stack.enter_context(patch('mahler.scheduler._project_ok', return_value=True))
                stack.enter_context(patch('mahler.scheduler.sync', side_effect=slow))
                stack.enter_context(patch.object(ctx, 'gh')).return_value.issue_body.return_value = ""
                stack.enter_context(patch('mahler.runner.alive', side_effect=lambda pid: pid not in exited))
                stack.enter_context(patch('mahler.runner.kill'))
                stack.enter_context(patch('builtins.print'))
                old_handler = signal.getsignal(signal.SIGALRM)
                scheduler.tick(ctx)
                self.assertEqual(signal.getsignal(signal.SIGALRM), old_handler)
                self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0, 0))
                for n, run in enumerate(runs, 1):
                    self.assertEqual(led.run(run)['status'], 'ended', ctx.lines)
                    self.assertEqual(led.run(run)['exit_code'], 0)
                    self.assertEqual(led.item('x', n)['state'], 'ready')
                self.assertTrue(any('sync:x' in line or 'sync failed' in line for line in ctx.lines))


class TestTickHandoffIsolation(unittest.TestCase):
    def test_poll_fallback_is_durable_and_throttles_failures(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch
        now = [datetime(2026, 12, 8, tzinfo=timezone.utc)]
        led = Ledger(":memory:", clock=lambda: now[0])
        self.addCleanup(led.close)
        ctx = scheduler.Ctx({"trello": {"configured": True}}, led)
        with patch("mahler.scheduler.trello_poll.poll", side_effect=RuntimeError("failure")) as poll:
            with self.assertRaises(RuntimeError):
                scheduler.trello_poll_fallback(ctx)
            scheduler.trello_poll_fallback(ctx)
            self.assertEqual(poll.call_count, 1)
            now[0] += timedelta(minutes=10)
            with self.assertRaises(RuntimeError):
                scheduler.trello_poll_fallback(ctx)
            self.assertEqual(poll.call_count, 2)

    def test_trello_failure_does_not_stop_sync_ship_or_digest(self):
        import copy
        from contextlib import ExitStack
        from unittest.mock import patch
        from mahler import config, redact, trello
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["trello"] = {
            "board_id": "b", "key": "secret-key-val", "token": "secret-tok-val",
            "lists": {"In flight": "l1", "Stuck": "l2", "Your move": "l3", "Done": "l4"},
        }
        cfg["projects"] = {"x": {"repo": "x/y", "path": "/unused", "enabled": True}}
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        led.upsert_item("x", 1, state="ready", title="T1")
        ctx = scheduler.Ctx(cfg, led)
        led.insert_board_event({'id': 'retry', 'date': '2026-12-08T12:00:00Z',
                                'type': 'commentCard', 'data': {'text': 'answer'}})
        ran = []
        with ExitStack() as stack:
            stack.enter_context(patch.object(redact, "_REGISTERED", set()))
            for name in ('reconcile_priority_boost', 'outbox.drain', 'compute_burst',
                         'watchdog', 'failures.backfill', 'ensure_needs_you_comments',
                         'expire', 'recheck_blocked', 'close_finished_parents',
                         'refresh_usage', 'resets.spend_banked', 'warmup_pass',
                         'queue_maintenance', 'platform_audit.queue', 'practices_audit.queue',
                         'schedule', 'record_holds', 'review_stall.refresh',
                         'post_merge.advance', 'mirror_labels', 'backup.run_ledger',
                         'atlas.maybe_scan', 'janitor.maybe_run', 'capacity.Observer.flush'):
                stack.enter_context(patch('mahler.scheduler.' + name))
            stack.enter_context(patch('mahler.scheduler.relearn_due', return_value=False))
            stack.enter_context(patch('mahler.scheduler._project_ok', return_value=True))
            stack.enter_context(patch('mahler.scheduler.sync', side_effect=lambda *a: ran.append('sync')))
            stack.enter_context(patch('mahler.scheduler.ship', side_effect=lambda *a: ran.append('ship')))
            stack.enter_context(patch('mahler.scheduler.digest.maybe_send', side_effect=lambda *a: ran.append('digest')))
            stack.enter_context(patch('mahler.trello.Client', side_effect=trello.TrelloError("secret-tok-val failed")))
            stack.enter_context(patch('mahler.board_events.route_board_event',
                                      side_effect=RuntimeError('route failed')))
            scheduler.tick(ctx)
        self.assertEqual(ran, ['sync', 'ship', 'digest'])
        self.assertTrue(any('Trello unavailable' in line for line in ctx.lines))
        self.assertFalse(any('secret-tok-val' in line for line in ctx.lines))
        self.assertEqual([r['action_id'] for r in led.unrouted_board_events()], ['retry'])
        self.assertTrue(any('board event retry routing failed' in line for line in ctx.lines))


class PathAccessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = self.tmp.name
        import os
        os.makedirs(os.path.join(self.path, ".git"))
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["x"] = {"repo": "x/y", "path": self.path,
                                "worktree_root": self.tmp.name + "/wt"}
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(cfg, self.led, dry_run=False)
        self.p = self.ctx.policy("x")
        self.pings = []
        self.ctx.ping = lambda title, msg="", **kw: self.pings.append((title, msg, kw))

    def _git(self, rc=0, stderr="", exc=None):
        def run(*a, **kw):
            self.assertLessEqual(kw["timeout"], 5)
            if exc:
                raise exc
            return mock.Mock(returncode=rc, stderr=stderr, stdout="")
        return mock.patch("mahler.scheduler.subprocess.run", side_effect=run)

    def test_ok(self):
        with self._git():
            self.assertTrue(scheduler._project_ok(self.ctx, self.p))
        self.assertEqual(self.pings, [])

    def test_listdir_errnos_skip_and_notify_once(self):
        import errno
        for code in (errno.EPERM, errno.EACCES, errno.EINTR):
            self.led.set_kv("path_access:x", "")
            self.pings.clear()
            with self._git(), mock.patch("mahler.scheduler.os.listdir", side_effect=OSError(code, "nope")):
                self.assertFalse(scheduler._project_ok(self.ctx, self.p))
                self.assertFalse(scheduler._project_ok(self.ctx, self.p))   # dedup
            self.assertEqual(len(self.pings), 1)
            self.assertIn("Full Disk Access", self.pings[0][1])
            self.assertEqual(self.pings[0][2]["priority"], "high")
        self.assertIn("x", self.ctx.unreadable_projects)

    def test_git_timeout(self):
        import subprocess
        with self._git(exc=subprocess.TimeoutExpired("git", 5)):
            self.assertFalse(scheduler._project_ok(self.ctx, self.p))
        self.assertIn("timed out", self.pings[0][1])

    def test_git_permission_stderr(self):
        with self._git(rc=128, stderr="fatal: Unable to read current working directory: Interrupted system call"):
            self.assertFalse(scheduler._project_ok(self.ctx, self.p))
        self.assertEqual(len(self.pings), 1)

    def test_unmounted_volume(self):
        self.p["worktree_root"] = "/Volumes/NoSuchVolume-2085/wt"
        with self._git():
            self.assertFalse(scheduler._project_ok(self.ctx, self.p))
        self.assertIn("volume not mounted", self.pings[0][1])
        self.assertNotIn("Full Disk Access", self.pings[0][1])

    def test_recovery_clears_and_notifies_once(self):
        with self._git(exc=__import__("subprocess").TimeoutExpired("git", 5)):
            scheduler._project_ok(self.ctx, self.p)
        self.assertTrue(self.led.get_kv("path_access:x"))
        with self._git():
            self.assertTrue(scheduler._project_ok(self.ctx, self.p))
            self.assertTrue(scheduler._project_ok(self.ctx, self.p))
        self.assertFalse(self.led.get_kv("path_access:x"))
        self.assertEqual(len(self.pings), 2)
        self.assertIn("readable again", self.pings[1][0])

    def test_dry_run_is_read_only(self):
        self.ctx.dry_run = True
        with self._git(exc=__import__("subprocess").TimeoutExpired("git", 5)):
            self.assertFalse(scheduler._project_ok(self.ctx, self.p))
        self.assertEqual(self.pings, [])
        self.assertFalse(self.led.get_kv("path_access:x"))

    def test_probe_exception_isolated(self):
        with mock.patch("mahler.scheduler._access_failures", side_effect=RuntimeError("boom")):
            self.assertFalse(scheduler._project_ok(self.ctx, self.p))

    def test_notify_failure_isolated(self):
        self.ctx.ping = mock.Mock(side_effect=RuntimeError("ntfy down"))
        with self._git(exc=__import__("subprocess").TimeoutExpired("git", 5)):
            self.assertFalse(scheduler._project_ok(self.ctx, self.p))

    def test_janitor_skips_unreadable(self):
        from mahler import janitor
        self.ctx.cfg["projects"]["x"]["enabled"] = True
        with mock.patch.object(janitor, "sweep") as sweep, \
                mock.patch.object(janitor, "recover_cli_state"), \
                mock.patch.object(janitor, "rotate_serve_log"), \
                mock.patch.object(janitor, "reap_orphan_processes"), \
                mock.patch.object(janitor, "prune_run_dirs", return_value=(0, 0)):
            self.ctx.unreadable_projects.add("x")
            janitor._maybe_run(self.ctx)
            sweep.assert_not_called()
            self.led.set_kv(janitor.KV_KEY, "")
            self.ctx.unreadable_projects.clear()
            janitor._maybe_run(self.ctx)
            sweep.assert_called()


class UnpushedWorkTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["x"] = {"repo": "x/y", "path": "/unused"}
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)

    def test_candidates_skip_items_with_finished_work_in_a_kept_worktree(self):
        for n in (1, 2):
            self.led.upsert_item("x", n, state="ready")
        self.led.set_kv("unpushed_worktree:x#2", json.dumps({"run": 1, "worktree": "/wt"}))
        nums = [it["number"] for _, _, it in tick._candidates(self.ctx, [self.ctx.policy("x")])]
        self.assertEqual(nums, [1])

    def test_retry_hook_runs_per_item_and_survives_a_crash(self):
        from mahler import finalize
        for n in (1, 2, 3):
            self.led.upsert_item("x", n, state="ready")
        for n in (1, 2):
            self.led.set_kv(f"unpushed_worktree:x#{n}", "{}")
        seen = []
        def fake(ctx, project, item):
            seen.append(item["number"])
            if item["number"] == 1:
                raise RuntimeError("boom")
        with mock.patch.object(finalize, "retry_unpushed", side_effect=fake):
            tick.retry_unpushed_work(self.ctx, [self.ctx.policy("x")])
        self.assertEqual(seen, [1, 2])


class TestsAuditTextTests(unittest.TestCase):
    def test_tests_audit_requires_timing_run_and_issue_filing(self):
        text = tick.MAINTENANCE_TEXT["tests"][1]
        self.assertIn("tests/run_timing.py", text)
        self.assertIn("file or reuse one deduplicated issue", text)
