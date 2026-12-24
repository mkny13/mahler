"""Subprocess regression tests for the repository test-suite gates."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import tests
from mahler import config, runner

tests.install_runner_guard()


ROOT = Path(__file__).resolve().parent.parent
STRICT_RUNNER = ROOT / "tests" / "run_strict.py"
RANDOM_RUNNER = ROOT / "tests" / "run_random.py"


class RunnerIsolationGuardTests(unittest.TestCase):
    def test_process_inspection_rejects_live_runs_paths(self):
        calls = (
            lambda: runner.find_run_processes(),
            lambda: runner._merge_open_marker_ownership({}),
            lambda: runner._read_ownership(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            default_runs = Path(tmp) / "default-runs"
            default_runs.mkdir()
            alias = Path(tmp) / "alias"
            alias.symlink_to(default_runs, target_is_directory=True)
            paths = (
                default_runs, default_runs / "nested", alias / "nested",
                Path(config.HOME) / ".mahler", Path(config.HOME) / ".mahler" / "runs",
            )
            with mock.patch.object(config, "DEFAULT_RUNS_DIR", str(default_runs)), \
                    mock.patch.object(runner, "_process_snapshot", return_value={}), \
                    mock.patch.object(Path, "glob", return_value=iter(())):
                for platform in ("linux", "darwin"):
                    with mock.patch.object(runner.sys, "platform", platform):
                        for path in paths:
                            for call in calls:
                                with self.subTest(platform=platform, path=path, call=call), \
                                        mock.patch.object(config, "RUNS_DIR", str(path)), \
                                        self.assertRaisesRegex(AssertionError, "RUNS_DIR"):
                                    call()


def run_runner(runner, suite_dir, *args, dev_mode=False, extra_env=None):
    command = [sys.executable]
    if dev_mode:
        command.extend(("-X", "dev"))
    command.extend((str(runner), "--start-directory", str(suite_dir), *args))
    env = {
        "HOME": str(suite_dir),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(ROOT),
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        command,
        cwd=suite_dir,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


class LiveStateIsolationTests(unittest.TestCase):
    MODULES = ("tests.test_ship", "tests.test_finalize", "tests.test_escalation",
               "tests.test_tick_capacity", "tests.test_exploration")

    def test_suite_run_leaves_starting_mahler_home_untouched(self):
        # mahler#2029: unisolated modules wrote launch_ok/runs/worktrees into
        # $MAHLER_HOME, so a task branch SHA became the daemon's launch-proven commit.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "mahler-home"
            home.mkdir()
            env = {**os.environ, "MAHLER_HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"}
            env.pop("MAHLER_RUNS_DIR", None)
            result = subprocess.run(
                [sys.executable, "-m", "unittest", *self.MODULES],
                cwd=ROOT, capture_output=True, text=True, env=env, timeout=500,
            )
            self.assertEqual(0, result.returncode, result.stderr[-2000:])
            self.assertEqual([], sorted(p.name for p in home.iterdir()))

    def test_state_paths_leave_the_starting_home_whatever_loads_mahler_first(self):
        # mahler#2343: discovery loads test_accounts first. The ledger backup folder
        # was computed when that loaded Mahler, before test_board isolated the state.
        # Mahler is already loaded here, so a path computed at import fails even
        # though test_accounts now isolates first.
        script = textwrap.dedent("""
            import json, sys, unittest
            sys.path.insert(0, "tests")
            from mahler import backup, config
            import test_accounts
            after_first = config.STATE
            import test_board
            print(json.dumps([after_first, config.STATE, backup.ledger_root({})]))
        """)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "mahler-home"
            home.mkdir()
            env = {**os.environ, "MAHLER_HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"}
            env.pop("MAHLER_RUNS_DIR", None)
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=ROOT, capture_output=True, text=True, env=env, timeout=60,
            )
            self.assertEqual(0, result.returncode, result.stderr[-2000:])
            for path in json.loads(result.stdout):
                with self.subTest(path=path):
                    self.assertFalse(Path(path).resolve().is_relative_to(home))
            self.assertEqual([], sorted(p.name for p in home.iterdir()))


class FixtureSuiteTestCase(unittest.TestCase):
    def setUp(self):
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.suite_dir = Path(temporary_directory.name)

    def write_test(self, name, source):
        (self.suite_dir / name).write_text(textwrap.dedent(source))


class RunnerEnvironmentTests(FixtureSuiteTestCase):
    def test_unpatched_process_inspection_fails_all_suite_runners(self):
        self.write_test(
            "test_live_runs.py",
            """
            import tests
            import unittest
            from mahler import runner

            class LiveRunsTest(unittest.TestCase):
                def test_unpatched_runs(self):
                    runner.find_run_processes()
            """,
        )
        env = {
            "HOME": str(self.suite_dir),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(ROOT),
        }
        discovery = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", str(self.suite_dir)],
            cwd=self.suite_dir, capture_output=True, text=True, env=env, timeout=30,
        )
        for result in (discovery, run_runner(STRICT_RUNNER, self.suite_dir, dev_mode=True),
                       run_runner(RANDOM_RUNNER, self.suite_dir)):
            with self.subTest(command=result.args):
                self.assertNotEqual(0, result.returncode)
                self.assertIn("Test process inspection requires an isolated RUNS_DIR", result.stderr)

    def test_fixture_subprocess_does_not_inherit_state_or_credentials(self):
        self.write_test(
            "test_environment.py",
            """
            import os
            from pathlib import Path
            import unittest
            from mahler import config

            class EnvironmentTest(unittest.TestCase):
                def test_isolated_environment(self):
                    home = Path(os.environ["HOME"])
                    self.assertEqual(home.resolve(), Path.cwd().resolve())
                    self.assertEqual(str(home / ".mahler"), config.STATE)
                    self.assertEqual(str(home / ".mahler" / "runs"), config.RUNS_DIR)
                    for name in (
                        "MAHLER_HOME", "MAHLER_RUNS_DIR", "MAHLER_CONFIG",
                        "GH_TOKEN", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY",
                        "UNRELATED_PARENT_SECRET",
                    ):
                        self.assertNotIn(name, os.environ)
            """,
        )
        poisoned = {
            "MAHLER_HOME": "/fake/live-state",
            "MAHLER_RUNS_DIR": "/fake/live-runs",
            "MAHLER_CONFIG": "/fake/config",
            "GH_TOKEN": "fake-token",
            "GITHUB_TOKEN": "fake-token",
            "AWS_SECRET_ACCESS_KEY": "fake-secret",
            "UNRELATED_PARENT_SECRET": "fake-secret",
        }
        with mock.patch.dict(os.environ, poisoned):
            for runner in (STRICT_RUNNER, RANDOM_RUNNER):
                with self.subTest(runner=runner.name):
                    result = run_runner(runner, self.suite_dir)
                    self.assertEqual(0, result.returncode, result.stderr)


class StrictRunnerGateTests(FixtureSuiteTestCase):
    def run_strict(self):
        return run_runner(STRICT_RUNNER, self.suite_dir, dev_mode=True)

    def test_clean_fixture_suite_succeeds(self):
        self.write_test(
            "test_clean.py",
            """
            import unittest

            class CleanTest(unittest.TestCase):
                def test_passes(self):
                    self.assertTrue(True)
            """,
        )
        result = self.run_strict()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("OK", result.stderr)

    def test_assertion_failure_exits_nonzero_and_identifies_cause(self):
        self.write_test(
            "test_failure.py",
            """
            import unittest

            class FailureTest(unittest.TestCase):
                def test_assertion_fails(self):
                    self.assertEqual(1, 2, "fixture assertion failed")
            """,
        )
        result = self.run_strict()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("FAIL: test_assertion_fails", result.stderr)
        self.assertIn("AssertionError: 1 != 2 : fixture assertion failed", result.stderr)

    def test_resource_warning_exits_nonzero_and_identifies_cause(self):
        self.write_test(
            "test_resource_warning.py",
            """
            import unittest
            import warnings

            class ResourceWarningTest(unittest.TestCase):
                def test_warns(self):
                    warnings.warn("fixture resource leaked", ResourceWarning)
            """,
        )
        result = self.run_strict()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("ERROR: test_warns", result.stderr)
        self.assertIn("ResourceWarning: fixture resource leaked", result.stderr)

    def test_unraisable_finalized_during_gc_exits_nonzero_and_identifies_cause(self):
        self.write_test(
            "test_unraisable.py",
            """
            import unittest

            class BrokenFinalizer:
                def __del__(self):
                    raise RuntimeError("fixture finalizer exploded")

            class UnraisableTest(unittest.TestCase):
                def test_creates_cycle(self):
                    cycle = []
                    cycle.extend((cycle, BrokenFinalizer()))
                    self.assertEqual(2, len(cycle))
            """,
        )
        result = self.run_strict()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("RuntimeError: fixture finalizer exploded", result.stderr)
        self.assertIn("FAILED: 1 unraisable exception(s)", result.stderr)

    def test_unclosed_sqlite_connection_names_the_test_that_opened_it(self):
        self.write_test(
            "test_sqlite_leak.py",
            """
            import sqlite3
            import unittest

            class SqliteLeakTest(unittest.TestCase):
                def test_leaks_connection(self):
                    cycle = [sqlite3.connect(":memory:")]
                    cycle.append(cycle)
            """,
        )
        result = self.run_strict()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("unclosed database", result.stderr)
        self.assertIn(
            "opened during test_sqlite_leak.SqliteLeakTest.test_leaks_connection",
            result.stderr,
        )
        self.assertIn("test_sqlite_leak.py", result.stderr)


class RandomRunnerGateTests(FixtureSuiteTestCase):
    def test_same_seed_repeats_the_same_order(self):
        order_path = self.suite_dir / "order.log"
        self.write_test(
            "test_order.py",
            """
            import os
            import unittest

            def record(name):
                with open(os.environ["TEST_ORDER_LOG"], "a") as stream:
                    stream.write(name + "\\n")

            class OrderTest(unittest.TestCase):
                def test_alpha(self): record("alpha"); self.assertTrue(True)
                def test_beta(self): record("beta"); self.assertTrue(True)
                def test_gamma(self): record("gamma"); self.assertTrue(True)
                def test_delta(self): record("delta"); self.assertTrue(True)
                def test_epsilon(self): record("epsilon"); self.assertTrue(True)
                def test_zeta(self): record("zeta"); self.assertTrue(True)
            """,
        )
        orders = []
        for _ in range(2):
            order_path.unlink(missing_ok=True)
            result = run_runner(
                RANDOM_RUNNER,
                self.suite_dir,
                "987654321",
                extra_env={"TEST_ORDER_LOG": str(order_path)},
            )
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn("random order seed: 987654321", result.stdout)
            orders.append(order_path.read_text().splitlines())
        self.assertEqual(orders[0], orders[1])
        self.assertEqual(6, len(orders[0]))

    def test_failure_propagates_nonzero_exit(self):
        self.write_test(
            "test_random_failure.py",
            """
            import unittest

            class RandomFailureTest(unittest.TestCase):
                def test_fails(self):
                    self.fail("random fixture failure propagated")
            """,
        )
        result = run_runner(RANDOM_RUNNER, self.suite_dir, "12345")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("FAIL: test_fails", result.stderr)
        self.assertIn("AssertionError: random fixture failure propagated", result.stderr)
