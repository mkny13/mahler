"""The desktop gate (D40): parsing, thresholds, windows, CLI launch suppression and
real-process mutual exclusion. `ioreg` and `caffeinate` are never run: the probes
and the display wake are stubbed."""

import fcntl
import io
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, time as dtime
from pathlib import Path
from unittest.mock import Mock, patch

import tests
from mahler import cli, config, desktop

REPO = str(Path(__file__).resolve().parents[1])
MIN = 60 * 10**9


def cfg_with(defaults=None, projects=None):
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "config.toml"
        p.write_text(config.dumps_toml({"defaults": defaults or {}, "projects": projects or {}}))
        return config.load(p)


REAL_PROBE_SESSION = desktop.probe_session
REAL_PASSWORD_FREE = desktop.probe_password_free
_PATCHES = []


def setUpModule():
    # An unlocked console session unless a test says otherwise.
    for name, value in (("probe_session", lambda: False), ("wake_display", lambda: None),
                        ("probe_password_free", lambda: False), ("keep_awake", lambda: None)):
        p = patch.object(desktop, name, value)
        p.start()
        _PATCHES.append(p)


def tearDownModule():
    while _PATCHES:
        _PATCHES.pop().stop()


def console(**user):
    base = {"kCGSSessionOnConsoleKey": True, "kCGSSessionUserIDKey": 501,
            "kCGSessionLoginDoneKey": True}
    return {"IOConsoleLocked": False, "IOConsoleUsers": [{**base, **user}]}


def probe(ns):
    return lambda: ns


def deferring(msg):
    def p():
        raise desktop.Deferred(msg)
    return p


class StateCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = tmp.name
        patcher = patch.object(config, "STATE", self.state)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MAHLER_PROJECT", None)
        auth = patch.object(desktop, "probe_automation", return_value=None, create=True)
        auth.start()
        self.addCleanup(auth.stop)
        launcher = patch.object(desktop, "_launcher_argv", side_effect=lambda argv: list(argv))
        launcher.start()
        self.addCleanup(launcher.stop)

    def run_main(self, argv, **kw):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = desktop.main(argv, **kw)
        return code, out.getvalue(), err.getvalue()


class SessionTests(StateCase):
    """mahler#1172: a locked screen or missing GUI session defers, it never launches."""

    def test_session_reading(self):
        self.assertFalse(desktop.parse_session(console(), 501))
        self.assertFalse(desktop.parse_session(console(CGSSessionScreenIsLocked=False), 501))
        self.assertTrue(desktop.parse_session(console(CGSSessionScreenIsLocked=True), 501))
        self.assertTrue(desktop.parse_session({**console(), "IOConsoleLocked": True}, 501))

    def test_missing_or_unreadable_session_denies(self):
        cases = {
            "nobody": {"IOConsoleUsers": []},
            "off console": console(kCGSSessionOnConsoleKey=False),
            "other user": console(kCGSSessionUserIDKey=502),
            "login pending": console(kCGSessionLoginDoneKey=False),
            "malformed lock": console(CGSSessionScreenIsLocked="Yes"),
            "no console lock key": {k: v for k, v in console().items() if k != "IOConsoleLocked"},
            "malformed console lock": {**console(), "IOConsoleLocked": "No"},
            "malformed root": ["not", "a", "dict"],
            "malformed users": {"IOConsoleUsers": "mike"},
            "ambiguous": {"IOConsoleUsers": console()["IOConsoleUsers"] * 2},
        }
        for label, root in cases.items():
            with self.subTest(label), self.assertRaises(desktop.Deferred):
                desktop.parse_session(root, 501)

    def test_lock_needing_a_password_defers(self):
        with self.assertRaisesRegex(desktop.Deferred, "^locked"):
            desktop.check(15, None, probe=probe(20 * MIN), session=lambda: True,
                          password_free=lambda: False)

    def test_password_free_shield_is_a_sleeping_display(self):
        # 2026-10-20: "Require password" = Never, yet the display-sleep shield
        # reported CGSSessionScreenIsLocked=true; any user activity lifted it.
        reason = desktop.check(15, None, probe=probe(20 * MIN), session=lambda: True,
                               password_free=lambda: True)
        self.assertIn("display asleep", reason)

    def test_password_free_probe_reads_sysadminctl(self):
        run = subprocess.CompletedProcess
        with patch.object(sys, "platform", "darwin"):
            for out, want in (("2026 sysadminctl[1] screenLock is off\n", True),
                              ("screenLock delay is immediate\n", False), ("", False)):
                with self.subTest(out), patch.object(subprocess, "run",
                                                     return_value=run([], 0, "", out)):
                    self.assertIs(REAL_PASSWORD_FREE(), want)
            with patch.object(subprocess, "run", side_effect=OSError("nope")):
                self.assertFalse(REAL_PASSWORD_FREE())
        with patch.object(sys, "platform", "linux"):
            self.assertFalse(REAL_PASSWORD_FREE())

    def test_probe_failures_deny(self):
        real = REAL_PROBE_SESSION
        with patch.object(sys, "platform", "linux"), self.assertRaises(desktop.Deferred):
            real()
        with patch.object(sys, "platform", "darwin"):
            for kw in ({"side_effect": subprocess.TimeoutExpired("ioreg", 5)},
                       {"side_effect": OSError("nope")},
                       {"return_value": subprocess.CompletedProcess([], 1, b"", b"")},
                       {"return_value": subprocess.CompletedProcess([], 0, b"<plist", b"")}):
                with self.subTest(kw), patch.object(subprocess, "run", **kw), \
                        self.assertRaises(desktop.Deferred):
                    real()

    def run_flagged(self, readings, password_free=True):
        """Run with the session probe returning `readings` in turn."""
        flag = os.path.join(self.state, "ran")
        cmd = [sys.executable, "-c", f"open({flag!r}, 'w')"]
        seen, order = iter(readings), []
        clock = Mock(wraps=time)
        clock.sleep.side_effect = lambda s: order.append(f"sleep {s}")
        with patch.object(desktop, "probe_session", lambda: next(seen, readings[-1])), \
                patch.object(desktop, "MONITOR_INTERVAL", 30), \
                patch.object(desktop, "probe_password_free", lambda: password_free), \
                patch.object(desktop, "wake_display", lambda: order.append("wake")), \
                patch.object(desktop, "time", clock):
            code, _, err = self.run_main(["run", "--"] + cmd, cfg=cfg_with(),
                                         probe=probe(20 * MIN))
        return code, err, os.path.exists(flag), order

    def test_locked_with_password_spawns_nothing(self):
        code, err, ran, order = self.run_flagged([True], password_free=False)
        self.assertEqual((code, ran, order), (desktop.EX_DEFERRED, False, []))
        self.assertIn("mahler desktop: GATE-DENIED locked", err)

    def test_sleeping_display_is_woken_then_run(self):
        code, _, ran, order = self.run_flagged([True, False, False])
        self.assertEqual((code, ran), (0, True))
        self.assertEqual(order, ["wake", f"sleep {desktop.WAKE_SETTLE}"])

    def test_shield_that_stays_up_after_wake_spawns_nothing(self):
        code, err, ran, _ = self.run_flagged([True, True])
        self.assertEqual((code, ran), (desktop.EX_DEFERRED, False))
        self.assertIn("stayed locked", err)

    def test_open_screen_still_proves_readiness_after_wake(self):
        code, _, ran, order = self.run_flagged([False])
        self.assertEqual((code, ran, order),
                         (0, True, ["wake", f"sleep {desktop.WAKE_SETTLE}"]))

    def test_child_wait_sleep_is_not_recorded_as_wake_settle(self):
        wait = subprocess.Popen.wait

        def polling_wait(child, timeout=None):
            time.sleep(0.001)
            return wait(child, timeout=timeout)

        with patch.object(subprocess.Popen, "wait", polling_wait):
            code, _, ran, order = self.run_flagged([False])
        self.assertEqual((code, ran, order),
                         (0, True, ["wake", f"sleep {desktop.WAKE_SETTLE}"]))


