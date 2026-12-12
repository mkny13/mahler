"""Compile and exercise launcher/mahler-launch.c."""

import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "launcher/mahler-launch.c"


@unittest.skipUnless(shutil.which("clang"), "clang not available")
class LauncherWrapperTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.binary = self.root / "mahler-launch"
        subprocess.run(
            ["clang", "-O2", "-Wall", "-Werror", "-o", str(self.binary), str(SOURCE)],
            check=True,
        )
        self.home = self.root / "home"
        (self.home / ".mahler/bin").mkdir(parents=True)
        self.script = self.home / ".mahler/bin/mahler-launcher"
        self.env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin"}

    def test_rejects_arguments(self):
        result = subprocess.run([str(self.binary), "x"], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)

    def test_missing_home_fails(self):
        result = subprocess.run([str(self.binary)], env={}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 127)

    def test_runs_launcher_and_returns_exit_code(self):
        self.script.write_text("echo ran\nexit 7\n")
        result = subprocess.run([str(self.binary)], env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout.strip(), "ran")

    def test_forwards_sigterm(self):
        marker = self.root / "got-term"
        ready = self.root / "ready"
        self.script.write_text(
            f"trap 'echo t > {marker}; exit 5' TERM\ntouch {ready}\n"
            "while :; do sleep 0.1; done\n"
        )
        proc = subprocess.Popen([str(self.binary)], env=self.env)
        for _ in range(100):
            if ready.exists():
                break
            time.sleep(0.1)
        self.assertTrue(ready.exists())
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=10), 5)
        self.assertTrue(marker.exists())


if __name__ == "__main__":
    unittest.main()
