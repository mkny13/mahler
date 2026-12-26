"""Launch failures must stop retrying even though the tick itself survives."""

import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import tests
from mahler import config, launch_health, runner, scheduler, tick, waits
from mahler.console.state import _idle
from mahler.ledger import Ledger
from tests.test_schedule import NOW, item, mk_cfg, proj


class LaunchHealthTests(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(patch.object(config, "RUNS_DIR", self.tmp.name))
        self.path = str(Path(self.tmp.name) / 'ledger.db')
        self.led = Ledger(self.path, clock=lambda: self.now)
        self.addCleanup(lambda: self.led.close())
        self.cfg = mk_cfg({'a': proj(max_parallel=10), 'b': proj(max_parallel=10)}, total=10)
        self.ctx = scheduler.Ctx(self.cfg, self.led)
        self.ctx.ping = Mock()
        self.ctx.gh = Mock()
        self.prep = patch('mahler.tick.runner.prepare', return_value={
            'worktree': self.tmp.name, 'branch': 'test', 'replayed': False, 'kept': None}).start()
        self.launch = patch('mahler.tick.runner.launch', return_value={'branch': 'test'}).start()
        self.addCleanup(patch.stopall)
        patch('mahler.config.STATE', self.tmp.name).start()
        patch('mahler.launch_health.version._short_head', return_value='abc1234').start()
        patch('mahler.tick.router.pick_for_project', return_value=('claude', [])).start()
        for project, number in [('a', 1), ('a', 2), ('a', 3), ('b', 1)]:
            item(self.led, project, number)

    def test_self_update_breaker_observation_respects_retry_boundary(self):
        sha = "a" * 40
        for scope in (None, "a"):
            for seconds in (-1, 0, 1):
                for artifact in (launch_health.AWAITING_SELF_UPDATE, "mahler:" + sha):
                    with self.subTest(scope=scope, seconds=seconds, artifact=artifact):
                        key = launch_health._key(scope)
                        state = json.dumps({"signature": "ValueError: #",
                            "retry_at": (self.now + timedelta(seconds=seconds)).isoformat()})
                        self.led.set_kv(key, state)
                        with patch.object(launch_health, "exact_live", return_value=artifact):
                            result = launch_health.observe_self_update(self.led, sha, project="a")
                        expected = ("blocker" if seconds > 0 else
                                    "proof" if isinstance(artifact, str) else "pending")
                        self.assertEqual(result.kind, expected)
                        if seconds > 0:
                            self.assertEqual(result.code, "self_update_launch_breaker")
                        self.assertEqual(self.led.get_kv(key), state)
                        self.led.set_kv(key, "null")

    def test_exact_live_requires_launch_marker_installed_head_and_health(self):
        sha = "a" * 40
        home = Path(self.tmp.name)
        (home / "known_good").write_text(sha)
        with patch.object(launch_health.subprocess, "run") as run:
            self.assertIsNone(launch_health.exact_live(sha))
            run.assert_not_called()
            (home / "launch_ok").write_text("b" * 40)
            run.side_effect = [Mock(returncode=0, stdout="c" * 40),
                               Mock(returncode=1)]
            self.assertIsNone(launch_health.exact_live(sha))
            (home / "launch_ok").write_text(sha)
            for head, health, expected in (("b" * 40, 0, None), (sha, 1, None),
                                           (sha, 0, "mahler:" + sha)):
                run.side_effect = ([Mock(returncode=0, stdout=head)]
                                   + ([Mock(returncode=1)] if head != sha else
                                      [Mock(returncode=health)]))
                self.assertEqual(launch_health.exact_live(sha, timeout=2,
                    env={"PYTHONPATH": "/task", "LOGIN": "work"}), expected)
            self.assertEqual(run.call_args.args[0], [str(home / "app" / "bin" / "mahler"), "version"])
            self.assertEqual(run.call_args.kwargs["cwd"], home / "app")
            self.assertEqual(run.call_args.kwargs["timeout"], 2)
            self.assertNotIn("PYTHONPATH", run.call_args.kwargs["env"])
            self.assertEqual(run.call_args.kwargs["env"]["MAHLER_HOME"], str(home))
            self.assertEqual(run.call_args.kwargs["env"]["MAHLER_VERSION_NO_FETCH"], "1")
            run.side_effect = subprocess.TimeoutExpired("version", 2)
            self.assertIsNone(launch_health.exact_live(sha))
            def changed(*args, **kwargs):
                if args[0][0] == "git":
                    return Mock(returncode=0, stdout=sha)
                (home / "launch_ok").write_text("b" * 40)
                return Mock(returncode=0)
            run.side_effect = changed
            self.assertIsNone(launch_health.exact_live(sha))

    def test_exact_live_runs_the_installed_cli_entrypoint(self):
        home = Path(self.tmp.name)
        app = home / "app"
        app.symlink_to(config.REPO_ROOT, target_is_directory=True)
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=app, capture_output=True, text=True,
            check=True,
        ).stdout.strip()
        (home / "launch_ok").write_text(sha)

        self.assertEqual(launch_health.exact_live(sha, timeout=30), "mahler:" + sha)

    def test_exact_live_does_not_fetch_from_origin(self):
        home = Path(self.tmp.name)
        app = home / "app"
        app.symlink_to(config.REPO_ROOT, target_is_directory=True)
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=app, capture_output=True, text=True,
            check=True,
        ).stdout.strip()
        (home / "launch_ok").write_text(sha)
        fake_bin = home / "fake-bin"
        fake_bin.mkdir()
        fetch_called = home / "fetch-called"
        git = fake_bin / "git"
        git.write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = fetch ]; then : > {shlex.quote(str(fetch_called))}; exit 1; fi\n'
            f'exec {shlex.quote(shutil.which("git"))} "$@"\n'
        )
        git.chmod(0o755)
        env = dict(os.environ)
        env.pop("MAHLER_VERSION_NO_FETCH", None)
        env["PATH"] = str(fake_bin) + os.pathsep + env["PATH"]

        self.assertEqual(launch_health.exact_live(sha, timeout=5, env=env), "mahler:" + sha)
        self.assertFalse(fetch_called.exists(), "health probe invoked git fetch")

    def test_exact_live_accepts_installed_head_that_contains_the_merge(self):
        merge, live = "a" * 40, "c" * 40
        home = Path(self.tmp.name)
        (home / "launch_ok").write_text(live)
        for requested, contains, expected in ((live, None, "mahler:" + live),
                                               (merge, 0, "mahler:" + live),
                                               (merge, 1, None), (merge, 128, None)):
            with patch.object(launch_health.subprocess, "run") as run:
                run.side_effect = ([Mock(returncode=0, stdout=live)]
                                   + ([Mock(returncode=contains)] if contains is not None else [])
                                   + ([Mock(returncode=1)] if contains == 1 else [])
                                   + [Mock(returncode=0)])
                self.assertEqual(launch_health.exact_live(requested), expected)
                if contains is not None:
                    self.assertEqual(run.call_args_list[1].args[0],
                                     ["git", "merge-base", "--is-ancestor", merge, live])
        (home / "launch_ok").write_text(live)
        with patch.object(launch_health.subprocess, "run") as run:
            run.side_effect = [Mock(returncode=0, stdout="d" * 40), Mock(returncode=1)]
            self.assertIsNone(launch_health.exact_live(merge))

    def test_exact_live_rejects_malformed_requested_and_marker_shas(self):
        marker = Path(self.tmp.name) / "launch_ok"
        for malformed in ("a" * 7, "g" * 40, "A" * 40, "a" * 64, ""):
            with self.subTest(sha=malformed), patch.object(launch_health.subprocess, "run") as run:
                marker.write_text("a" * 40)
                self.assertIsNone(launch_health.exact_live(malformed))
                marker.write_text(malformed)
                self.assertIsNone(launch_health.exact_live("a" * 40))
                run.assert_not_called()

    def test_exact_live_defers_only_for_healthy_proven_ancestor(self):
        proven, merge = "a" * 40, "b" * 40
        marker = Path(self.tmp.name) / "launch_ok"
        marker.write_text(proven)
        for reverse, health, expected in (
                (0, 0, launch_health.AWAITING_SELF_UPDATE),
                (0, 1, None), (1, 0, None), (128, 0, None)):
            with self.subTest(reverse=reverse, health=health):
                with patch.object(launch_health.subprocess, "run") as run:
                    run.side_effect = [Mock(returncode=0, stdout=proven),
                                       Mock(returncode=1), Mock(returncode=reverse),
                                       Mock(returncode=health)]
                    self.assertIs(launch_health.exact_live(merge), expected)

    def test_exact_live_defers_during_atomic_launch_ok_swap(self):
        # The daemon checks out the merge commit before _record_launch_ok
        # rewrites launch_ok atomically after a successful canary, so HEAD and
        # launch_ok briefly disagree. exact_live must defer (the daemon is
        # mid-self-update) instead of spuriously returning None.
        proven, merge = "a" * 40, "b" * 40
        home = Path(self.tmp.name)
        (home / "launch_ok").write_text(proven)
        with patch.object(launch_health.subprocess, "run") as run:
            run.side_effect = [
                Mock(returncode=0, stdout=merge),  # git rev-parse HEAD == merge
                Mock(returncode=0),                 # mahler version exits 0
            ]
            self.assertIs(launch_health.exact_live(merge),
                          launch_health.AWAITING_SELF_UPDATE)
            self.assertEqual(run.call_args_list[-1].args[0],
                             [str(home / "app" / "bin" / "mahler"), "version"])
        # An unrelated installed HEAD still yields no proof from a stale marker.
        with patch.object(launch_health.subprocess, "run") as run:
            run.side_effect = [Mock(returncode=0, stdout="c" * 40), Mock(returncode=1)]
            self.assertIsNone(launch_health.exact_live(merge))

    def test_exact_live_defers_during_jump_update_to_descendant(self):
        proven, merge, head = "a" * 40, "b" * 40, "c" * 40
        home = Path(self.tmp.name)
        marker = home / "launch_ok"
        marker.write_text(proven)
        for ancestry, health, expected in (
                (0, 0, launch_health.AWAITING_SELF_UPDATE),
                (0, 1, None), (1, 0, None), (128, 0, None)):
            with self.subTest(ancestry=ancestry, health=health):
                with patch.object(launch_health.subprocess, "run") as run:
                    run.side_effect = [Mock(returncode=0, stdout=head),
                                       Mock(returncode=ancestry),
                                       Mock(returncode=health)]
                    self.assertIs(launch_health.exact_live(merge), expected)
                    self.assertEqual(run.call_args_list[1].args[0],
                                     ["git", "merge-base", "--is-ancestor", merge, head])
                    self.assertEqual(run.call_count, 3 if ancestry == 0 else 2)
                    if ancestry == 0:
                        self.assertEqual(run.call_args_list[2].args[0],
                                         [str(home / "app" / "bin" / "mahler"), "version"])

        def changed(args, **kwargs):
            if args[:2] == ["git", "rev-parse"]:
                return Mock(returncode=0, stdout=head)
            if args[0] == "git":
                return Mock(returncode=0)
            marker.write_text(head)
            return Mock(returncode=0)

        with patch.object(launch_health.subprocess, "run", side_effect=changed):
            self.assertIsNone(launch_health.exact_live(merge))

    def start(self, project='a', number=1):
        return tick.start(self.ctx, project, self.led.item(project, number), 'build', 'claude')

    def schedule(self):
        tick.schedule(self.ctx, list(config.enabled_projects(self.cfg)))

    def state(self, key='launch_broken'):
        return json.loads(self.led.get_kv(key) or 'null')

    def test_real_row_runs_through_real_prompt(self):
        memory = Ledger(':memory:', clock=lambda: self.now)
        self.addCleanup(memory.close)
        self.ctx.led = memory
        item(memory, 'a', 1)
        row = memory.items('a', ['ready'])[0]
        self.assertIsInstance(row, sqlite3.Row)
        self.assertTrue(tick.start(self.ctx, 'a', row, 'build', 'claude'))
        self.assertIn('x/y', self.launch.call_args.args[-2])
        self.assertFalse(memory.q1("SELECT 1 FROM events WHERE kind='launch_failed'"))
        self.assertFalse(memory.q1("SELECT 1 FROM runs WHERE outcome LIKE 'launch failed%'"))

    def test_global_trip_blocks_same_tick_persists_and_recovers(self):
        with patch('mahler.tick.prompt.build', side_effect=AttributeError("'Row' has no get")) as build:
            self.schedule()
            self.assertEqual(build.call_count, 2)
            self.assertEqual(self.ctx.ping.call_count, 1)
            self.assertEqual(self.ctx.ping.call_args.kwargs['priority'], 'high')
            self.assertEqual(self.state()['sha'], 'abc1234')
            self.assertEqual(len(self.state('launch_failures')), 2)
            self.led.close()
            self.led = Ledger(self.path, clock=lambda: self.now)
            self.ctx.led = self.led
            self.now += timedelta(minutes=29, seconds=59)
            self.schedule()
            self.assertEqual(build.call_count, 2)
            self.assertTrue(any(h['kind'] == 'launch_broken' for h in self.ctx.holds))
            self.now += timedelta(seconds=1)
            self.schedule()
            self.assertEqual(build.call_count, 3)  # exactly one failing canary
            self.schedule()
            self.assertEqual(build.call_count, 3)
            self.assertEqual(self.ctx.ping.call_count, 1)
        self.now += timedelta(minutes=30)
        self.assertTrue(self.start())
        self.assertIsNone(self.state())
        self.assertEqual(self.ctx.ping.call_count, 2)
        self.assertIn('recovered', self.ctx.ping.call_args.args[0])
        self.assertTrue(self.start('b'))

    def test_project_recovery_resumes_every_item_parked_by_same_signature(self):
        item(self.led, 'a', 4)
        item(self.led, 'b', 2)
        same = runner.GitError("git fetch --quiet --prune: fatal: Invalid path '/private/tmp/x-37d0'")
        other = runner.GitError('git fetch: Permission denied (publickey)')
        for number, err in [(1, same), (2, same), (3, same), (4, other)]:
            for _ in range(tick.LAUNCH_FAIL_LIMIT):
                tick._item_launch_backoff(self.ctx, 'a', number, self.led.item('a', number), err)
        tick._item_launch_backoff(self.ctx, 'b', 1, self.led.item('b', 1), same)
        for number in (1, 2, 3, 4):
            self.assertEqual(self.led.item('a', number)['state'], 'parked')
        self.led.set_kv('launch_broken:a', json.dumps(dict(signature=launch_health.signature(same))))
        launch_health.succeeded(self.ctx, 'a', 99)
        for number in (1, 2, 3):
            self.assertEqual(self.led.item('a', number)['state'], 'ready')
            self.assertIsNone(self.led.q1(
                "SELECT 1 FROM items WHERE project='a' AND number=? AND state='parked'", (number,)))
            self.assertIsNone(self.state(f'wait:a#{number}'))
            row = self.led.q1("SELECT detail FROM events WHERE kind='launch_item_recovered' "
                              "AND project='a' AND number=?", (number,))
            self.assertIn(launch_health.signature(same), row['detail'])
        self.assertEqual(self.led.item('a', 4)['state'], 'parked')
        self.assertEqual(self.led.item('b', 1)['state'], 'waiting')

    def test_project_failure_does_not_block_or_recover_from_other_project(self):
        error = subprocess.CalledProcessError(128, ['git', 'fetch', '/tmp/repo'])
        for attempt in range(3):
            with patch('mahler.tick.runner.prepare', side_effect=error):
                self.assertFalse(self.start())
            # Healthy activity elsewhere breaks the global failure streak.
            item(self.led, 'b', attempt + 10)
            self.assertTrue(self.start('b', attempt + 10))
        self.assertIsNone(self.state())
        self.assertIsNotNone(self.state('launch_broken:a'))
        self.assertEqual(self.ctx.ping.call_args_list[-2].kwargs['priority'], 'default')  # breaker ping; item park ping follows
        attempts = self.prep.call_count
        self.assertFalse(self.start())
        self.assertEqual(self.prep.call_count, attempts)
        self.assertTrue(self.start('b'))
        self.assertIsNotNone(self.state('launch_broken:a'))
        self.now += timedelta(minutes=30)
        self.assertTrue(self.start())
        self.assertIsNone(self.state('launch_broken:a'))
        self.assertEqual(self.ctx.ping.call_count, 3)   # breaker, item park, recovery

    def test_clone_incident_discounts_items_and_survives_canaries(self):
        self.prep.side_effect = runner.GitError("git fetch --quiet --prune: fatal: Invalid path '/tmp/gone/head': No such file or directory")
        self.assertFalse(self.start())
        self.assertEqual(self.state('launch_fails:a#1')['count'], 1)
        self.assertFalse(self.start('a', 2))
        self.assertIsNone(self.state())
        self.assertIsNotNone(self.state('launch_broken:a'))
        self.assertFalse(self.led.get_kv('launch_fails:a#1'))
        self.assertFalse(self.led.get_kv('launch_fails:a#2'))
        self.led.close()
        self.led = Ledger(self.path, clock=lambda: self.now)
        self.ctx.led = self.led
        self.prep.side_effect = None
        self.assertTrue(self.start('b'))
        self.assertIsNotNone(self.state('launch_broken:a'))
        self.prep.side_effect = runner.GitError("git fetch --quiet --prune: fatal: Invalid path '/tmp/other/head': No such file or directory")
        for _ in range(4):
            self.now += timedelta(minutes=30)
            before = self.prep.call_count
            self.assertFalse(self.start('a', 2))
            self.assertFalse(self.start('a', 3))
            self.assertEqual(self.prep.call_count, before + 1)
            self.assertNotEqual(self.led.item('a', 2)['state'], 'parked')
            self.assertFalse(self.led.get_kv('launch_fails:a#2'))
            self.assertIsNone(self.led.lease('a', 2))
            self.assertEqual(self.led.item('a', 2)['attempts'], 0)
        self.now += timedelta(minutes=30)
        self.prep.side_effect = None
        self.assertTrue(self.start('a', 2))
        self.assertIsNone(self.state('launch_broken:a'))

    def test_proven_clone_failure_preserves_pr_stage_without_charging(self):
        self.prep.side_effect = runner.ClonePreflightError("cannot repair core.worktree")
        self.led.set_state('a', 1, 'verifying', 'pr open')
        self.assertFalse(tick.start(self.ctx, 'a', self.led.item('a', 1), 'fix', 'claude'))
        self.assertIsNotNone(self.state('launch_broken:a'))
        self.assertEqual(self.led.item('a', 1)['state'], 'verifying')
        self.assertFalse(self.led.get_kv('launch_fails:a#1'))
        self.assertIsNone(self.led.lease('a', 1))
        for _ in range(3):
            self.now += timedelta(minutes=30)
            self.assertFalse(tick.start(self.ctx, 'a', self.led.item('a', 1), 'fix', 'claude'))
            self.assertEqual(self.led.item('a', 1)['state'], 'verifying')
            self.assertEqual(self.led.item('a', 1)['attempts'], 0)
            self.assertFalse(self.led.get_kv('launch_fails:a#1'))
        self.now += timedelta(minutes=30)
        self.prep.side_effect = None
        with patch('mahler.tick.prompt.build', return_value='fix prompt'):
            self.assertTrue(tick.start(self.ctx, 'a', self.led.item('a', 1), 'fix', 'claude'))
        self.assertEqual(self.led.item('a', 1)['state'], 'working')
        self.assertIsNone(self.state('launch_broken:a'))

    def test_transient_eintr_never_opens_breakers_or_pings(self):
        for err in (runner.TransientGitError("git fetch --quiet: fatal: Unable to read current working directory: Interrupted system call"),
                    runner.TransientClonePreflightError("clone config inaccessible (transient); inspect local core.worktree"),
                    runner.GitError("git ls-files: Interrupted system call")):
            for n in (1, 2):
                self.prep.side_effect = err
                for project in ('a',):
                    self.assertFalse(self.start(project, n))
            self.assertIsNone(self.state())
            self.assertIsNone(self.state('launch_broken:a'))
        self.ctx.ping.assert_not_called()
        for n in (1, 2):
            self.assertNotEqual(self.led.item('a', n)['state'], 'parked')

    def test_transient_item_waits_instead_of_parking(self):
        self.prep.side_effect = runner.TransientGitError("git fetch: Interrupted system call")
        for _ in range(5):
            self.assertFalse(self.start('a', 1))
            self.now += timedelta(hours=3)
        self.assertEqual(self.led.item('a', 1)['state'], 'waiting')
        self.assertEqual(waits.load(self.led, 'a', 1)['cause'], 'launch')
        self.assertTrue(waits.load(self.led, 'a', 1)['transient'])
        self.assertIsNone(self.state('launch_broken:a'))
        self.ctx.ping.assert_not_called()

    def test_real_clone_preflight_error_still_opens_project_breaker(self):
        self.prep.side_effect = runner.ClonePreflightError("clone config is a symlink; inspect local core.worktree")
        self.assertFalse(self.start('a', 1))
        self.assertIsNotNone(self.state('launch_broken:a'))
        self.assertEqual(self.ctx.ping.call_count, 1)

    def test_unrelated_clone_fetch_failures_do_not_promote(self):
        self.prep.side_effect = runner.GitError("git fetch --quiet: fatal: Invalid path '/tmp/gone': No such file or directory")
        self.assertFalse(self.start())
        self.prep.side_effect = runner.GitError("git fetch --quiet: fatal: bad config line 3 in file /tmp/config")
        self.assertFalse(self.start('a', 2))
        self.assertIsNone(self.state())
        self.assertIsNone(self.state('launch_broken:a'))
        self.assertEqual(self.state('launch_fails:a#1')['count'], 1)
        self.assertEqual(self.state('launch_fails:a#2')['count'], 1)

    def test_transient_eintr_fetch_failures_never_open_global_breaker(self):
        self.prep.side_effect = runner.GitError("git fetch --quiet --prune: fatal: Unable to read current working directory: Interrupted system call")
        self.assertFalse(self.start('a', 1))
        self.assertFalse(self.start('b', 1))
        self.assertIsNone(self.state())
        self.assertIsNone(self.state('launch_broken:a'))
        self.assertIsNone(self.state('launch_broken:b'))
        self.ctx.ping.assert_not_called()

    def test_cwd_only_fetch_failure_never_opens_global_breaker(self):
        self.prep.side_effect = runner.GitError("git fetch --quiet --prune: fatal: Unable to read current working directory: No such file or directory")
        self.assertFalse(self.start('a', 1))
        self.assertFalse(self.start('b', 1))
        self.assertIsNone(self.state())
        self.assertIsNone(self.state('launch_broken:a'))
        self.assertIsNone(self.state('launch_broken:b'))
        self.ctx.ping.assert_not_called()

    def test_transient_https_fallback_does_not_open_global_breaker(self):
        denied = subprocess.CompletedProcess([], 128, "", "Permission denied (publickey)")
        url = subprocess.CompletedProcess([], 0, "git@github.com:o/r.git", "")
        transient = subprocess.CompletedProcess([], 128, "", "Unable to read current working directory")
        def result(command, **kwargs):
            return url if "get-url" in command else transient if "-c" in command else denied
        with patch.object(runner.subprocess, "run", side_effect=result), \
                patch.object(runner.time, "sleep"):
            with self.assertRaises(runner.GitError) as error:
                runner.fetch_origin("/r", "--prune", "origin")
        self.prep.side_effect = error.exception
        self.assertFalse(self.start('a', 1))
        self.assertFalse(self.start('b', 1))
        self.assertIsNone(self.state())
        self.assertIsNone(self.state('launch_broken:a'))
        self.assertIsNone(self.state('launch_broken:b'))
        self.ctx.ping.assert_not_called()

    def test_clone_promotion_restores_provisional_pr_wait(self):
        self.prep.side_effect = runner.GitError("git fetch --quiet: fatal: Invalid path '/tmp/gone': No such file or directory")
        self.led.set_state('a', 1, 'verifying', 'pr open')
        self.assertFalse(tick.start(self.ctx, 'a', self.led.item('a', 1), 'fix', 'claude'))
        self.assertEqual(self.state('wait:a#1')['resume'], 'verifying')
        self.assertFalse(self.start('a', 2))
        self.assertEqual(self.led.item('a', 1)['state'], 'verifying')
        self.assertFalse(self.led.get_kv('wait:a#1'))
        self.assertFalse(self.led.get_kv('launch_fails:a#1'))

    def test_launch_failure_cleans_prepared_worktree_and_run_branch(self):
        run_id = self.led.q1('SELECT MAX(id) AS id FROM runs')['id'] or 0
        prepared = {
            'worktree': os.path.join(self.tmp.name, 'worktree'),
            'branch': f'mahler/1-title-r{run_id + 1}',
            'replayed': False, 'kept': None,
        }
        with patch('mahler.tick.runner.prepare', return_value=prepared), \
             patch('mahler.tick.prompt.build', side_effect=RuntimeError('prompt failed')), \
             patch('mahler.tick.runner.remove_worktree') as remove:
            self.assertFalse(self.start())
        actual_run_id = self.led.q1('SELECT MAX(id) AS id FROM runs')['id']
        remove.assert_called_once_with(self.cfg['projects']['a']['path'],
                                       prepared['worktree'],
                                       f'mahler/1-title-r{actual_run_id}',
                                       runner.worktree_root(self.cfg['projects']['a']))

    def test_success_breaks_global_failure_streak(self):
        with patch('mahler.tick.prompt.build', side_effect=AttributeError('broken')):
            self.assertFalse(self.start())
        self.assertTrue(self.start('b'))
        with patch('mahler.tick.prompt.build', side_effect=AttributeError('broken')):
            self.assertFalse(self.start('a', 2))
        self.assertIsNone(self.state())

    def test_direct_fix_start_is_held_without_claim_or_run(self):
        with patch('mahler.tick.prompt.build', side_effect=AttributeError('broken')):
            self.start()
            self.start('a', 2)
        before = self.led.q1('SELECT COUNT(*) AS n FROM runs')['n']
        self.assertFalse(tick.start(self.ctx, 'a', self.led.item('a', 3), 'fix', 'claude'))
        self.assertEqual(self.led.q1('SELECT COUNT(*) AS n FROM runs')['n'], before)
        self.assertIsNone(self.led.lease('a', 3))

    def test_item_backs_off_then_parks_with_ping_and_resume_resets(self):
        from mahler import sync
        err = runner.GitError('git fetch: Permission denied (publickey)')
        self.prep.side_effect = err
        self.start()
        it = self.led.item('a', 1)
        self.assertEqual((it['state'], self.state('wait:a#1')['cause']), ('waiting', 'launch'))
        self.ctx.ping.assert_not_called()
        for _ in range(2):
            self.led.set_state('a', 1, 'ready', 'retry')
            self.start()
        self.assertEqual(self.led.item('a', 1)['state'], 'parked')
        self.assertIn('Launch failed', self.ctx.ping.call_args_list[-1].args[0])
        self.assertIn('publickey', self.ctx.ping.call_args_list[-1].args[1])
        self.assertEqual(self.led.item('a', 2)['state'], 'ready')   # others unaffected
        sync.resume_item(self.led, 'a', 1)
        self.assertEqual(self.led.get_kv('launch_fails:a#1'), '')

    def test_launch_backoff_grows_exponentially(self):
        self.prep.side_effect = runner.GitError('denied')
        self.start()
        first = self.state('wait:a#1')
        self.led.set_state('a', 1, 'ready', 'retry')
        self.start()
        second = self.state('wait:a#1')
        gap = lambda w: (launch_health.parse(w['next_at']) - self.now).total_seconds() / 60
        self.assertEqual((gap(first), gap(second)), (15, 30))

    def test_pr_stage_launch_failures_also_park_and_ping(self):
        self.prep.side_effect = runner.GitError('Permission denied (publickey)')
        self.led.set_state('a', 1, 'verifying', 'pr open')
        for _ in range(3):
            self.assertFalse(tick.start(self.ctx, 'a', self.led.item('a', 1), 'fix', 'claude'))
        self.assertEqual(self.led.item('a', 1)['state'], 'parked')
        self.assertIn('Launch failed', self.ctx.ping.call_args_list[-1].args[0])

    def test_pr_stage_launch_failures_wait_with_backoff_before_parking(self):
        self.prep.side_effect = runner.GitError('Permission denied (publickey)')
        self.led.set_state('a', 1, 'verifying', 'pr open')
        gaps = []
        for _ in range(2):
            self.assertFalse(tick.start(self.ctx, 'a', self.led.item('a', 1), 'fix', 'claude'))
            self.assertEqual(self.led.item('a', 1)['state'], 'waiting')
            wait = self.state('wait:a#1')
            self.assertEqual((wait['cause'], wait['resume']), ('launch', 'verifying'))
            gaps.append((launch_health.parse(wait['next_at']) - self.now).total_seconds() / 60)
            self.led.set_state('a', 1, 'verifying', 'wait over')
        self.assertEqual(gaps, [15, 30])

    def test_different_failure_resets_item_count_and_success_clears_it(self):
        self.prep.side_effect = runner.GitError('boom one')
        self.start()
        self.assertEqual(self.state('launch_fails:a#1')['count'], 1)
        self.prep.side_effect = runner.GitError('totally different')
        self.led.set_state('a', 1, 'ready', 'retry')
        self.start()
        self.assertEqual(self.state('launch_fails:a#1')['count'], 1)
        self.prep.side_effect = None
        self.prep.return_value = {'worktree': self.tmp.name, 'branch': 'test',
                                  'replayed': False, 'kept': None}
        self.led.set_state('a', 1, 'ready', 'retry')
        self.start()
        self.assertEqual(self.led.get_kv('launch_fails:a#1'), '')

    def test_pass_budget_exceeded_from_prepare_ends_run_as_launch_failure(self):
        """PassBudgetExceeded (a BaseException) from runner.prepare must end the
        run as a launch failure, release the lease, clean up the worktree, and
        count toward launch_health — never reported as a platform-level silent."""
        from mahler.scheduler import PassBudgetExceeded
        self.prep.side_effect = PassBudgetExceeded(
            "ensure_private_dir:57 via config.ensure_private_dir:57")
        with self.assertRaises(PassBudgetExceeded):   # must keep unwinding
            self.start()
        run = self.led.last_run("a", 1)
        self.assertEqual(run["status"], "ended")
        self.assertIn("pass budget exhausted", run["outcome"])
        self.assertIsNone(self.led.lease("a", 1))          # lease released
        self.assertIsNone(self.led.get_kv("hold_reason:claude"))  # no platform hold
        self.assertTrue(self.led.q1(
            "SELECT 1 FROM events WHERE kind='launch_failed'"))

    def test_repeated_host_stall_sends_exactly_one_ping(self):
        """Same filesystem stall on 2+ consecutive ticks sends exactly one
        default-priority ping naming the operation and path, and clears on success."""
        from mahler.runner import _FsTimeout
        err = _FsTimeout("ensure_private_dir",
                         "/Volumes/ExtSSD160/.mahler-worktrees/x", 10)
        self.prep.side_effect = err

        # First stall: no ping yet
        self.ctx.tick_id = 1
        self.assertFalse(self.start())
        self.assertFalse(self.start())
        self.assertFalse(self.start('a', 2))
        self.ctx.ping.assert_not_called()

        # Second stall: exactly one default-priority ping
        self.ctx.tick_id = 2
        self.prep.side_effect = _FsTimeout("ensure_private_dir",
                                           "/Volumes/ExtSSD160/worktrees/2-run4", 10)
        self.assertFalse(self.start('a', 2))
        self.assertEqual(self.ctx.ping.call_count, 1)
        self.assertEqual(self.ctx.ping.call_args.kwargs.get('priority', 'default'), 'default')
        self.assertIn('ensure_private_dir', self.ctx.ping.call_args.args[1])
        self.assertIn('/Volumes/ExtSSD160/worktrees/2-run4', self.ctx.ping.call_args.args[1])
        self.assertIn('macOS permission dialog', self.ctx.ping.call_args.args[1])

        # Third stall: still only one ping (deduplicated)
        self.ctx.tick_id = 3
        self.assertFalse(self.start())
        self.assertEqual(self.ctx.ping.call_count, 1)

        # Successful launch clears the host-problem tracking
        self.prep.side_effect = None
        self.prep.return_value = {'worktree': self.tmp.name, 'branch': 'test',
                                  'replayed': False, 'kept': None}
        self.led.set_state('a', 2, 'ready', 'retry')
        self.assertTrue(self.start('a', 2))
        self.assertEqual(self.ctx.ping.call_count, 1)  # no new ping after recovery
        self.prep.side_effect = err
        self.ctx.tick_id = 4
        self.assertFalse(self.start())
        self.assertEqual(self.ctx.ping.call_count, 1)
        self.ctx.tick_id = 5
        self.assertFalse(self.start())
        self.assertEqual(self.ctx.ping.call_count, 2)

    def test_host_stalls_accumulate_across_projects_and_success_resets_episode(self):
        self.prep.side_effect = runner._FsTimeout("ensure_private_dir", "/repo/a", 10)
        self.ctx.tick_id = 1
        self.assertFalse(self.start('a', 1))
        self.ctx.ping.assert_not_called()

        self.ctx.tick_id = 2
        self.prep.side_effect = runner._FsTimeout("ensure_private_dir", "/repo/b", 10)
        self.assertFalse(self.start('b', 1))
        self.assertEqual(self.ctx.ping.call_count, 1)
        self.assertEqual(self.ctx.ping.call_args.kwargs.get('priority', 'default'), 'default')
        self.assertEqual(self.ctx.ping.call_args.kwargs['project'], 'b')
        self.assertEqual(self.ctx.ping.call_args.kwargs['number'], 1)

        self.ctx.tick_id = 3
        self.assertFalse(self.start('a', 2))
        self.assertEqual(self.ctx.ping.call_count, 1)

        # A success in another project clears the entire host episode.
        self.prep.side_effect = None
        self.assertTrue(self.start('a', 3))
        self.assertEqual(self.ctx.ping.call_count, 1)
        self.prep.side_effect = runner._FsTimeout("ensure_private_dir", "/repo/b", 10)
        self.ctx.tick_id = 4
        self.assertFalse(self.start('b', 1))
        self.assertEqual(self.ctx.ping.call_count, 1)
        self.ctx.tick_id = 5
        self.assertFalse(self.start('a', 2))
        self.assertEqual(self.ctx.ping.call_count, 2)
        self.assertEqual(self.ctx.ping.call_args.kwargs.get('priority', 'default'), 'default')

    def test_host_stalls_must_be_on_consecutive_ticks_and_same_operation(self):
        self.ctx.tick_id = 10
        self.prep.side_effect = runner._FsTimeout("fetch", "/repo", 120)
        self.assertFalse(self.start())
        self.ctx.tick_id = 12
        self.assertFalse(self.start())
        self.ctx.ping.assert_not_called()
        self.ctx.tick_id = 13
        self.prep.side_effect = runner._FsTimeout("worktree_add", "/repo", 120)
        self.assertFalse(self.start())
        self.ctx.ping.assert_not_called()
        self.prep.side_effect = runner._FsTimeout("fetch", "/repo", 120)
        self.assertFalse(self.start())
        self.assertEqual(self.ctx.ping.call_count, 1)

    def test_scheduler_assigns_persistent_tick_sequence(self):
        with patch.object(scheduler.config, "enabled_projects", return_value=[]), \
             patch.object(scheduler, "run_pass"), \
             patch.object(scheduler, "record_holds"), \
             patch.object(self.ctx.capacity, "flush"):
            scheduler.tick(self.ctx)
            first = self.ctx.tick_id
            scheduler.tick(self.ctx)
            self.assertEqual(self.ctx.tick_id, first + 1)
            other = scheduler.Ctx(self.cfg, self.led)
            with patch.object(other.capacity, "flush"):
                scheduler.tick(other)
            self.assertEqual(other.tick_id, first + 2)

    def test_history_bounded_and_signatures_normalized(self):
        for n in range(60):
            launch_health.failed(self.ctx, 'a', 1, n + 1,
                                 RuntimeError(f'failure {n} at /tmp/run{n}/file deadbeef\nmore'))
        self.assertEqual(len(self.state('launch_failures')), 50)
        self.assertEqual(len({f['signature'] for f in self.state('launch_failures')}), 1)
        self.assertEqual(self.ctx.ping.call_count, 1)
        self.assertEqual(launch_health.signature(RuntimeError('at src/alpha.py 123 abcdefab')),
                         launch_health.signature(RuntimeError('at lib/beta.py 456 deadbeef')))
        self.assertNotEqual(launch_health.signature(ValueError('oops')),
                            launch_health.signature(TypeError('oops')))

    def idle_reasons(self):
        return _idle(self.cfg, self.led,
                     {"paused": False, "peak": None, "quota": []}, [], self.now)["reasons"]

    def test_console_global_breaker_without_pending_candidates(self):
        # Shipping attempts review/fix launches after schedule_holds is saved.
        for project in ('a', 'b'):
            for row in self.led.items(project):
                self.led.set_state(project, row['number'], 'verifying')
        scheduler.record_holds(self.ctx)
        with patch('mahler.tick.prompt.build', side_effect=AttributeError('broken')):
            self.start()
            self.start('a', 2)
        for age in (0, 5, 31):
            with self.subTest(minutes=age):
                self.now = NOW + timedelta(minutes=age)
                reasons = self.idle_reasons()
                self.assertEqual(len(reasons), 1)
                self.assertIn('All projects: launches paused', reasons[0]['text'])
                self.assertIn('AttributeError: broken', reasons[0]['text'])
                self.assertEqual(reasons[0]['countdown'],
                                 f"next attempt in {max(0, 30 - age)}m")
        launch_health.succeeded(self.ctx, 'a', 100)
        self.assertIn('waiting on CI', self.idle_reasons()[0]['text'])

    def test_console_project_breaker_empty_backlog_and_recovery(self):
        for project in ('a', 'b'):
            for row in self.led.items(project):
                self.led.set_state(project, row['number'], 'done')
        for run in range(1, 4):
            launch_health.failed(self.ctx, 'a', 1, run, RuntimeError('git failed'))
        reasons = self.idle_reasons()
        self.assertEqual(len(reasons), 1)
        self.assertIn('a: launches paused — RuntimeError: git failed', reasons[0]['text'])
        self.assertIn('30m', reasons[0]['countdown'])
        launch_health.succeeded(self.ctx, 'a', 4)
        self.assertIn('backlog is empty', self.idle_reasons()[0]['text'])

    def test_console_breaker_not_duplicated_or_retained_by_snapshot(self):
        with patch('mahler.tick.prompt.build', side_effect=AttributeError('broken')):
            self.schedule()
        scheduler.record_holds(self.ctx)
        reasons = self.idle_reasons()
        self.assertEqual(len(reasons), 1)
        self.assertIn('All projects: launches paused', reasons[0]['text'])
        launch_health.succeeded(self.ctx, 'a', 100)
        self.assertFalse(any('launches paused' in r['text'] for r in self.idle_reasons()))


class LaunchRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        state = patch.object(config, 'STATE', self.tmp.name)
        state.start()
        self.addCleanup(state.stop)
        root = patch.object(config, 'REPO_ROOT', str(self.home / 'app'))
        root.start()
        self.addCleanup(root.stop)
        self.led = Ledger(':memory:')
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(mk_cfg({}), self.led)
        self.ctx.say = Mock()
        self.ctx.ping = Mock()
        self.sha = 'a' * 40
        head = patch.object(launch_health.version, '_git', return_value=(True, self.sha))
        self.git = head.start()
        self.addCleanup(head.stop)

    def test_success_records_full_app_head_atomically_only_when_changed(self):
        marker = self.home / 'launch_ok'
        launch_health.succeeded(self.ctx, 'a', 1)
        self.assertEqual(marker.read_text(), self.sha + '\n')
        self.git.assert_called_with(['rev-parse', 'HEAD'], config.REPO_ROOT)
        with patch.object(launch_health.os, 'replace', wraps=launch_health.os.replace) as replace:
            launch_health.succeeded(self.ctx, 'a', 2)
            replace.assert_not_called()
            self.git.return_value = (True, 'b' * 40)
            launch_health.succeeded(self.ctx, 'a', 3)
            replace.assert_called_once()
        self.assertEqual(marker.read_text(), 'b' * 40 + '\n')
        self.assertEqual(list(self.home.iterdir()), [marker])

    def test_task_checkout_never_records_launch_ok(self):
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        with patch.object(config, 'REPO_ROOT', other.name):
            launch_health.succeeded(self.ctx, 'a', 1)
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertEqual(json.loads(self.led.get_kv('launch_successes'))['global'], 1)

    def test_failed_write_preserves_marker_and_successful_launch_recovery(self):
        marker = self.home / 'launch_ok'
        marker.write_text('b' * 40 + '\n')
        self.led.set_kv('launch_broken', json.dumps({'signature': 'broken'}))
        with patch.object(launch_health.os, 'replace', side_effect=OSError('disk failure')):
            launch_health.succeeded(self.ctx, 'a', 1)
        self.assertEqual(marker.read_text(), 'b' * 40 + '\n')
        self.assertEqual(list(self.home.iterdir()), [marker])
        self.assertEqual(json.loads(self.led.get_kv('launch_successes'))['global'], 1)
        self.assertIsNone(json.loads(self.led.get_kv('launch_broken')))
        self.ctx.say.assert_called_once()

    def test_git_failure_does_not_write_or_raise(self):
        self.git.return_value = (False, '')
        launch_health.succeeded(self.ctx, 'a', 1)
        self.assertFalse((self.home / 'launch_ok').exists())
        self.ctx.say.assert_called_once()

    def test_exit_code_requires_global_breaker_and_different_valid_launch_head(self):
        marker = self.home / 'launch_ok'
        for scope in (None, 'launch_broken:a', 'launch_broken'):
            for good in (None, '', 'invalid', self.sha, 'b' * 40):
                with self.subTest(scope=scope, good=good):
                    for key in ('launch_broken', 'launch_broken:a'):
                        self.led.set_kv(key, json.dumps({'signature': 'broken'} if scope == key else None))
                    marker.unlink(missing_ok=True)
                    if good is not None:
                        marker.write_text(good + '\n')
                    expected = 3 if scope == 'launch_broken' and good == 'b' * 40 else 0
                    self.assertEqual(launch_health.tick_exit_code(self.led), expected)
        self.git.return_value = (False, '')
        self.assertEqual(launch_health.tick_exit_code(self.led), 0)

    def test_cli_propagates_breaker_created_during_tick_before_ledger_closes(self):
        from argparse import Namespace
        from mahler import cli
        (self.home / 'launch_ok').write_text('b' * 40 + '\n')

        def trip(ctx):
            ctx.led.set_kv('launch_broken', json.dumps({'signature': 'broken'}))

        with patch.object(scheduler, 'take_lock') as take_lock, \
                patch.object(scheduler, 'tick', side_effect=trip):
            self.assertEqual(cli.cmd_tick(Namespace(dry_run=False, no_hot_hold=False),
                                          mk_cfg({}), self.led), 3)
        take_lock.return_value.close.assert_called_once_with()

    def test_state_default_honors_mahler_home_in_fresh_process(self):
        result = subprocess.run(
            [sys.executable, '-c',
             'from mahler import config; print(config.STATE)'],
            cwd=Path(__file__).resolve().parent.parent,
            env={**os.environ, 'MAHLER_HOME': self.tmp.name},
            capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), self.tmp.name)