class Helper:
    """Stands in for the `caffeinate -d` process."""

    def __init__(self):
        self.ended = None

    def poll(self):
        return self.ended

    def terminate(self):
        self.ended = -15

    def wait(self, timeout=None):
        return self.ended


class MonitorTests(StateCase):
    """mahler#2579: the display stays held and watched for the whole command."""

    def setUp(self):
        super().setUp()
        self.helper = Helper()
        self.pids = os.path.join(self.state, "pids")

    def run_watched(self, readings, script="pass", cmd=None):
        """Run a real child while the session probe returns `readings` in turn,
        repeating the last. An exception reading is raised; a callable is called."""
        seen = iter(readings)

        def session():
            value = next(seen, readings[-1])
            while callable(value):
                value = value()
            if isinstance(value, Exception):
                raise value
            return value

        with patch.object(desktop, "probe_session", session), \
                patch.object(desktop, "probe_password_free", lambda: True), \
                patch.object(desktop, "keep_awake", lambda: self.helper), \
                patch.object(desktop, "WAKE_SETTLE", 0), \
                patch.object(desktop, "MONITOR_INTERVAL", 0.05):
            return self.run_main(
                ["run", "--"] + (cmd or [sys.executable, "-c", script]),
                cfg=cfg_with(), probe=probe(20 * MIN))

    def sleeper(self):
        """A child with a child of its own, both recording their PIDs."""
        return ("import os, subprocess, sys, time\n"
                "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"open({self.pids!r}, 'w').write(f'{{os.getpid()}} {{g.pid}}')\n"
                "time.sleep(60)\n")

    def once_started(self, value):
        return lambda: value if os.path.exists(self.pids) and Path(self.pids).read_text() else False

    def assert_released(self):
        self.assertIsNotNone(self.helper.ended)
        fd = desktop._open_lock()
        self.assertIsNotNone(fd)
        os.close(fd)

    def assert_workload_gone(self):
        for pid in map(int, Path(self.pids).read_text().split()):
            for _ in range(100):
                state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                                       capture_output=True, text=True).stdout.strip()
                if not state or state.startswith("Z"):
                    break
                time.sleep(0.05)
            else:
                self.fail(f"PID {pid} still running")

    def assert_runtime_deferral(self, reading, reason):
        code, _, err = self.run_watched([False, self.once_started(reading)], self.sleeper())
        self.assertEqual(code, desktop.EX_DEFERRED)
        self.assertIn(f"GATE-DENIED phase=running {reason}", err)
        self.assert_workload_gone()
        self.assert_released()

    def test_shield_returning_mid_command_stops_the_workload(self):
        # Initially shielded, lifts on wake, then returns.
        code, _, err = self.run_watched([True, False, self.once_started(True)], self.sleeper())
        self.assertEqual(code, desktop.EX_DEFERRED)
        self.assertIn("GATE-DENIED phase=running locked", err)
        self.assert_workload_gone()
        self.assert_released()

    def test_initially_open_then_locks(self):
        self.assert_runtime_deferral(True, "locked")

    def test_lost_or_unknown_session_stops_the_workload(self):
        self.assert_runtime_deferral(desktop.Deferred("session unknown: ioreg exited 1"),
                                     "session unknown")

    def test_lost_assertion_stops_the_workload(self):
        def lose():
            self.helper.ended = 1
            return False
        self.assert_runtime_deferral(lose, "display")

    def test_workload_ignoring_sigterm_is_killed(self):
        script = ("import os, signal, time\n"
                  "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                  f"open({self.pids!r}, 'w').write(str(os.getpid()))\n"
                  "time.sleep(60)\n")
        with patch.object(desktop, "STOP_GRACE", 0.2):
            code, _, _ = self.run_watched([False, self.once_started(True)], script)
        self.assertEqual(code, desktop.EX_DEFERRED)
        self.assert_workload_gone()

    def test_shield_that_stays_up_releases_the_assertion(self):
        code, _, err = self.run_watched([True])
        self.assertEqual(code, desktop.EX_DEFERRED)
        self.assertIn("stayed locked", err)
        self.assertNotIn("phase=running", err)
        self.assert_released()

    def test_lock_between_last_poll_and_exit_is_caught(self):
        with patch.object(desktop.subprocess.Popen, "wait", autospec=True,
                          side_effect=lambda child, timeout=None: os.waitpid(child.pid, 0)
                          and setattr(child, "returncode", 0) or 0):
            code, _, err = self.run_watched([False, False, True])
        self.assertEqual(code, desktop.EX_DEFERRED)
        self.assertIn("phase=running", err)

    def test_normal_endings_keep_their_status_and_release(self):
        for label, kw, want in (("success", {}, 0),
                                ("own 75", {"script": "raise SystemExit(75)"}, 75),
                                ("launch error", {"cmd": ["/nonexistent/x"]}, 127)):
            with self.subTest(label):
                self.helper = Helper()
                code, _, err = self.run_watched([False], **kw)
                self.assertEqual(code, want)
                self.assertNotIn(desktop.DENIED_MARKER, err)
                self.assert_released()

    def test_signal_before_launch_releases_the_assertion(self):
        with self.assertRaises(SystemExit) as raised:
            self.run_watched([False, lambda: signal.raise_signal(signal.SIGTERM)])
        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)
        self.assert_released()


