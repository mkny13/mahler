"""Test-only safeguards: isolated state, no live tools, no process inspection."""

import atexit
from functools import wraps
import os
from pathlib import Path
import shutil
import sys
import tempfile


def _temp_folder(prefix):
    folder = tempfile.mkdtemp(prefix=prefix)
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    return folder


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


def isolate_state():
    """Point MAHLER_HOME and config state paths at a throwaway directory so no
    test can touch the live ~/.mahler (mahler#2029). The environment moves before
    this imports Mahler, and the config paths are set too for a Mahler that was
    already loaded: test modules still `import tests` first (mahler#2343)."""
    home = _temp_folder("mahler-tests-home-")
    os.environ["MAHLER_HOME"] = home
    os.environ.pop("MAHLER_RUNS_DIR", None)
    # A Mahler run's own env must not leak into tests: lease commands refuse
    # or no-op inside a run (mahler#2056).
    for name in ("MAHLER_RUN_ID", "MAHLER_PROJECT", "MAHLER_ISSUE", "MAHLER_EPOCH"):
        os.environ.pop(name, None)
    from mahler import config
    config.STATE = home
    config.CONFIG_PATH = os.path.join(home, "config.toml")
    config.DB_PATH = os.path.join(home, "mahler.db")
    config.DEFAULT_RUNS_DIR = os.path.join(home, "runs")
    config.RUNS_DIR = config.DEFAULT_RUNS_DIR
    config.WORKTREES = os.path.join(home, "worktrees")
    config.ATTACHMENTS_DIR = os.path.join(home, "attachments")
    config.LOCK_PATH = os.path.join(home, "tick.lock")
    config.TRELLO_POLL_LOCK_PATH = os.path.join(home, "trello-poll.lock")
    config.OUTBOX_LOCK_PATH = os.path.join(home, "outbox.lock")
    return home


def block_live_commands():
    """Put stand-ins for the signed-in CLIs and the keychain first on PATH, so no
    test can start the real ones (mahler#2344). A test that needs one of them
    prepends a folder with its own fake. Returns the stand-in folder."""
    folder = _temp_folder("mahler-tests-bin-")
    for name in ("agy", "claude", "cline", "codex", "copilot", "gh", "kilo", "kiro-cli",
                 "osascript", "security", "vibe"):
        path = os.path.join(folder, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\necho '{name}: blocked in tests' >&2\nexit 97\n")
        os.chmod(path, 0o755)
    os.environ["PATH"] = folder + os.pathsep + os.environ.get("PATH", os.defpath)
    return folder


def isolate_owner_folders():
    """Keep whole-tick tests out of the owner's script folders and Claude Code
    sessions (mahler#2344). Returns the shipped Atlas scan roots and history
    lookup, for the tests that check them."""
    from mahler import atlas, config, presence
    history = _temp_folder("mahler-tests-history-")
    shipped = list(config.DEFAULTS["atlas"]["scan_roots"]), atlas._history_dir
    config.DEFAULTS["atlas"]["scan_roots"] = []
    atlas._history_dir = lambda: history
    presence.CLAUDE_PROJECTS = history
    return shipped


if "unittest" in sys.modules:
    isolate_state()
    STAND_INS = block_live_commands()
    PRODUCTION_ATLAS_SCAN_ROOTS, PRODUCTION_ATLAS_HISTORY_DIR = isolate_owner_folders()
    install_runner_guard()


def copy_sleeper(dest):
    """A long-lived executable copied to `dest` (ad-hoc signed on macOS so the
    kernel runs the copy and reports `dest` as its executable path)."""
    import subprocess
    shutil.copy("/bin/sleep", dest)
    if sys.platform == "darwin":
        subprocess.run(["codesign", "-s", "-", "--force", dest], capture_output=True, check=True)
