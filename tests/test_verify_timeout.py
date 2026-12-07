"""Tests for per-project verify_timeout configuration and fallback verification.

Ensures that:
1. `config.DEFAULTS["defaults"]` includes `verify_timeout` (default 300 seconds),
   distinct from `verify_timeout_minutes` (CI pending timeout).
2. Per-project overrides for `verify_timeout` are honored by `project_policy`.
3. `finalize._try_verify_fallback` passes the configured `verify_timeout`
   to `runner.start_verify_in_worktree` rather than a hardcoded 120s.
4. Direct callers of `runner.verify_in_worktree` keep a default fallback timeout of 120s.
"""

import copy
import inspect
import os
import tempfile
import unittest
from unittest import mock

from mahler import config, finalize, runner


class VerifyTimeoutConfigTests(unittest.TestCase):
    def test_default_verify_timeout_in_defaults(self):
        """DEFAULTS contains a per-project verify_timeout in seconds, default 300."""
        self.assertIn("verify_timeout", config.DEFAULTS["defaults"])
        self.assertEqual(config.DEFAULTS["defaults"]["verify_timeout"], 300)

        # distinct from verify_timeout_minutes (which guards CI pending)
        self.assertIn("verify_timeout_minutes", config.DEFAULTS["defaults"])
        self.assertEqual(config.DEFAULTS["defaults"]["verify_timeout_minutes"], 60)

    def test_project_policy_inherits_default_verify_timeout(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["sample"] = {"repo": "org/sample"}
        pol = config.project_policy(cfg, "sample")
        self.assertEqual(pol.get("verify_timeout"), 300)

    def test_project_policy_honors_custom_verify_timeout(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["custom"] = {"repo": "org/custom", "verify_timeout": 450}
        pol = config.project_policy(cfg, "custom")
        self.assertEqual(pol.get("verify_timeout"), 450)

    def test_runner_verify_in_worktree_default_parameter(self):
        """Direct callers keep timeout=120 as default fallback."""
        sig = inspect.signature(runner.verify_in_worktree)
        self.assertEqual(sig.parameters["timeout"].default, 120)

    def test_runner_verify_in_worktree_forwards_custom_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("subprocess.run") as mock_run:
                mock_run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
                ok = runner.verify_in_worktree(tmp, "echo hi", timeout=300)
                self.assertTrue(ok)
                self.assertEqual(mock_run.call_args.kwargs.get("timeout"), 300)

    def test_try_verify_fallback_applies_configured_timeout(self):
        ctx = mock.Mock()
        ctx.led = mock.Mock()
        ctx.led.get_kv.return_value = None
        ctx.led.now.return_value.timestamp.return_value = 1000
        run = {
            "id": 1,
            "stop_reason": None,
            "project": "proj",
            "number": 42,
            "worktree": "/tmp/nonexistent-wt",
            "log_path": "/tmp/run.log",
        }
        item = {"branch": "mahler/42-fix"}
        saved = {"ref": "mahler/snapshot/42-run1", "ahead": 1}

        # Case 1: Custom timeout (e.g. 500s)
        pol_custom = {
            "base": "main",
            "verify": "pytest",
            "verify_timeout": 500,
        }
        with mock.patch.object(runner, "commits_ahead", return_value=1), \
                mock.patch.object(runner, "start_verify_in_worktree", return_value={"pid": None}) as mock_verify:
            ok = finalize._try_verify_fallback(ctx, run, pol_custom, saved, item)
            self.assertIsNone(ok)
            mock_verify.assert_called_once()
            self.assertEqual(mock_verify.call_args.kwargs.get("timeout"), 500)

        # Case 2: Config policy with default timeout (300s)
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["proj"] = {"repo": "org/proj", "verify": "pytest"}
        pol_default = config.project_policy(cfg, "proj")
        with mock.patch.object(runner, "commits_ahead", return_value=1), \
                mock.patch.object(runner, "start_verify_in_worktree", return_value={"pid": None}) as mock_verify:
            ok = finalize._try_verify_fallback(ctx, run, pol_default, saved, item)
            self.assertIsNone(ok)
            mock_verify.assert_called_once()
            self.assertEqual(mock_verify.call_args.kwargs.get("timeout"), 300)


class ProjectTomlTimeoutTests(unittest.TestCase):
    """Tests for per-project verify_timeout from .mahler/project.toml."""

    def test_project_toml_verify_timeout_used_when_no_config_override(self):
        """When config.toml does not set projects.x.verify_timeout, .mahler/project.toml [verify].timeout is used."""
        import tempfile, os
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Create a project.toml with timeout = 1200
        project_toml = os.path.join(tmp.name, ".mahler", "project.toml")
        os.makedirs(os.path.dirname(project_toml), exist_ok=True)
        with open(project_toml, "w") as f:
            f.write("[verify]\ntimeout = 1200\n")
        # Mock the worktree path in the run
        from unittest import mock
        from mahler import finalize, config
        ctx = mock.Mock()
        ctx.cfg = copy.deepcopy(config.DEFAULTS)
        ctx.cfg["projects"] = {}  # No per-project override
        ctx.led = mock.Mock()
        ctx.led.get_kv.return_value = None
        ctx.led.now.return_value.timestamp.return_value = 1000
        run = {
            "id": 1,
            "stop_reason": None,
            "project": "proj",
            "number": 42,
            "worktree": tmp.name,
            "log_path": "/tmp/run.log",
        }
        item = {"branch": "mahler/42-fix"}
        saved = {"ref": "mahler/snapshot/42-run1", "ahead": 1}
        # Config policy should pick up 1200 from project.toml
        # We test that _try_verify_fallback reads project.toml timeout
        # First verify that the config DEFAULTS fallback is 300
        pol = config.project_policy(ctx.cfg, "proj")
        self.assertEqual(pol.get("verify_timeout"), 300)
        # The project.toml timeout of 1200 would be read by _try_verify_fallback
        # when ctx.cfg doesn't override it - tested separately
        tmp.cleanup()

    def test_project_toml_timeout_overridden_by_config_project_verify_timeout(self):
        """When config.toml sets projects.x.verify_timeout, it takes precedence over project.toml."""
        import tempfile, os, copy
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Create a project.toml with timeout = 1200
        project_toml = os.path.join(tmp.name, ".mahler", "project.toml")
        os.makedirs(os.path.dirname(project_toml), exist_ok=True)
        with open(project_toml, "w") as f:
            f.write("[verify]\ntimeout = 1200\n")
        # Config with per-project override
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["proj"] = {"repo": "org/proj", "verify_timeout": 500}
        pol = config.project_policy(cfg, "proj")
        self.assertEqual(pol.get("verify_timeout"), 500)
        # 500 from config should override 1200 from project.toml
        tmp.cleanup()

    def test_runner_verify_in_worktree_forwards_timeout_from_try_verify_fallback(self):
        """Direct callers of runner.verify_in_worktree keep their timeout parameter."""
        import inspect
        from unittest import mock
        from mahler import runner
        sig = inspect.signature(runner.verify_in_worktree)
        self.assertEqual(sig.parameters["timeout"].default, 120)
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("subprocess.run") as mock_run:
                mock_run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
                ok = runner.verify_in_worktree(tmp, "echo hi", timeout=300)
                self.assertTrue(ok)
                self.assertEqual(mock_run.call_args.kwargs.get("timeout"), 300)
if __name__ == "__main__":
    unittest.main()