class ParseTests(unittest.TestCase):
    def test_parses_nonnegative_integer(self):
        text = '  | |   "HIDIdleTime" = 123456789\n'
        self.assertEqual(desktop.parse_idle_ns(text), 123456789)
        self.assertEqual(desktop.parse_idle_ns('"HIDIdleTime" = 0'), 0)
        self.assertEqual(desktop.parse_idle_ns('"HIDIdleTime" = 5\n"HIDIdleTime" = 5'), 5)

    def test_bad_readings_deny(self):
        for text in ("", "nothing here", '"HIDIdleTime" = -5', '"HIDIdleTime" = abc',
                     '"HIDIdleTime" = 1.5', '"HIDIdleTime" = 1\n"HIDIdleTime" = 2'):
            with self.subTest(text=text), self.assertRaises(desktop.Deferred) as cm:
                desktop.parse_idle_ns(text)
            self.assertNotIn("\n", str(cm.exception))

    def test_probe_failures_deny(self):
        with patch.object(desktop.sys, "platform", "linux"), self.assertRaises(desktop.Deferred):
            desktop.probe_idle_ns()
        with patch.object(desktop.sys, "platform", "darwin"):
            for effect in (subprocess.TimeoutExpired("ioreg", 5), FileNotFoundError("x")):
                with patch.object(desktop.subprocess, "run", side_effect=effect), \
                        self.assertRaises(desktop.Deferred):
                    desktop.probe_idle_ns()
            bad = subprocess.CompletedProcess([], 1, "", "")
            with patch.object(desktop.subprocess, "run", return_value=bad), \
                    self.assertRaises(desktop.Deferred):
                desktop.probe_idle_ns()


class CheckTests(unittest.TestCase):
    def test_threshold_boundary(self):
        self.assertIn("free", desktop.check(15, None, probe=probe(15 * MIN)))
        with self.assertRaises(desktop.Deferred) as cm:
            desktop.check(15, None, probe=probe(15 * MIN - 1))
        self.assertEqual(str(cm.exception), "in use: idle 15.0m < 15m")
        with self.assertRaises(desktop.Deferred) as cm:
            desktop.check(15, None, probe=probe(12 * 10**9))
        self.assertEqual(str(cm.exception), "in use: idle 12s < 15m")
        self.assertIn("free", desktop.check(0.5, None, probe=probe(30 * 10**9)))

    def test_ordinary_daytime_ignores_window(self):
        noon = lambda: datetime(2026, 1, 1, 12, 0)
        w = config.parse_gui_window("00:00-06:00")
        self.assertIn("free", desktop.check(15, w, probe=probe(20 * MIN), now=noon))

    def test_scheduled_window_edges(self):
        def at(h, m):
            return lambda: datetime(2026, 1, 1, h, m)
        w = config.parse_gui_window("00:00-06:00")
        ok = probe(20 * MIN)
        for t, allowed in (((0, 0), True), ((5, 59), True), ((6, 0), False), ((23, 59), False)):
            with self.subTest(t=t):
                if allowed:
                    desktop.check(15, w, True, ok, at(*t))
                else:
                    with self.assertRaises(desktop.Deferred):
                        desktop.check(15, w, True, ok, at(*t))

    def test_cross_midnight_and_empty_window(self):
        w = config.parse_gui_window("22:00-02:00")
        ok = probe(20 * MIN)
        # 2026-01-01 was Thursday
        for t, allowed in (((22, 0), True), ((1, 59), True), ((2, 0), False), ((21, 59), False)):
            with self.subTest(t=t):
                self.assertEqual(desktop.in_window(w, datetime(2026, 1, 1, *t)), allowed)
        noon = lambda: datetime(2026, 1, 1, 12, 0)
        self.assertIn("free", desktop.check(15, None, True, ok, noon))

    def test_cross_midnight_with_weekday_filter_judged_by_start_day(self):
        # Fri 22:00-02:00 window
        w = config.parse_gui_window("Fri 22:00-02:00")
        # 2026-01-02 was Friday (weekday 4), 2026-01-03 was Saturday (weekday 5)
        # Friday 22:00 -> in window (started Friday)
        self.assertTrue(desktop.in_window(w, datetime(2026, 1, 2, 22, 0)))
        # Friday 23:59 -> in window (started Friday)
        self.assertTrue(desktop.in_window(w, datetime(2026, 1, 2, 23, 59)))
        # Saturday 00:00 -> in window (range started Friday)
        self.assertTrue(desktop.in_window(w, datetime(2026, 1, 3, 0, 0)))
        # Saturday 01:59 -> in window (range started Friday)
        self.assertTrue(desktop.in_window(w, datetime(2026, 1, 3, 1, 59)))
        # Saturday 02:00 -> out of window (past end)
        self.assertFalse(desktop.in_window(w, datetime(2026, 1, 3, 2, 0)))
        # Saturday 22:00 -> out of window (would start Saturday, not Friday)
        self.assertFalse(desktop.in_window(w, datetime(2026, 1, 3, 22, 0)))
        # Sunday 01:00 -> out of window (would start Saturday, not Friday)
        self.assertFalse(desktop.in_window(w, datetime(2026, 1, 4, 1, 0)))
        # Friday 01:00 -> out of window (would start Thursday, not Friday)
        self.assertFalse(desktop.in_window(w, datetime(2026, 1, 2, 1, 0)))

        # Mon-Fri 22:00-02:00
        w_mf = config.parse_gui_window("Mon-Fri 22:00-02:00")
        # Friday 22:00 -> in window
        self.assertTrue(desktop.in_window(w_mf, datetime(2026, 1, 2, 22, 0)))
        # Saturday 01:00 -> in window (started Friday)
        self.assertTrue(desktop.in_window(w_mf, datetime(2026, 1, 3, 1, 0)))
        # Saturday 22:00 -> out (starts Saturday)
        self.assertFalse(desktop.in_window(w_mf, datetime(2026, 1, 3, 22, 0)))
        # Sunday 01:00 -> out (started Saturday)
        self.assertFalse(desktop.in_window(w_mf, datetime(2026, 1, 4, 1, 0)))
        # Sunday 22:00 -> out (starts Sunday)
        self.assertFalse(desktop.in_window(w_mf, datetime(2026, 1, 4, 22, 0)))
        # Monday 01:00 -> out (started Sunday)
        self.assertFalse(desktop.in_window(w_mf, datetime(2026, 1, 5, 1, 0)))
        # Monday 22:00 -> in window (starts Monday)
        self.assertTrue(desktop.in_window(w_mf, datetime(2026, 1, 5, 22, 0)))

    def test_multi_window_any_match_and_deferred_message(self):
        w = config.parse_gui_window("00:00-06:00, Mon-Fri 11:30-13:30")
        ok = probe(20 * MIN)
        # 2026-01-06 was Tuesday
        # Tuesday 03:00 -> in window (matches 00:00-06:00)
        self.assertIn("free", desktop.check(15, w, True, ok, lambda: datetime(2026, 1, 6, 3, 0)))
        # Tuesday 12:00 -> in window (matches Mon-Fri 11:30-13:30)
        self.assertIn("free", desktop.check(15, w, True, ok, lambda: datetime(2026, 1, 6, 12, 0)))
        # Saturday 03:00 (2026-01-10) -> in window (matches 00:00-06:00)
        self.assertIn("free", desktop.check(15, w, True, ok, lambda: datetime(2026, 1, 10, 3, 0)))
        # Saturday 12:00 -> outside (Mon-Fri 11:30-13:30 does not match Saturday)
        with self.assertRaises(desktop.Deferred) as cm:
            desktop.check(15, w, True, ok, lambda: datetime(2026, 1, 10, 12, 0))
        self.assertEqual(str(cm.exception),
                         "outside preferred windows 00:00-06:00, Mon-Fri 11:30-13:30 (now Sat 12:00)")
        # Tuesday 09:12 -> outside both
        with self.assertRaises(desktop.Deferred) as cm:
            desktop.check(15, w, True, ok, lambda: datetime(2026, 1, 6, 9, 12))
        self.assertEqual(str(cm.exception),
                         "outside preferred windows 00:00-06:00, Mon-Fri 11:30-13:30 (now Tue 09:12)")

    def test_window_checked_before_probe(self):
        calls = []
        w = config.parse_gui_window("00:00-06:00")
        with self.assertRaises(desktop.Deferred):
            desktop.check(15, w, True, lambda: calls.append(1) or 10**18,
                          lambda: datetime(2026, 1, 1, 12, 0))
        self.assertEqual(calls, [])


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.cfg = cfg_with({"gui_idle_minutes": 20},
                            {"app": {"gui_idle_minutes": 5, "gui_window": "01:00-02:00"}})
        patcher = patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("MAHLER_PROJECT", None)

    def test_resolution_order(self):
        self.assertEqual(desktop.settings(self.cfg)[0], 20)
        self.assertEqual(desktop.settings(self.cfg, "app")[0], 5)
        os.environ["MAHLER_PROJECT"] = "app"
        self.assertEqual(desktop.settings(self.cfg)[0], 5)
        self.assertEqual(desktop.settings(self.cfg, "app")[1],
                         ((None, dtime(1, 0), dtime(2, 0)),))

    def test_project_flag_beats_env(self):
        cfg = cfg_with({}, {"a": {"gui_idle_minutes": 1}, "b": {"gui_idle_minutes": 2}})
        os.environ["MAHLER_PROJECT"] = "a"
        self.assertEqual(desktop.settings(cfg, "b")[0], 2)

    def test_unknown_project_fails(self):
        with self.assertRaises(ValueError):
            desktop.settings(self.cfg, "nope")
        os.environ["MAHLER_PROJECT"] = "nope"
        with self.assertRaises(ValueError):
            desktop.settings(self.cfg)

    def test_defaults(self):
        cfg = cfg_with()
        self.assertEqual(desktop.settings(cfg),
                         (15, ((None, dtime(0, 0), dtime(6, 0)),
                               (frozenset({0, 1, 2, 3, 4}), dtime(11, 30), dtime(13, 30)))))


