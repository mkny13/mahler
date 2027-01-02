"""Timing limits of the console benchmark, driven by a fake clock."""

import contextlib
import importlib.util
import io
import itertools
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import tests

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "bench_console.py"


def load_bench():
    spec = importlib.util.spec_from_file_location("bench_console_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "path", list(sys.path)):
        spec.loader.exec_module(module)
    return module


class TimingLimitTests(unittest.TestCase):
    def run_bench(self, args, cold, warm):
        bench = load_bench()
        ticks = itertools.cycle((0.0, cold, 0.0, warm))
        clock = types.SimpleNamespace(perf_counter=lambda: next(ticks))
        with mock.patch.object(bench, "time", clock), \
                mock.patch.object(bench.state, "build"), \
                mock.patch.object(sys, "argv", ["bench_console.py", *args]), \
                contextlib.redirect_stdout(io.StringIO()):
            return bench.main()

    def check_limits(self, args, cold_limit, warm_limit):
        for cold, warm, status in (
            (cold_limit - 0.001, warm_limit - 0.001, 0),
            (cold_limit, 0.0, 1),
            (0.0, warm_limit, 1),
        ):
            with self.subTest(cold=cold, warm=warm):
                self.assertEqual(self.run_bench(args, cold, warm), status)

    def test_synthetic_limits(self):
        self.check_limits(["--synthetic"], 10, 5)

    def test_ledger_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "copy.db"
            bench = load_bench()
            bench.Ledger(str(source)).close()
            self.check_limits(["--ledger", str(source)], 3, 1)


if __name__ == "__main__":
    unittest.main()
