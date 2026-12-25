"""Mocked boundary probes for the current execution audit."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import tests
from mahler import gh, platforms, runner, serve


class ExecutionAudit2244Tests(unittest.TestCase):
    def test_dependency_snapshot_rejects_option_like_head_without_git(self):
        client = gh.GH("owner/repo")
        with patch.object(client, "_git") as git, patch.object(gh.subprocess, "run") as run:
            with self.assertRaises(gh.GHError):
                client.dependency_files("/synthetic/repo", "main", "--upload-pack=probe")
            git.assert_not_called()
            run.assert_not_called()

    def test_launch_keeps_issue_metacharacters_out_of_trusted_setup(self):
        prompt = "issue text; $(synthetic_probe) `synthetic_probe`\nnext"
        setup = "trusted-setup --fixed"
        with tempfile.TemporaryDirectory() as directory:
            worktree = str(Path(directory) / "work tree;probe")
            ctx = SimpleNamespace(
                cfg={"platforms": {"test": {"kind": "codex"}}},
                policy=lambda _: {"setup": setup, "run_timeout_minutes": 60},
            )
            prep = {"worktree": worktree, "run_dir": directory,
                    "branch": "mahler/1-example", "base_ref": "main"}
            argv = ["/synthetic/cli", prompt]
            with patch.object(platforms, "argv_for", return_value=argv), \
                    patch.object(runner, "run_env", return_value={}), \
                    patch.object(runner, "spawn", return_value=123) as spawn:
                runner.launch(ctx, "p", {"number": 1}, "build", "test", 1, 1, prompt, prep)
            self.assertEqual((Path(directory) / "prompt.md").read_text(), prompt)
            self.assertEqual(spawn.call_args.args[0], argv)
            self.assertEqual(spawn.call_args.args[1], worktree)
            self.assertIn(setup, spawn.call_args.kwargs["prefix"])
            self.assertNotIn(prompt, spawn.call_args.kwargs["prefix"])

    def test_resume_refuses_blank_session_before_launch(self):
        for kind in ("claude", "codex"):
            for session in (None, "", "  \t"):
                with self.subTest(kind=kind, session=session), \
                        patch.object(runner.subprocess, "Popen") as popen:
                    with self.assertRaises(ValueError):
                        platforms.resume_argv_for({"kind": kind}, "p", "/wt", "build", 60,
                                                  session_id=session)
                    popen.assert_not_called()

    def test_verify_executes_configured_shell_with_inherited_environment(self):
        command = "trusted-check --fixed"
        with tempfile.TemporaryDirectory() as worktree, \
                patch.object(runner.subprocess, "run") as run:
            run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
            self.assertTrue(runner.verify_in_worktree(worktree, command))
            self.assertEqual(run.call_args.args, (command,))
            self.assertEqual(run.call_args.kwargs["cwd"], worktree)
            self.assertIs(run.call_args.kwargs["shell"], True)
            self.assertNotIn("env", run.call_args.kwargs)

    def test_console_rejects_missing_marker_before_read_or_dispatch(self):
        handler = object.__new__(serve._Handler)
        handler.client_address = ("127.0.0.1", 1234)
        handler.command, handler.path = "POST", "/api/pause"
        handler.headers = {"Content-Type": "application/json", "Content-Length": "2"}
        handler.rfile, handler.log_message, handler._json = Mock(), Mock(), Mock()
        with patch.dict(serve.actions.ACTIONS, {"pause": Mock()}) as actions:
            handler.do_POST()
            actions["pause"].assert_not_called()
        handler.rfile.read.assert_not_called()
        self.assertEqual(handler._json.call_args.args[0], 403)


if __name__ == "__main__":
    unittest.main()