class CliTests(StateCase):
    def test_automation_denial_suppresses_requested_child(self):
        marker, cmd = self.spawn_marker()
        with patch.object(desktop, "probe_automation",
                          side_effect=desktop.Deferred("automation-system-events: denied")) as auth:
            code, _, err = self.run_main(["run", "--"] + cmd, cfg=cfg_with(),
                                         probe=probe(20 * MIN))
        self.assertEqual(code, desktop.EX_DEFERRED)
        self.assertIn("GATE-DENIED automation-system-events", err)
        self.assertFalse(os.path.exists(marker))
        auth.assert_called_once()

    def test_advisory_check(self):
        code, out, _ = self.run_main([], cfg=cfg_with(), probe=probe(20 * MIN))
        self.assertEqual(code, 0)
        self.assertIn("free", out)

    def test_advisory_reserves_nothing(self):
        self.run_main([], cfg=cfg_with(), probe=probe(20 * MIN))
        fd = desktop._open_lock()
        self.assertIsNotNone(fd)
        os.close(fd)

    def spawn_marker(self):
        marker = os.path.join(self.state, "ran")
        return marker, [sys.executable, "-c", f"open({marker!r}, 'w').close()"]

    def test_denials_spawn_nothing(self):
        cases = {
            "idle": probe(MIN),
            "missing": deferring("idle unknown: no HIDIdleTime reading"),
            "negative": lambda: desktop.parse_idle_ns('"HIDIdleTime" = -1'),
            "malformed": lambda: desktop.parse_idle_ns('"HIDIdleTime" = x'),
            "timeout": deferring("idle unknown: ioreg timed out after 5s"),
            "unsupported": deferring("unsupported host"),
        }
        for name, p in cases.items():
            marker, cmd = self.spawn_marker()
            with self.subTest(name):
                code, _, err = self.run_main(["run", "--"] + cmd, cfg=cfg_with(), probe=p)
                self.assertEqual(code, 75)
                self.assertEqual(len(err.strip().splitlines()), 1)
                self.assertFalse(os.path.exists(marker))

    def test_outside_scheduled_window_spawns_nothing(self):
        marker, cmd = self.spawn_marker()
        code, _, err = self.run_main(["run", "--scheduled", "--"] + cmd, cfg=cfg_with(),
                                     probe=probe(20 * MIN),
                                     now=lambda: datetime(2026, 1, 1, 9, 0))
        self.assertEqual(code, 75)
        self.assertIn("preferred window", err)
        self.assertFalse(os.path.exists(marker))

    def test_invalid_invocation_and_config(self):
        marker, cmd = self.spawn_marker()
        for argv in (["run"], ["run", "--project", "nope", "--"] + cmd, ["--"] + cmd,
                     ["bogus"]):
            with self.subTest(argv=argv):
                code, _, _ = self.run_main(argv, cfg=cfg_with(), probe=probe(20 * MIN))
                self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(marker))
        with patch.object(config, "CONFIG_PATH", os.path.join(self.state, "c.toml")):
            Path(self.state, "c.toml").write_text("[defaults]\ngui_idle_minutes = 0\n")
            with patch.object(config, "load", side_effect=ValueError("bad")), \
                    redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["desktop", "run", "--"] + cmd), 2)
        self.assertFalse(os.path.exists(marker))

    def test_held_lock_spawns_nothing(self):
        fd = desktop._open_lock()
        self.addCleanup(os.close, fd)
        marker, cmd = self.spawn_marker()
        code, _, err = self.run_main(["run", "--"] + cmd, cfg=cfg_with(), probe=probe(20 * MIN))
        self.assertEqual(code, 75)
        self.assertIn("lock", err)
        self.assertFalse(os.path.exists(marker))
        code, _, _ = self.run_main([], cfg=cfg_with(), probe=probe(20 * MIN))
        self.assertEqual(code, 75)

    def test_args_status_and_single_probe(self):
        calls = []
        out_file = os.path.join(self.state, "argv")
        script = ("import sys; open(sys.argv[1], 'w').write(repr(sys.argv[2:])); "
                  "sys.exit(7)")
        code, _, err = self.run_main(
            ["run", "--", sys.executable, "-c", script, out_file, "a b", "--flag", "-x"],
            cfg=cfg_with(), probe=lambda: calls.append(1) or 20 * MIN)
        self.assertEqual(code, 7)
        self.assertEqual(calls, [1])
        self.assertEqual(Path(out_file).read_text(), repr(["a b", "--flag", "-x"]))
        self.assertIn("command ran and exited 7", err)

    def test_lock_released_after_exit_failure_and_spawn_error(self):
        ok = probe(20 * MIN)
        for cmd, expect in (([sys.executable, "-c", "pass"], 0),
                            ([sys.executable, "-c", "raise SystemExit(3)"], 3),
                            (["/nonexistent/definitely-missing"], 127)):
            with self.subTest(cmd=cmd[-1]):
                code, _, _ = self.run_main(["run", "--"] + cmd, cfg=cfg_with(), probe=ok)
                self.assertEqual(code, expect)
                fd = desktop._open_lock()
                self.assertIsNotNone(fd)
                os.close(fd)

    def test_project_identity_via_env(self):
        cfg = cfg_with({}, {"a": {"gui_idle_minutes": 1}})
        os.environ["MAHLER_PROJECT"] = "a"
        code, _, _ = self.run_main([], cfg=cfg, probe=probe(2 * MIN))
        self.assertEqual(code, 0)


