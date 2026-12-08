"""Test-only safeguards for process inspection."""

from functools import wraps
from pathlib import Path
import sys

def _guard_runs_dir(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        from mahler import config
        runs_dir = Path(config.RUNS_DIR).resolve()
        forbidden = (
            Path(config.DEFAULT_RUNS_DIR).resolve(),
            (Path(config.HOME) / ".mahler").resolve(),
        )
        if any(runs_dir.is_relative_to(root) for root in forbidden):
            raise AssertionError(f"Test process inspection requires an isolated RUNS_DIR: {runs_dir}")
        return function(*args, **kwargs)
    return guarded


def install_runner_guard():
    from mahler import runner
    for name in ("find_run_processes", "_merge_open_marker_ownership", "_read_ownership"):
        function = getattr(runner, name)
        if not getattr(function, "_test_isolation_guard", False):
            guarded = _guard_runs_dir(function)
            guarded._test_isolation_guard = True
            setattr(runner, name, guarded)


if "unittest" in sys.modules:
    install_runner_guard()
