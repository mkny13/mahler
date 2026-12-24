"""One BLOCKED_PATHS list rendered into each CLI's file-deny rules (mahler#2071)."""
import os
import tempfile
import unittest
from unittest import mock

import tests
from mahler import platforms


class BlockedPathsCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "home")
        state = os.path.join(self.home, ".mahler")
        self.wt = os.path.join(state, "worktrees", "proj", "12-run1")
        other = os.path.join(state, "worktrees", "other", "1-run1")
        os.makedirs(os.path.join(state, "worktrees", "proj", "13-run2"))
        for d in (self.wt, other, os.path.join(state, "github-app-tokens"),
                  os.path.join(self.wt, ".git"), os.path.join(self.wt, "src")):
            os.makedirs(d, exist_ok=True)
        for f in ("config.toml", "mahler.db"):
            open(os.path.join(state, f), "w").close()
        self.state = state

    def rules(self, **kw):
        return platforms.blocked_paths(self.wt, home=self.home, **kw)

    def hit(self, path, **kw):
        return platforms.paths_match(self.rules(**kw), path, self.home)

    def test_own_worktree_is_not_blocked(self):
        for p in (self.wt, os.path.join(self.wt, "src/foo.py"), os.path.join(self.wt, ".git"),
                  os.path.join(self.wt, ".git/config")):
            self.assertFalse(self.hit(p), msg=p)

    def test_sensitive_paths_are_blocked(self):
        s = self.state
        for p in (s + "/config.toml", s + "/mahler.db", s + "/github-app-tokens/x.json",
                  s + "/worktrees/other/1-run1/foo.py",
                  s + "/worktrees/proj/13-run2/x.py",
                  self.home + "/.ssh/id_rsa", self.wt + "/.env", self.wt + "/.env.local",
                  self.wt + "/.env.qa"):
            self.assertTrue(self.hit(p), msg=p)

    def test_env_templates_are_not_blocked(self):
        for n in (".env.example", ".env.sample", ".env.template"):
            self.assertFalse(self.hit(os.path.join(self.wt, n)), msg=n)

    def test_keep_paths_are_not_blocked(self):
        out = os.path.join(self.state, "runs", "proj")
        os.makedirs(out)
        self.assertTrue(self.hit(out + "/result.json"))
        self.assertFalse(self.hit(out + "/result.json", keep=[out]))

    def test_outside_state_keeps_whole_glob(self):
        r = platforms.blocked_paths("/tmp/wt", home=self.home)
        self.assertIn("~/.mahler/**", r)

    def test_extra_must_not_cover_worktree(self):
        with self.assertRaises(ValueError):
            self.rules(extra=["**/*"])

    def test_project_toml_extras(self):
        os.makedirs(os.path.join(self.wt, ".mahler"))
        with open(os.path.join(self.wt, ".mahler", "project.toml"), "w") as f:
            f.write('blocked_paths = ["secrets/**"]\n')
        self.assertEqual(platforms.project_blocked_paths(self.wt), ["secrets/**"])
        r = platforms.blocked_paths(self.wt, extra=platforms.project_blocked_paths(self.wt),
                                    home=self.home)
        self.assertIn("secrets/**", r)
        self.assertIn("~/.ssh/**", r)

    def test_project_toml_missing_is_empty(self):
        self.assertEqual(platforms.project_blocked_paths(self.wt), [])

    def test_malformed_project_values_rejected(self):
        os.makedirs(os.path.join(self.wt, ".mahler"))
        for bad in ('"x"', "[1]", '[""]', '["  "]', '["a\\u0000b"]', "[[\"a\"]]"):
            with open(os.path.join(self.wt, ".mahler", "project.toml"), "w") as f:
                f.write(f"blocked_paths = {bad}\n")
            with self.assertRaises(ValueError, msg=bad):
                platforms.project_blocked_paths(self.wt)

    def test_negated_extras_rejected(self):
        for neg in ("!**/.env", "!~/.ssh/**"):
            with self.assertRaises(ValueError, msg=neg):
                self.rules(extra=[neg])
            os.makedirs(os.path.join(self.wt, ".mahler"), exist_ok=True)
            with open(os.path.join(self.wt, ".mahler", "project.toml"), "w") as f:
                f.write(f'blocked_paths = ["{neg}"]\n')
            with self.assertRaises(ValueError, msg=neg):
                platforms.project_blocked_paths(self.wt)
        self.assertTrue(self.hit(os.path.join(self.wt, ".env"), extra=["secrets/**"]))
        self.assertTrue(self.hit(os.path.expanduser("~/.ssh/id_rsa").replace(
            os.path.expanduser("~"), self.home), extra=["secrets/**"]))
        self.assertFalse(self.hit(os.path.join(self.wt, ".env.example")))

    def test_claude_render(self):
        self.assertEqual(platforms.claude_path_rules(["~/.ssh/**", "/a/b/**", "**/.env", "x/**"]),
                         ["Read(~/.ssh/**)", "Edit(~/.ssh/**)", "Read(//a/b/**)", "Edit(//a/b/**)",
                          "Read(**/.env)", "Edit(**/.env)", "Read(x/**)", "Edit(x/**)"])

    def test_claude_and_sdk_argv_carry_path_rules(self):
        expect = platforms.claude_path_rules(platforms.blocked_paths("/tmp/wt"))
        argv = platforms.claude_argv({"kind": "claude"}, "p", "/tmp/wt", "build")
        i = argv.index("--disallowedTools")
        self.assertEqual(argv[i + 1:i + 1 + len(platforms.CLAUDE_DENY) + len(expect)],
                         platforms.CLAUDE_DENY + expect)
        self.assertIn("Read(~/.ssh/**)", argv)
        sdk = platforms.agent_sdk_argv({"kind": "agent-sdk", "model": "m"}, "p", "/tmp/wt", "build")
        vals = [sdk[i + 1] for i, a in enumerate(sdk) if a == "--disallowed-tool"]
        self.assertEqual(vals, platforms.CLAUDE_DENY + expect)

    def test_unsupported_platforms_unchanged(self):
        expected = {
            "agy": ["agy", "-p", "p", "--add-dir", "/tmp/wt",
                    "--dangerously-skip-permissions", "--output-format", "stream-json",
                    "--print-timeout", "60m", "--model", "m"],
            "cline": ["cline", "--cwd", "/tmp/wt", "--json", "--auto-approve", "true",
                      "-t", "3600", "-m", "m", "p"],
            "codex": ["codex", "exec", "--ephemeral",
                      "--dangerously-bypass-approvals-and-sandbox", "--color", "never",
                      "--json", "-C", "/tmp/wt", "--model", "m", "p"],
            "kilo": ["kilo", "run", "p", "--dir", "/tmp/wt", "--auto", "--format",
                     "json", "-m", "m"],
            "kiro": ["kiro", "chat", "p", "--output-format", "stream-json",
                     "--no-interactive", "--trust-tools", "read,write,glob,grep",
                     "--model", "m"],
            "vibe": ["vibe", "--prompt", "p", "--workdir", "/tmp/wt", "--output",
                     "streaming", "--trust", "--auto-approve", "--max-price", "0",
                     "--max-turns", "60"],
        }
        for kind, want in expected.items():
            with self.subTest(kind=kind), mock.patch.object(
                    platforms, kind + "_exe", return_value=kind):
                self.assertEqual(
                    platforms.argv_for({"kind": kind, "model": "m"}, "p", "/tmp/wt",
                                       "build", 60),
                    want)

    def test_copilot_argv_renders_blocked_paths_as_write_denials(self):
        paths = platforms.blocked_paths("/tmp/wt")
        path_denials = platforms.copilot_path_rules(paths)
        with mock.patch.object(platforms, "copilot_exe", return_value="copilot"):
            argv = platforms.copilot_argv(
                {"kind": "copilot", "model": "m"}, "p", "/tmp/wt", "build")
        expected = ["copilot", "-p", "p", "-C", "/tmp/wt",
                    "--allow-all-tools", "--allow-all-paths", "--allow-all-urls",
                    "--output-format", "json", "--no-color", "--no-auto-update"]
        for denial in platforms.COPILOT_DENY + path_denials:
            expected += ["--deny-tool", denial]
        expected += ["--model", "m"]
        self.assertEqual(argv, expected)
        self.assertEqual(path_denials, ["write(.env)"])

    def test_copilot_path_rules_skip_unsupported_globs_and_negation(self):
        self.assertEqual(platforms.copilot_path_rules([
            "**/.env", "**/.env.*", "!**/.env.example", "/state/config.toml",
            "/state/worktrees/**", "secrets.json",
        ]), ["write(.env)", "write(/state/config.toml)", "write(secrets.json)"])


if __name__ == "__main__":
    unittest.main()
