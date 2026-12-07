"""Test-only safeguards for process inspection."""

from functools import wraps
from pathlib import Path

from mahler import config, runner


def _guard_runs_dir(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        runs_dir = Path(config.RUNS_DIR).resolve()
        forbidden = (
            Path(config.DEFAULT_RUNS_DIR).resolve(),
            (Path(config.HOME) / ".mahler").resolve(),
        )
        if any(runs_dir.is_relative_to(root) for root in forbidden):
            raise AssertionError(f"Test process inspection requires an isolated RUNS_DIR: {runs_dir}")
        return function(*args, **kwargs)
    return guarded


for _name in ("find_run_processes", "_merge_open_marker_ownership", "_read_ownership"):
    setattr(runner, _name, _guard_runs_dir(getattr(runner, _name)))
