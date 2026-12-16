"""Historical state must not cause per-run external work on a tick."""

import copy
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from unittest import mock

import tests
from mahler import config, janitor, post_merge, runner, scheduler
from mahler.ledger import Ledger, iso


class TickScalingTests(unittest.TestCase):
    def test_historical_state_has_bounded_external_work(self):
        with tempfile.TemporaryDirectory() as home:
            runs = os.path.join(home, "runs")
            os.mkdir(runs)
            os.mkdir(os.path.join(home, ".git"))
            db = os.path.join(home, "mahler.db")
            with closing(Ledger(db)) as led:
                old = iso(led.now() - timedelta(days=30))
                for n in range(1, 2001):
                    run_id = led.create_run(project="old", number=n, role="build",
                                            platform="test", epoch=1, status="ended",
                                            started_at=old, ended_at=old)
                    folder = os.path.join(runs, str(run_id))
                    os.mkdir(folder)
                    for name in ("process-marker", "exit"):
                        with open(os.path.join(folder, name), "w") as f:
                            f.write("")
                    if n % 3 == 0:
                        key, value = f"fallback_verify:{run_id}", "1"
                    elif n % 3 == 1:
                        key, value = f"workflow-watch:old:{n}:sha", json.dumps({"since": old})
                    else:
                        key, value = f"launch_fails:old#{n}", "1"
                    led.set_kv(key, value)
                led.set_kv(janitor.KV_KEY, datetime.now().astimezone().date().isoformat())
                cfg = copy.deepcopy(config.DEFAULTS)
                cfg["projects"] = {"old": {"enabled": True, "repo": "example/old",
                                             "path": home, "worktree_root": home}}
                cfg["atlas"]["scan_roots"] = []
                ctx = scheduler.Ctx(cfg, led)
                result = subprocess.CompletedProcess([], 0, stdout="", stderr="")
                with mock.patch.dict(os.environ, {"MAHLER_HOME": home}), \
                        mock.patch.object(config, "STATE", home), \
                        mock.patch.object(config, "DB_PATH", db), \
                        mock.patch.object(config, "RUNS_DIR", runs), \
                        mock.patch.object(config, "DEFAULT_RUNS_DIR", runs), \
                        mock.patch("mahler.atlas._history_dir", return_value=home), \
                        mock.patch.object(ctx, "gh") as gh, \
                        mock.patch("subprocess.run", return_value=result) as process, \
                        mock.patch.object(runner, "cleanup_cli_state",
                                          wraps=runner.cleanup_cli_state) as cleanup, \
                        mock.patch.object(janitor, "_tree_size",
                                          wraps=janitor._tree_size) as walks, \
                        mock.patch.object(post_merge, "_watch_workflows",
                                          wraps=post_merge._watch_workflows) as watch:
                    scheduler.tick(ctx)
                watch.assert_called_once()
                self.assertLessEqual(process.call_count, 10)
                self.assertLessEqual(gh.call_count, 10)
                self.assertLessEqual(len(gh.return_value.method_calls), 12)
                self.assertLessEqual(cleanup.call_count, 200)
                self.assertLessEqual(walks.call_count, 200)
                self.assertEqual(len(os.listdir(runs)), 1800)
                self.assertFalse(any("janitor failed" in line for line in ctx.lines), ctx.lines)
                self.assertLessEqual(2000 - led.q1(
                    "SELECT COUNT(*) AS n FROM kv WHERE key LIKE 'workflow-watch:%'"
                    " OR key LIKE 'fallback_verify:%' OR key LIKE 'launch_fails:%'")["n"], 500)
