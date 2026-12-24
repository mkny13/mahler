"""The per-service launchers (launcher/mahler-spawn.c, mahler#2317), and the
argv wrapping that sends detached processes through them."""

import ctypes
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import tests
from mahler import api_credits, config, runner

SOURCE = Path(__file__).resolve().parents[1] / "launcher" / "mahler-spawn.c"


def _wait_for(path):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().endswith("\n"):
            return int(path.read_text())
        time.sleep(.02)
    raise AssertionError(f"{path} was not written")


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("clang"), "needs macOS clang")
class SpawnLauncherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.TemporaryDirectory()
        cls.binary = str(Path(cls.build.name) / "mahler-run")
        subprocess.run(["clang", "-O2", "-Wall", "-Werror", '-DSERVICE_ID="run"',
                        "-o", cls.binary, str(SOURCE)], check=True, timeout=60)
        cls.responsible = staticmethod(
            ctypes.CDLL(None).responsibility_get_pid_responsible_for_pid)

    @classmethod
    def tearDownClass(cls):
        cls.build.cleanup()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.pidfile = Path(temp.name) / "child.pid"

    def _kill_group(self, pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def test_detached_child_stays_charged_to_launcher_after_parent_exits(self):
        parent = (
            "import subprocess, sys\n"
            "p = subprocess.Popen([sys.argv[1], '--', '/bin/sh', '-c',\n"
            "    'sleep 30 & echo $! > \"$0\"; wait', sys.argv[2]], start_new_session=True,\n"
            "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "print(p.pid)\n")
        out = subprocess.run([sys.executable, "-c", parent, self.binary, str(self.pidfile)],
                             capture_output=True, text=True, check=True, timeout=30)
        launcher = int(out.stdout)
        self.addCleanup(self._kill_group, launcher)
        grandchild = _wait_for(self.pidfile)
        self.assertEqual(self.responsible(grandchild), launcher)
        self.assertEqual(self.responsible(launcher), launcher)

    def test_takes_responsibility_when_the_inherited_one_has_exited(self):
        # An agent's tools outlive the tick's launcher. macOS then reports such
        # a process as its own responsible process, but its children do not
        # inherit that, so the launcher must still take responsibility.
        orphan = Path(str(self.pidfile) + ".orphaned")
        script = ('while [ ! -e "$1" ]; do sleep .02; done; '
                  'exec "$0" -- /bin/sh -c \'sleep 30 & echo $! > "$0"; wait\' "$2"')
        outer = subprocess.Popen(
            [self.binary, "--", "/bin/sh", "-c", script, self.binary, str(orphan),
             str(self.pidfile)], start_new_session=True)
        self.addCleanup(self._kill_group, outer.pid)
        time.sleep(.5)
        outer.kill()  # the outer launcher alone; its child carries on
        outer.wait(timeout=10)
        orphan.touch()
        grandchild = _wait_for(self.pidfile)
        launcher = int(subprocess.run(["ps", "-o", "pgid=", "-p", str(grandchild)],
                                      capture_output=True, text=True, check=True).stdout)
        responsible = self.responsible(grandchild)
        command = subprocess.run(["ps", "-o", "comm=", "-p", str(responsible)],
                                 capture_output=True, text=True).stdout.strip()
        self.assertNotEqual(responsible, grandchild)
        self.assertNotEqual(responsible, launcher)  # the dead outer pid
        self.assertEqual(command, self.binary)

    def test_signal_is_forwarded_and_child_status_returned(self):
        proc = subprocess.Popen(
            [self.binary, "--", "/bin/sh", "-c",
             'trap "exit 7" TERM; echo $$ > "$0"; while :; do sleep .05; done',
             str(self.pidfile)], start_new_session=True)
        self.addCleanup(self._kill_group, proc.pid)
        _wait_for(self.pidfile)
        os.kill(proc.pid, signal.SIGTERM)  # the launcher alone, not its group
        self.assertEqual(proc.wait(timeout=10), 7)

    def test_nested_launcher_disclaims_for_itself(self):
        proc = subprocess.Popen(
            [self.binary, "--", self.binary, "--", "/bin/sh", "-c",
             'echo $PPID > "$0"; exec sleep 30', str(self.pidfile)],
            start_new_session=True)
        self.addCleanup(proc.wait)
        self.addCleanup(self._kill_group, proc.pid)
        inner = _wait_for(self.pidfile)
        self.assertNotEqual(inner, proc.pid)
        self.assertEqual(self.responsible(inner), inner)

    def test_refuses_to_run_without_separator_and_command(self):
        for args in ([], ["--"], ["/usr/bin/true"]):
            result = subprocess.run([self.binary, *args], capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 2, args)


class LauncherWrappingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = temp.name
        patcher = mock.patch.object(config, "STATE", self.state)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _install(self, name, mode=0o755):
        path = Path(self.state) / "bin" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("")
        path.chmod(mode)
        return str(path)

    def _agent_argv(self, platform, env={"MAHLER_RUN_ID": "7"}):
        with mock.patch.object(runner.sys, "platform", platform), \
                mock.patch.object(runner.subprocess, "Popen",
                                  return_value=SimpleNamespace(pid=5)) as popen:
            runner.spawn(["/bin/cmd"], "/cwd", "/log", "/exit", env=env)
        return popen.call_args_list[0].args[0]

    def test_agent_run_goes_through_run_launcher_on_darwin(self):
        binary = self._install("mahler-run")
        self.assertEqual(self._agent_argv("darwin")[:4], [binary, "--", "/bin/sh", "-c"])

    def test_agent_run_unwrapped_when_missing_not_executable_or_not_darwin(self):
        self.assertEqual(self._agent_argv("darwin")[0], "/bin/sh")
        self._install("mahler-run", mode=0o644)
        self.assertEqual(self._agent_argv("darwin")[0], "/bin/sh")
        self._install("mahler-run")
        self.assertEqual(self._agent_argv("linux")[0], "/bin/sh")

    def _gateway_argv(self, platform):
        with mock.patch.object(runner.sys, "platform", platform), \
                mock.patch.object(api_credits.subprocess, "Popen") as popen:
            api_credits._spawn_gateway("p", os.path.join(self.state, "gw.log"))
        return popen.call_args.args[0]

    def test_gateway_goes_through_gateway_launcher_on_darwin(self):
        binary = self._install("mahler-gateway")
        argv = self._gateway_argv("darwin")
        self.assertEqual(argv[:3], [binary, "--", sys.executable])
        self.assertEqual(argv[-2:], ["gateway", "p"])

    def test_gateway_unwrapped_when_missing_or_not_darwin(self):
        self.assertEqual(self._gateway_argv("darwin")[0], sys.executable)
        self._install("mahler-gateway")
        self.assertEqual(self._gateway_argv("linux")[0], sys.executable)


if __name__ == "__main__":
    unittest.main()