class AutomationTests(unittest.TestCase):
    """Real disposable processes stand in for both named wrapper and osascript."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "wrapper.log"
        self.pids = self.root / "pids"
        wrapper = self.bin / "mahler-run"
        wrapper.write_text(f"#!{sys.executable}\n"
                           "import os, sys\n"
                           "with open(os.environ['WRAPPER_LOG'], 'a') as f:\n"
                           "    f.write(repr(sys.argv[1:]) + '\\n')\n"
                           "os.execv(sys.argv[2], sys.argv[2:])\n")
        wrapper.chmod(0o755)
        self.script = self.root / "osascript"
        self.script.write_text(f"#!{sys.executable}\n"
                               "import os, signal, subprocess, sys, time\n"
                               "mode = os.environ.get('PROBE_MODE', 'ok')\n"
                               "if mode in ('timeout', 'interrupt'):\n"
                               "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                               "    child = subprocess.Popen([sys.executable, '-c', "
                               "'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])\n"
                               "    with open(os.environ['PROBE_PIDS'], 'w') as f:\n"
                               "        f.write(f'{os.getpid()} {child.pid}')\n"
                               "    print('started', flush=True)\n"
                               "    time.sleep(60)\n"
                               "if mode == 'denied': sys.exit(1)\n"
                               "if mode == 'large': print('x' * 8192)\n"
                               "elif mode == 'bad': print('unexpected')\n"
                               "else: print('mahler-automation-ok')\n")
        self.script.chmod(0o755)
        for obj, name, value in ((config, "STATE", str(self.root)),
                                 (sys, "platform", "darwin")):
            p = patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)
        env = patch.dict(os.environ, {"PATH": str(self.root) + os.pathsep + os.environ["PATH"],
                                     "WRAPPER_LOG": str(self.log), "PROBE_PIDS": str(self.pids)},
                         clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MAHLER_RUN_ID", None)

    def test_probe_and_requested_command_use_named_wrapper(self):
        marker = self.root / "ran"
        cmd = [sys.executable, "-c", "import pathlib,sys; pathlib.Path(sys.argv[1]).touch()",
               str(marker), "an argument"]
        with patch.object(desktop, "_check"), patch.object(desktop, "probe_session", return_value=False), \
                patch.object(desktop, "keep_awake", return_value=None), \
                patch.object(desktop, "wake_display"), patch.object(desktop, "WAKE_SETTLE", 0), \
                patch.object(desktop, "_session_lost", return_value=None):
            self.assertEqual(desktop.run_command(cmd, 15, None), 0)
        self.assertTrue(marker.exists())
        import ast
        invocations = [ast.literal_eval(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(len(invocations), 2)
        self.assertEqual(invocations[0][0:2], ["--", str(self.script)])
        self.assertEqual(invocations[1], ["--", *cmd])

    def test_failures_deny(self):
        for mode in ("denied", "bad", "large"):
            with self.subTest(mode), patch.dict(os.environ, {"PROBE_MODE": mode}), \
                    self.assertRaisesRegex(desktop.Deferred, "automation-system-events"):
                desktop.probe_automation()
        with patch.object(desktop.shutil, "which", return_value=None), \
                self.assertRaisesRegex(desktop.Deferred, "osascript missing"):
            desktop.probe_automation()
        with patch.object(desktop.runner, "under_launcher", side_effect=lambda _, argv: argv), \
                self.assertRaisesRegex(desktop.Deferred, "wrapper missing"):
            desktop.probe_automation()
        with patch.object(desktop.subprocess, "Popen", side_effect=OSError("cannot spawn")), \
                self.assertRaisesRegex(desktop.Deferred, "probe failed"):
            desktop.probe_automation()
        with patch.object(sys, "platform", "linux"), \
                patch.object(desktop.subprocess, "Popen") as popen, \
                self.assertRaisesRegex(desktop.Deferred, "unsupported host"):
            desktop.probe_automation()
        popen.assert_not_called()

    def test_failed_probe_never_starts_requested_command(self):
        for mode in ("denied", "bad", "large", "timeout", "missing-script",
                     "missing-wrapper", "spawn-failure"):
            marker = self.root / ("ran-" + mode)
            err = io.StringIO()
            with self.subTest(mode), ExitStack() as stack:
                stack.enter_context(patch.dict(os.environ, {"PROBE_MODE": mode}))
                stack.enter_context(patch.object(desktop, "_check"))
                stack.enter_context(patch.object(desktop, "probe_session", return_value=False))
                stack.enter_context(patch.object(desktop, "keep_awake", return_value=None))
                stack.enter_context(patch.object(desktop, "wake_display"))
                stack.enter_context(patch.object(desktop, "WAKE_SETTLE", 0))
                stack.enter_context(patch.object(desktop, "AUTOMATION_TIMEOUT", 0.5))
                stack.enter_context(patch.object(desktop, "AUTOMATION_STOP_GRACE", 0.1))
                stack.enter_context(redirect_stderr(err))
                if mode == "missing-script":
                    stack.enter_context(patch.object(desktop.shutil, "which", return_value=None))
                elif mode == "missing-wrapper":
                    stack.enter_context(patch.object(desktop.runner, "under_launcher",
                                                     side_effect=lambda _, argv: argv))
                elif mode == "spawn-failure":
                    stack.enter_context(patch.object(desktop.subprocess, "Popen",
                                                     side_effect=OSError("cannot spawn")))
                code = desktop.main(["run", "--", sys.executable, "-c",
                                     f"open({str(marker)!r}, 'w').close()"], cfg=cfg_with())
                self.assertEqual(code, desktop.EX_DEFERRED)
                self.assertIn("GATE-DENIED automation-system-events", err.getvalue())
                self.assertFalse(marker.exists())

    def assert_probe_gone(self):
        for pid in map(int, self.pids.read_text().split()):
            for _ in range(100):
                result = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                                        capture_output=True, text=True)
                if not result.stdout.strip() or result.stdout.strip().startswith("Z"):
                    break
                time.sleep(0.02)
            else:
                self.fail(f"probe process {pid} survived")

    def test_timeout_and_interruption_kill_probe_group(self):
        for mode in ("timeout", "interrupt"):
            with self.subTest(mode), patch.dict(os.environ, {"PROBE_MODE": mode}), \
                    patch.object(desktop, "AUTOMATION_TIMEOUT", 1), \
                    patch.object(desktop, "AUTOMATION_STOP_GRACE", 0.1):
                self.pids.unlink(missing_ok=True)
                if mode == "interrupt":
                    real_read = os.read
                    def interrupt_read(fd, size):
                        if self.pids.exists():
                            raise KeyboardInterrupt
                        return real_read(fd, size)
                    with patch.object(desktop.os, "read", side_effect=interrupt_read), \
                            self.assertRaises(KeyboardInterrupt):
                        desktop.probe_automation()
                else:
                    with self.assertRaisesRegex(desktop.Deferred, "timed out"):
                        desktop.probe_automation()
                self.assert_probe_gone()


WRAPPER = """
import sys
from mahler import desktop
desktop.probe_idle_ns = lambda: 10**18
desktop.probe_session = lambda: False
desktop.wake_display = lambda: None
desktop.keep_awake = lambda: None
desktop.WAKE_SETTLE = 0
desktop.probe_password_free = lambda: False
desktop.probe_automation = lambda: None
desktop._launcher_argv = lambda argv: list(argv)
sys.exit(desktop.main(sys.argv[1:]))
"""


class ProcessTests(unittest.TestCase):
    """Real OS processes sharing one state directory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = tmp.name
        self.env = {**os.environ, "MAHLER_HOME": self.state, "PYTHONPATH": REPO}
        self.env.pop("MAHLER_PROJECT", None)
        Path(self.state, "config.toml").write_text(
            "[projects.a]\nenabled = false\n[projects.b]\nenabled = false\n")

    def wrapper(self, project, *cmd, pipes=True):
        # A killed wrapper's child keeps inherited pipes open, so communicate()
        # would wait for the child; pass pipes=False when that matters.
        io_ = subprocess.PIPE if pipes else subprocess.DEVNULL
        return subprocess.Popen([sys.executable, "-c", WRAPPER, "run", "--project", project,
                                 "--", *cmd], env=self.env, stdout=io_, stderr=io_, text=True)

    def child_script(self, name, seconds, release=None):
        """A child that runs for `seconds`, or until `release` exists."""
        start = os.path.join(self.state, name + ".start")
        code = (f"import os, time; open({start!r}, 'w').write(str(os.getpid()))\n"
                f"end = time.monotonic() + {seconds}\n"
                f"while time.monotonic() < end and not os.path.exists({release or ''!r}):\n"
                f"    time.sleep(0.05)")
        return start, [sys.executable, "-c", code]

    def wait_for(self, path, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            if os.path.exists(path) and Path(path).read_text().strip():
                return int(Path(path).read_text())
            time.sleep(0.05)
        self.fail(f"{path} never appeared")

    def test_second_wrapper_defers_while_first_runs(self):
        release = os.path.join(self.state, "first.release")
        start, cmd = self.child_script("first", 20, release)  # 20 s is a safety limit
        first = self.wrapper("a", *cmd)
        self.addCleanup(first.kill)
        self.wait_for(start)
        marker = os.path.join(self.state, "second.ran")
        second = self.wrapper("b", sys.executable, "-c", f"open({marker!r}, 'w').close()")
        _, err = second.communicate(timeout=20)
        self.assertEqual(second.returncode, 75)
        self.assertIn("lock", err)
        self.assertFalse(os.path.exists(marker))
        self.assertIsNone(first.poll(), "the first wrapper should still hold the desktop")
        Path(release).touch()
        first.communicate(timeout=20)
        self.assertEqual(first.returncode, 0)
        third = self.wrapper("b", sys.executable, "-c", "pass")
        third.communicate(timeout=20)
        self.assertEqual(third.returncode, 0)

    def test_grandchild_daemon_does_not_hold_lock(self):
        """A daemon the GUI command leaves running (adb fork-server) must not keep
        the desktop lock after the wrapper returns."""
        pidfile = os.path.join(self.state, "daemon.pid")
        spawn = (f"import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', "
                 f"'import time; time.sleep(60)'], start_new_session=True); "
                 f"open({pidfile!r}, 'w').write(str(p.pid))")
        first = self.wrapper("a", sys.executable, "-c", spawn, pipes=False)
        self.addCleanup(first.kill)
        self.assertEqual(first.wait(timeout=20), 0)
        daemon = self.wait_for(pidfile)
        self.addCleanup(lambda: subprocess.run(["kill", str(daemon)], capture_output=True))
        os.kill(daemon, 0)  # still alive
        second = self.wrapper("b", sys.executable, "-c", "pass")
        second.communicate(timeout=20)
        self.assertEqual(second.returncode, 0)

    def hold_lock_externally(self):
        """A non-wrapper process holding desktop.lock, as a leaked daemon would."""
        lock = os.path.join(self.state, desktop.LOCK_NAME)
        code = (f"import fcntl, os, time; fd = os.open({lock!r}, os.O_RDWR | os.O_CREAT); "
                f"fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); time.sleep(60)")
        holder = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)  # cleanups run last-in first-out
        self.assertEqual(holder.stdout.readline().strip(), "held")
        return holder

    def test_non_wrapper_holder_reports_pid_and_cmd(self):
        holder = self.hold_lock_externally()
        with patch.object(config, "STATE", self.state), \
                patch.object(desktop.notify, "send", return_value=True):
            pid, cmd = desktop._who_holds_lock()
            self.assertEqual(pid, holder.pid)
            self.assertTrue(cmd)
            with self.assertRaises(desktop.Deferred) as ctx:
                desktop.run_check(1, None, cfg={})
        self.assertIn(str(holder.pid), str(ctx.exception))

    def test_proc_fallback_when_lsof_missing(self):
        lock = os.path.join(self.state, desktop.LOCK_NAME)
        Path(lock).write_text("999\n")
        proc_root = os.path.join(self.state, "proc")
        fd_dir = os.path.join(proc_root, "4242", "fd")
        os.makedirs(fd_dir)
        os.symlink(lock, os.path.join(fd_dir, "3"))
        Path(proc_root, "4242", "comm").write_text("adb\n")
        orig_proc = desktop._lock_holders_proc
        with patch.object(config, "STATE", self.state), \
                patch.object(desktop.shutil, "which", return_value=None), \
                patch.object(desktop.os.path, "exists", return_value=False), \
                patch.object(desktop, "_lock_holders_proc",
                             side_effect=lambda p: orig_proc(p, proc_root=proc_root)):
            self.assertEqual(desktop._who_holds_lock(), (4242, "adb"))

    def test_lock_alert_sent_once_per_holder_and_cleared_on_release(self):
        holder = self.hold_lock_externally()
        with patch.object(config, "STATE", self.state), \
                patch.object(desktop.notify, "send", return_value=True) as send:
            for _ in range(3):
                with self.assertRaises(desktop.Deferred):
                    desktop.run_check(1, None, cfg={})
            self.assertEqual(send.call_count, 1)
            holder.kill()
            holder.wait()
            fd = desktop._open_lock()
            self.assertIsNotNone(fd)
            os.close(fd)
            desktop._clear_lock_alert_markers()
            self.assertEqual([f for f in os.listdir(self.state)
                              if f.startswith("desktop.lock.alert.")], [])

    # mahler#2057: an orphaned allow-listed GUI daemon is released, others escalate.
    def ledger(self):
        from mahler.ledger import Ledger
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        return led

    def reclaim_events(self, led):
        return [dict(r) for r in led.q("SELECT kind, detail FROM events "
                                       "WHERE kind='desktop_lock_reclaimed'")]

    def test_orphaned_emulator_holder_is_sigtermed_and_lock_reclaimed(self):
        holder = self.hold_lock_externally()
        led = self.ledger()
        with patch.object(config, "STATE", self.state), \
                patch.object(desktop, "_proc_info", return_value=(1, "/sdk/emulator/emulator")), \
                patch.object(desktop, "check", return_value="free"), \
                patch.object(desktop.notify, "send", return_value=True) as send:
            self.assertEqual(desktop.run_check(1, None, cfg={}, led=led), "free")
        self.assertEqual(holder.wait(timeout=10), -signal.SIGTERM)
        send.assert_not_called()
        events = self.reclaim_events(led)
        self.assertEqual(len(events), 1)
        self.assertIn('"how": "SIGTERM"', events[0]["detail"])
        self.assertIn(str(holder.pid), events[0]["detail"])

    def test_orphaned_adb_holder_is_released_with_kill_server(self):
        holder = self.hold_lock_externally()
        led = self.ledger()
        real_run = subprocess.run
        calls = []

        def fake_run(argv, *a, **kw):
            if argv[1:] == ["kill-server"]:
                calls.append(argv)
                holder.kill()
                holder.wait()
                return subprocess.CompletedProcess(argv, 0)
            return real_run(argv, *a, **kw)
        with patch.object(config, "STATE", self.state), \
                patch.object(desktop, "_proc_info", return_value=(1, "/sdk/platform-tools/adb")), \
                patch.object(desktop.subprocess, "run", side_effect=fake_run), \
                patch.object(desktop, "check", return_value="free"), \
                patch.object(desktop.notify, "send", return_value=True):
            self.assertEqual(desktop.run_check(1, None, cfg={}, led=led), "free")
        self.assertEqual(calls, [["/sdk/platform-tools/adb", "kill-server"]])
        self.assertIn('"how": "adb kill-server"', self.reclaim_events(led)[0]["detail"])

    def test_non_orphan_or_unlisted_holder_is_never_killed(self):
        holder = self.hold_lock_externally()
        led = self.ledger()
        for info in ((4321, "/sdk/platform-tools/adb"), (1, "/usr/bin/python3"), (None, None)):
            with patch.object(config, "STATE", self.state), \
                    patch.object(desktop, "_proc_info", return_value=info), \
                    patch.object(desktop.os, "kill") as kill, \
                    patch.object(desktop.notify, "send", return_value=True):
                with self.assertRaises(desktop.Deferred):
                    desktop.run_check(1, None, cfg={}, led=led)
                kill.assert_not_called()
        self.assertIsNone(holder.poll())
        self.assertEqual(self.reclaim_events(led), [])

    def test_stray_holder_escalates_after_threshold_with_one_line_fix(self):
        holder = self.hold_lock_externally()
        with patch.object(config, "STATE", self.state), \
                patch.object(desktop, "_proc_info", return_value=(1, "/usr/bin/python3")), \
                patch.object(desktop.notify, "send", return_value=True):
            with self.assertRaises(desktop.Deferred):
                desktop.run_check(1, None, cfg={})
            now = datetime.now().astimezone()
            self.assertIsNone(desktop.stray_lock_escalation(now))
            later = datetime.fromtimestamp(time.time() + 3 * 3600).astimezone()
            esc = desktop.stray_lock_escalation(later)
            self.assertEqual((esc["pid"], esc["fix"]), (holder.pid, f"kill {holder.pid}"))
            self.assertGreaterEqual(esc["hours"], 2.9)
            holder.kill()
            holder.wait()
            self.assertIsNone(desktop.stray_lock_escalation(later))  # holder gone

    def test_stray_escalation_ignores_aged_marker_when_lock_released(self):
        lock = Path(self.state, desktop.LOCK_NAME)
        code = (f"import fcntl, os, sys, time; fd = os.open({str(lock)!r}, os.O_RDWR | os.O_CREAT); "
                "fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); "
                "sys.stdin.readline(); fcntl.flock(fd, fcntl.LOCK_UN); "
                "print('released', flush=True); time.sleep(60)")
        holder = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdin.close)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        marker = Path(self.state, "desktop.lock.alert.released")
        marker.write_text(f"{holder.pid} python\n")
        old = time.time() - 5 * 3600
        os.utime(marker, (old, old))
        later = datetime.now().astimezone()
        with patch.object(config, "STATE", self.state):
            with patch.object(desktop.fcntl, "flock", side_effect=AssertionError("must not lock")):
                self.assertEqual(desktop.stray_lock_escalation(later)["pid"], holder.pid)
            holder.stdin.write("release\n")
            holder.stdin.flush()
            self.assertEqual(holder.stdout.readline().strip(), "released")
            self.assertIsNone(holder.poll())
            with lock.open("r") as probe:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(probe, fcntl.LOCK_UN)
            with patch.object(desktop.fcntl, "flock", side_effect=AssertionError("must not lock")):
                self.assertIsNone(desktop.stray_lock_escalation(later))
            self.assertTrue(marker.exists())

    def test_stray_escalation_requires_identified_holder(self):
        pid = 4242
        Path(self.state, desktop.LOCK_NAME).write_text("")
        marker = Path(self.state, "desktop.lock.alert.test")
        marker.write_text(f"{pid} python\n")
        old = time.time() - 5 * 3600
        os.utime(marker, (old, old))
        cases = (
            ("different holder", [(1234, "other")], None, False),
            ("no holders", [], None, False),
            ("identified holder", [(pid, "python"), (1234, "other")], None, True),
            ("proc fallback", None, [(pid, "python")], True),
            ("lookup unavailable", None, None, False),
        )
        with patch.object(config, "STATE", self.state), \
                patch.object(desktop, "_lock_is_held", return_value=True), \
                patch.object(desktop, "_pid_alive", return_value=True):
            for label, lsof, proc, expected in cases:
                with self.subTest(label=label), \
                        patch.object(desktop, "_lock_holders_lsof", return_value=lsof), \
                        patch.object(desktop, "_lock_holders_proc", return_value=proc):
                    esc = desktop.stray_lock_escalation()
                    self.assertEqual(esc is not None, expected)
                    if expected:
                        self.assertEqual(esc["pid"], pid)

    def test_stray_escalation_identifies_holder_once_without_changing_files(self):
        lock = Path(self.state, desktop.LOCK_NAME)
        lock.write_text("unchanged\n")
        for pid in (4241, 4242):
            marker = Path(self.state, f"desktop.lock.alert.{pid}")
            marker.write_text(f"{pid} python\n")
            old = time.time() - 5 * 3600
            os.utime(marker, (old, old))
        with patch.object(config, "STATE", self.state), \
                patch.object(desktop, "_lock_is_held", return_value=True), \
                patch.object(desktop, "_who_holds_lock", return_value=(4242, "python")) as who, \
                patch.object(desktop, "_pid_alive", return_value=True):
            self.assertEqual(desktop.stray_lock_escalation()["pid"], 4242)
            who.assert_called_once_with()
        self.assertEqual(lock.read_text(), "unchanged\n")
        self.assertEqual(len(list(Path(self.state).glob("desktop.lock.alert.*"))), 2)

    def test_stray_escalation_does_not_create_missing_lock(self):
        marker = Path(self.state, "desktop.lock.alert.test")
        marker.write_text("4242 python\n")
        with patch.object(config, "STATE", self.state):
            self.assertIsNone(desktop.stray_lock_escalation())
        self.assertFalse(Path(self.state, desktop.LOCK_NAME).exists())
        self.assertTrue(marker.exists())

    def test_darwin_lock_inspection_uses_f_getlk(self):
        import struct
        lock = Path(self.state, desktop.LOCK_NAME)
        lock.write_text("unchanged\n")
        layout = "@qqihh"

        def fake_fcntl(fd, op, arg):
            self.assertEqual(op, desktop.fcntl.F_GETLK)
            return responses.pop(0)

        responses = [
            struct.pack(layout, 0, 0, -1, desktop.fcntl.F_WRLCK, os.SEEK_SET),
            struct.pack(layout, 0, 0, 4242, desktop.fcntl.F_WRLCK, os.SEEK_SET),
            struct.pack(layout, 0, 0, 0, desktop.fcntl.F_UNLCK, os.SEEK_SET),
        ]
        with patch.object(config, "STATE", self.state), \
                patch.object(desktop.sys, "platform", "darwin"), \
                patch.object(desktop.fcntl, "flock", side_effect=AssertionError("must not lock")), \
                patch.object(desktop.fcntl, "fcntl", side_effect=fake_fcntl):
            self.assertTrue(desktop._lock_is_held())
            self.assertTrue(desktop._lock_is_held())
            self.assertFalse(desktop._lock_is_held())
        self.assertEqual(lock.read_text(), "unchanged\n")

    def test_linux_lock_inspection_uses_flock_entries_for_the_same_file(self):
        lock = Path(self.state, desktop.LOCK_NAME)
        lock.write_text("unchanged\n")
        st = lock.stat()
        device = f"{os.major(st.st_dev):x}:{os.minor(st.st_dev):x}:{st.st_ino}"
        proc_locks = Path(self.state, "locks")
        with patch.object(config, "STATE", self.state), \
                patch.object(desktop.sys, "platform", "linux"), \
                patch.object(desktop, "open", side_effect=lambda *a, **k: proc_locks.open(),
                             create=True):
            proc_locks.write_text(f"1: POSIX ADVISORY WRITE 4242 {device} 0 EOF\n")
            self.assertFalse(desktop._lock_is_held())
            proc_locks.write_text(f"1: FLOCK ADVISORY WRITE 4242 {device} 0 EOF\n")
            self.assertTrue(desktop._lock_is_held())
            proc_locks.write_text("1: FLOCK ADVISORY WRITE 4242 00:01:2 0 EOF\n")
            self.assertFalse(desktop._lock_is_held())
        self.assertEqual(lock.read_text(), "unchanged\n")

    def test_stray_escalation_ignores_marker_for_wrapper_holder(self):
        pid = 4242
        Path(self.state, desktop.LOCK_NAME).write_text(f"{pid}\n")
        marker = Path(self.state, "desktop.lock.alert.wrapper")
        marker.write_text(f"{pid} python\n")
        old = time.time() - 5 * 3600
        os.utime(marker, (old, old))
        with patch.object(config, "STATE", self.state), \
                patch.object(desktop, "_lock_is_held", return_value=True), \
                patch.object(desktop, "_pid_alive", return_value=True), \
                patch.object(desktop, "_lock_holders_lsof", return_value=[(pid, "python")]):
            self.assertIsNone(desktop.stray_lock_escalation())

    def test_proc_holder_lookup_distinguishes_unavailable_from_empty(self):
        proc_root = Path(self.state, "proc")
        self.assertIsNone(desktop._lock_holders_proc("lock", proc_root=proc_root))
        proc_root.mkdir()
        self.assertEqual(desktop._lock_holders_proc("lock", proc_root=proc_root), [])
        with patch.object(desktop.os, "listdir", side_effect=PermissionError):
            self.assertIsNone(desktop._lock_holders_proc("lock", proc_root=proc_root))

    def test_pre_2057_marker_escalates_from_its_mtime_with_adb_fix(self):
        holder = self.hold_lock_externally()
        marker = os.path.join(self.state, "desktop.lock.alert.0123456789abcdef")
        Path(marker).write_text(f"{holder.pid} adb\n")
        old = time.time() - 5 * 3600
        os.utime(marker, (old, old))
        with patch.object(config, "STATE", self.state):
            esc = desktop.stray_lock_escalation()
        self.assertEqual((esc["pid"], esc["cmd"], esc["fix"]),
                         (holder.pid, "adb", "adb kill-server"))

    def test_sigterm_is_forwarded_and_status_reported(self):
        start, cmd = self.child_script("fwd", 30)
        first = self.wrapper("a", *cmd)
        self.addCleanup(first.kill)
        self.wait_for(start)
        first.send_signal(signal.SIGTERM)
        first.communicate(timeout=20)
        self.assertEqual(first.returncode, 128 + signal.SIGTERM)
        again = self.wrapper("b", sys.executable, "-c", "pass")
        again.communicate(timeout=20)
        self.assertEqual(again.returncode, 0)


if __name__ == "__main__":
    unittest.main()
