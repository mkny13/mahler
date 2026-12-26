"""Snapshots must save everything a run left without touching its worktree (DESIGN D6/D9)."""

import io
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

import tests
from mahler import config, prompt, runner, no_change, lessons
from mahler.ledger import Ledger
from mahler.gh import depends_of, parse_command

tests.install_runner_guard()


def write(path, text, mode="w"):
    with open(path, mode) as fh:
        fh.write(text)


def _no_git_config_overrides(env):
    return {k: v for k, v in env.items()
            if not (k == "GIT_CONFIG_COUNT" or k.startswith("GIT_CONFIG_KEY_")
                    or k.startswith("GIT_CONFIG_VALUE_"))}


def sh(cwd, *args, env=None):
    full = _no_git_config_overrides({**os.environ, **(env or {})})
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True,
                          text=True, env=full).stdout.strip()


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.remote = os.path.join(t, "remote.git")
        self.repo = os.path.join(t, "repo")
        sh(t, "git", "init", "-q", "--bare", "-b", "main", self.remote)
        sh(t, "git", "clone", "-q", self.remote, self.repo)
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            sh(self.repo, "git", "config", k, v)
        write(os.path.join(self.repo, "a.txt"), "one\n")
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", "init")
        sh(self.repo, "git", "push", "-q", "origin", "main")
        self.runs = os.path.join(t, "runs")
        os.makedirs(os.path.join(self.runs, "5"))
        self.patch = mock.patch.object(config, "RUNS_DIR", self.runs)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_no_work_probe_fetches_configured_base(self):
        sh(self.repo, "git", "branch", "release")
        sh(self.repo, "git", "push", "-q", "origin", "release")
        sh(self.repo, "git", "update-ref", "-d", "refs/remotes/origin/release")
        self.assertEqual(runner.no_work_base(self.repo, "release"),
                         sh(self.repo, "git", "rev-parse", "HEAD"))

    def test_no_work_probe_distinguishes_dirty_untracked_and_committed_work(self):
        for filename in ("a.txt", "new.txt"):
            with self.subTest(filename=filename):
                write(os.path.join(self.repo, filename), "changed\n")
                before = sh(self.repo, "git", "status", "--porcelain")
                self.assertIsNone(runner.no_work_base(self.repo, "main"))
                self.assertEqual(sh(self.repo, "git", "status", "--porcelain"), before)
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", "work")
        self.assertIsNone(runner.no_work_base(self.repo, "main"))

    def test_no_work_probe_errors_are_not_clean_evidence(self):
        for wt, base in ((None, "main"), (self.repo + "-missing", "main"),
                         (self.repo, "missing-base")):
            with self.subTest(wt=wt, base=base), self.assertRaises(runner.GitError):
                runner.no_work_base(wt, base)

    def test_nothing_new_means_no_snapshot(self):
        self.assertIsNone(runner.snapshot(self.repo, self.repo, 5, 12, "main"))

    def test_dirty_and_untracked_work_is_saved_untouched(self):
        write(os.path.join(self.repo, "a.txt"), "two\n", "a")
        write(os.path.join(self.repo, "new.txt"), "fresh\n")
        before = sh(self.repo, "git", "status", "--porcelain")
        saved = runner.snapshot(self.repo, self.repo, 5, 12, "main")
        self.assertEqual(saved["ref"], "mahler/snapshot/12-run5")
        self.assertEqual(sh(self.repo, "git", "status", "--porcelain"), before)   # untouched
        files = sh(self.remote, "git", "ls-tree", "-r", "--name-only", "mahler/snapshot/12-run5")
        self.assertIn("new.txt", files.split())
        content = sh(self.remote, "git", "show", "mahler/snapshot/12-run5:a.txt")
        self.assertEqual(content, "one\ntwo")

    def _load_snapshot_lesson(self, suppressed=True):
        rel = ".agents/skills/lesson-a/SKILL.md"
        path = Path(self.repo) / rel
        path.parent.mkdir(parents=True)
        text = ("---\nname: lesson-a\ndescription: Use when the build fails on X.\n"
                "metadata:\n  mahler-id: 58d1fc1f8ac8de24\n"
                "  created: 2026-10-01\n  updated: 2026-10-02\n"
                "  source: '#12'\n---\nRun the formatter first.\n")
        path.write_text("invalid frontmatter\n" if suppressed else text)
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", "lesson")
        sh(self.repo, "git", "push", "-q", "origin", "main")
        result = lessons.load(self.repo, self.repo, "origin/main", "p")
        self.assertEqual(bool(result["rejected"]), suppressed)
        self.assertEqual(path.exists(), not suppressed)
        self.assertEqual(sh(self.repo, "git", "status", "--porcelain"), "")
        return rel

    def test_snapshot_preserves_suppressed_lessons_when_clean(self):
        self._load_snapshot_lesson()
        self.assertIsNone(runner.snapshot(self.repo, self.repo, 5, 12, "main"))

    def test_snapshot_preserves_suppressed_lessons_with_uncommitted_work(self):
        rel = self._load_snapshot_lesson()
        write(os.path.join(self.repo, "a.txt"), "changed\n")
        write(os.path.join(self.repo, "new.txt"), "new\n")
        index = Path(sh(self.repo, "git", "rev-parse", "--absolute-git-dir")) / "index"
        before = index.read_bytes()
        saved = runner.snapshot(self.repo, self.repo, 5, 12, "main")
        self.assertEqual(sh(self.repo, "git", "rev-parse", f"{saved['sha']}:{rel}"),
                         sh(self.repo, "git", "rev-parse", f"HEAD:{rel}"))
        self.assertEqual(sh(self.repo, "git", "show", f"{saved['sha']}:a.txt"), "changed")
        self.assertEqual(sh(self.repo, "git", "show", f"{saved['sha']}:new.txt"), "new")
        self.assertEqual(index.read_bytes(), before)
        self.assertFalse((Path(self.repo) / rel).exists())

    def test_snapshot_captures_edits_to_active_lessons(self):
        rel = self._load_snapshot_lesson(suppressed=False)
        path = Path(self.repo) / rel
        path.write_text(path.read_text() + "Run tests afterward.\n")
        saved = runner.snapshot(self.repo, self.repo, 5, 12, "main")
        self.assertEqual(sh(self.repo, "git", "show", f"{saved['sha']}:{rel}"),
                         path.read_text().strip())

    def test_snapshot_restores_suppressed_lesson_after_agent_commit(self):
        rel = self._load_snapshot_lesson()
        manifest = Path(self.runs) / "5" / "lessons-suppressed"
        manifest.write_text(".agents/skills/lesson-a\n")
        base_blob = sh(self.repo, "git", "rev-parse", f"origin/main:{rel}")
        for clear_skip in (False, True):
            with self.subTest(clear_skip=clear_skip):
                wt = os.path.join(self.tmp.name, f"wt-{clear_skip}")
                sh(self.repo, "git", "worktree", "add", "-q", "--detach", wt, "origin/main")
                lessons.load(self.repo, wt, "origin/main", "p")
                if clear_skip:
                    sh(wt, "git", "update-index", "--no-skip-worktree", rel)
                write(os.path.join(wt, "a.txt"), "agent work\n")
                sh(wt, "git", "add", "-A")
                sh(wt, "git", "commit", "-a", "-qm", "agent work")
                files = sh(wt, "git", "ls-tree", "-r", "--name-only", "HEAD").splitlines()
                self.assertEqual(rel in files, not clear_skip)
                index = Path(sh(wt, "git", "rev-parse", "--absolute-git-dir")) / "index"
                before = index.read_bytes()
                saved = runner.snapshot(self.repo, wt, 5, 12, "main")
                for repo, ref in ((wt, saved["sha"]), (self.remote, saved["ref"])):
                    self.assertEqual(sh(repo, "git", "rev-parse", f"{ref}:{rel}"), base_blob)
                    self.assertEqual(sh(repo, "git", "show", f"{ref}:a.txt"), "agent work")
                self.assertEqual(index.read_bytes(), before)
                self.assertFalse((Path(wt) / rel).exists())

    def test_unpushed_commits_are_saved(self):
        write(os.path.join(self.repo, "b.txt"), "b\n")
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", "local only")
        saved = runner.snapshot(self.repo, self.repo, 5, 12, "main")
        self.assertEqual(saved["ahead"], 1)

    def test_push_carries_the_given_account_env(self):
        # mahler#296: a work project's snapshot push must go out under its own
        # git-hosting identity, not this machine's default git credentials.
        write(os.path.join(self.repo, "b.txt"), "b\n")
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", "local only")
        account_env = dict(os.environ, GH_CONFIG_DIR=os.path.expanduser("~/.config/gh-work"))
        with mock.patch.object(runner, "git", wraps=runner.git) as git:
            runner.snapshot(self.repo, self.repo, 5, 12, "main", env=account_env)
        push = next(c for c in git.call_args_list if c.args[1] == "push")
        self.assertEqual(push.kwargs["env"]["GH_CONFIG_DIR"],
                         os.path.expanduser("~/.config/gh-work"))

    # ---- staged and working versions that differ (mahler#2361) ----

    def _index(self, wt=None):
        return Path(sh(wt or self.repo, "git", "rev-parse", "--absolute-git-dir")) / "index"

    def _blob(self, ref, rel):
        """The exact bytes of `rel` on the remote, or None when it isn't there."""
        # Name the bare repository outright: safe.bareRepository=explicit refuses discovery.
        r = subprocess.run(["git", f"--git-dir={self.remote}", "cat-file", "blob", f"{ref}:{rel}"],
                           capture_output=True)
        return r.stdout if r.returncode == 0 else None

    def _remote_refs(self):
        return sh(self.remote, "git", "for-each-ref", "--format=%(refname:short)",
                  "refs/heads/mahler/").split()

    def test_staged_only_work_is_saved_but_is_not_a_commit_to_ship(self):
        write(os.path.join(self.repo, "a.txt"), "staged\n")
        sh(self.repo, "git", "add", "a.txt")
        write(os.path.join(self.repo, "a.txt"), "one\n")
        before = self._index().read_bytes()
        saved = runner.snapshot(self.repo, self.repo, 5, 12, "main")
        self.assertEqual((saved["ahead"], saved["ref"]), (0, None))
        self.assertEqual(saved["head_sha"], sh(self.repo, "git", "rev-parse", "HEAD"))
        self.assertEqual(saved["index_ref"], "mahler/snapshot/12-run5-index")
        self.assertEqual(self._remote_refs(), [saved["index_ref"]])
        self.assertEqual(sh(self.remote, "git", "rev-parse", saved["index_ref"]),
                         saved["index_sha"])
        self.assertEqual(self._blob(saved["index_ref"], "a.txt"), b"staged\n")
        self.assertNotIn("index_failed", saved)
        # The worktree and its index are as the run left them, and no copy stays behind.
        self.assertEqual(self._index().read_bytes(), before)
        self.assertEqual(sh(self.repo, "git", "show", ":a.txt"), "staged")
        self.assertEqual(Path(self.repo, "a.txt").read_text(), "one\n")
        self.assertEqual(os.listdir(os.path.join(self.runs, "5")), [])

    def test_staged_and_working_versions_are_both_saved_exactly(self):
        versions = {"a.txt": (b"staged\r\n  \n", b"working\n\n"),
                    "blob.bin": (bytes(range(256)), bytes(reversed(range(256)))),
                    "gone.txt": (b"staged, then deleted\n", None),
                    "only-files.txt": (None, b"never staged\n")}
        for rel, (staged, _) in versions.items():
            if staged is not None:
                Path(self.repo, rel).write_bytes(staged)
        sh(self.repo, "git", "add", "-A")
        for rel, (_, working) in versions.items():
            if working is None:
                os.remove(os.path.join(self.repo, rel))
            else:
                Path(self.repo, rel).write_bytes(working)
        before = self._index().read_bytes()
        saved = runner.snapshot(self.repo, self.repo, 5, 12, "main")
        self.assertEqual((saved["ref"], saved["ahead"]), ("mahler/snapshot/12-run5", 1))
        for rel, (staged, working) in versions.items():
            with self.subTest(rel=rel):
                self.assertEqual(self._blob(saved["index_ref"], rel), staged)
                self.assertEqual(self._blob(saved["ref"], rel), working)
        self.assertEqual(sh(self.remote, "git", "rev-parse", saved["ref"]), saved["head_sha"])
        self.assertEqual(self._index().read_bytes(), before)

    def test_index_ref_is_only_for_staged_changes_of_their_own(self):
        """Nothing staged, or the same thing staged as in the files, is one version."""
        write(os.path.join(self.repo, "a.txt"), "two\n")
        write(os.path.join(self.repo, "new.txt"), "new\n")
        for stage in (("status",), ("add", "-N", "new.txt"), ("add", "-A")):
            with self.subTest(stage=stage):
                sh(self.repo, "git", *stage)
                saved = runner.snapshot(self.repo, self.repo, 5, 12, "main")
                self.assertNotIn("index_ref", saved)
                self.assertEqual(self._remote_refs(), [saved["ref"]])
                self.assertEqual(self._blob(saved["ref"], "new.txt"), b"new\n")
                # HEAD, the staged version when nothing is staged, came along as the parent.
                self.assertEqual(sh(self.remote, "git", "show", f"{saved['ref']}^:a.txt"), "one")

    def test_both_versions_keep_suppressed_lessons(self):
        rel = self._load_snapshot_lesson()
        (Path(self.runs) / "5" / "lessons-suppressed").write_text(".agents/skills/lesson-a\n")
        lesson = self._blob("main", rel)
        for drop_entry in (False, True):
            with self.subTest(drop_entry=drop_entry):
                if drop_entry:          # the run staged the deletion D44 hides
                    sh(self.repo, "git", "update-index", "--force-remove", rel)
                write(os.path.join(self.repo, "a.txt"), "staged\n")
                sh(self.repo, "git", "add", "a.txt")
                write(os.path.join(self.repo, "a.txt"), "working\n")
                before = self._index().read_bytes()
                saved = runner.snapshot(self.repo, self.repo, 5, 12, "main")
                self.assertEqual(self._blob(saved["index_ref"], "a.txt"), b"staged\n")
                self.assertEqual(self._blob(saved["ref"], "a.txt"), b"working\n")
                for ref in (saved["ref"], saved["index_ref"]):
                    self.assertEqual(self._blob(ref, rel), lesson)
                self.assertEqual(self._index().read_bytes(), before)
                self.assertFalse((Path(self.repo) / rel).exists())

    def test_force_added_ignored_file_keeps_both_versions(self):
        write(os.path.join(self.repo, ".gitignore"), "*.out\n")
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", "ignore")
        write(os.path.join(self.repo, "kept.out"), "staged\n")
        write(os.path.join(self.repo, "junk.out"), "ignored\n")
        sh(self.repo, "git", "add", "-f", "kept.out")
        write(os.path.join(self.repo, "kept.out"), "working\n")
        saved = runner.snapshot(self.repo, self.repo, 5, 12, "main")
        self.assertEqual(self._blob(saved["index_ref"], "kept.out"), b"staged\n")
        self.assertEqual(self._blob(saved["ref"], "kept.out"), b"working\n")
        self.assertIsNone(self._blob(saved["ref"], "junk.out"))

    def _conflict(self):
        sh(self.repo, "git", "checkout", "-qb", "other")
        write(os.path.join(self.repo, "a.txt"), "theirs\n")
        sh(self.repo, "git", "commit", "-qam", "theirs")
        sh(self.repo, "git", "checkout", "-q", "main")
        write(os.path.join(self.repo, "a.txt"), "ours\n")
        sh(self.repo, "git", "commit", "-qam", "ours")
        sh(self.repo, "git", "push", "-q", "origin", "main")
        with self.assertRaises(subprocess.CalledProcessError):
            sh(self.repo, "git", "merge", "other")
        return sh(self.repo, "git", "ls-files", "-u")

    def test_unresolved_conflict_still_saves_the_files_and_reports_the_index(self):
        unmerged = self._conflict()
        self.assertTrue(unmerged)
        before = self._index().read_bytes()
        saved = runner.snapshot(self.repo, self.repo, 5, 12, "main")
        self.assertIs(saved["index_failed"], True)
        self.assertNotIn("index_ref", saved)
        self.assertEqual((saved["ahead"], self._remote_refs()), (1, [saved["ref"]]))
        self.assertIn(b"<<<<<<<", self._blob(saved["ref"], "a.txt"))
        self.assertEqual(self._index().read_bytes(), before)
        self.assertEqual(sh(self.repo, "git", "ls-files", "-u"), unmerged)

    def test_conflict_with_restored_files_is_not_mistaken_for_nothing_new(self):
        self._conflict()
        write(os.path.join(self.repo, "a.txt"), "ours\n")
        saved = runner.snapshot(self.repo, self.repo, 5, 12, "main")
        self.assertEqual((saved["ahead"], saved["ref"], saved["index_failed"]), (0, None, True))
        self.assertEqual(self._remote_refs(), [])

    def test_unreadable_index_copy_still_saves_the_files(self):
        write(os.path.join(self.repo, "a.txt"), "working\n")
        with mock.patch.object(runner, "_copy_regular", side_effect=PermissionError("denied")):
            saved = runner.snapshot(self.repo, self.repo, 5, 12, "main")
        self.assertIs(saved["index_failed"], True)
        self.assertEqual(self._blob(saved["ref"], "a.txt"), b"working\n")

    def test_stall_while_reading_the_index_is_a_stalled_snapshot(self):
        """The shared deadline covers the index too, and a killed git's lock is cleared."""
        write(os.path.join(self.repo, "a.txt"), "working\n")
        real = runner.git

        def stall(repo, *args, **kw):
            if args[0] == "write-tree":
                for name in ("snapshot.index.lock", "staged.index.lock"):
                    write(os.path.join(self.runs, "5", name), "")
                raise runner._FsTimeout("write-tree", repo, 1)
            return real(repo, *args, **kw)
        with mock.patch.object(runner, "git", side_effect=stall), \
                self.assertRaises(runner._FsTimeout):
            runner.snapshot(self.repo, self.repo, 5, 12, "main")
        self.assertEqual(os.listdir(os.path.join(self.runs, "5")), [])
        self.assertEqual(runner.snapshot(self.repo, self.repo, 5, 12, "main")["ahead"], 1)


class CatchUpTests(unittest.TestCase):
    """Resumed work starts on current base (DESIGN D19, mahler#27)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.remote = os.path.join(t, "remote.git")
        self.repo = os.path.join(t, "repo")
        sh(t, "git", "init", "-q", "--bare", "-b", "main", self.remote)
        sh(t, "git", "clone", "-q", self.remote, self.repo)
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            sh(self.repo, "git", "config", k, v)
        self.commit("a.txt", "one\n", "init")
        sh(self.repo, "git", "push", "-q", "origin", "main")
        # an earlier run's saved work on the item's branch...
        sh(self.repo, "git", "checkout", "-qb", "mahler/7-x")
        self.commit("a.txt", "one\nitem seven\n", "item work")
        sh(self.repo, "git", "push", "-q", "origin", "mahler/7-x")
        self.old = sh(self.repo, "git", "rev-parse", "HEAD")
        sh(self.repo, "git", "checkout", "-q", "main")
        self.wt = os.path.join(t, "wt")

    def tearDown(self):
        self.tmp.cleanup()

    def commit(self, name, text, msg):
        write(os.path.join(self.repo, name), text)
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", msg)

    def main_moves(self, name, text):
        """...and then main moves on without it."""
        self.commit(name, text, "someone else's change")
        sh(self.repo, "git", "push", "-q", "origin", "main")
        sh(self.repo, "git", "fetch", "-q", "origin")
        sh(self.repo, "git", "worktree", "add", "-q", "-B", "mahler/7-x", self.wt,
           "origin/mahler/7-x")

    def test_saved_work_is_replayed_onto_current_main(self):
        self.main_moves("b.txt", "unrelated\n")
        self.assertIsNone(runner.catch_up(self.wt, "mahler/7-x", "main", 7, 9))
        tip = sh(self.remote, "git", "rev-parse", "mahler/7-x")
        self.assertEqual(tip, sh(self.wt, "git", "rev-parse", "HEAD"))
        sh(self.remote, "git", "merge-base", "--is-ancestor", "main", "mahler/7-x")
        self.assertEqual(sh(self.wt, "git", "show", "HEAD:a.txt"), "one\nitem seven")
        self.assertEqual(sh(self.wt, "git", "show", "HEAD:b.txt"), "unrelated")

    def test_work_already_on_main_drops_the_branch(self):
        self.main_moves("a.txt", "one\nitem seven\n")          # the same change landed
        self.assertIsNone(runner.catch_up(self.wt, "mahler/7-x", "main", 7, 9))
        self.assertEqual(sh(self.wt, "git", "rev-parse", "HEAD"),
                         sh(self.remote, "git", "rev-parse", "main"))
        self.assertEqual(sh(self.remote, "git", "branch", "--list", "mahler/7-x"), "")

    def test_work_that_no_longer_applies_starts_fresh_and_is_kept(self):
        self.main_moves("a.txt", "one\nsomething else\n")
        kept = runner.catch_up(self.wt, "mahler/7-x", "main", 7, 9)
        self.assertEqual(kept, "mahler/snapshot/7-stale-run9")
        self.assertEqual(sh(self.remote, "git", "rev-parse", kept), self.old)
        main = sh(self.remote, "git", "rev-parse", "main")
        self.assertEqual(sh(self.wt, "git", "rev-parse", "HEAD"), main)
        # a head at main's tip would read as merged on an open PR: the branch is dropped
        self.assertEqual(sh(self.remote, "git", "branch", "--list", "mahler/7-x"), "")
        self.assertEqual(sh(self.wt, "git", "status", "--porcelain"), "")
        # the agent can read the old work from its worktree, as the prompt says
        self.assertIn("item work", sh(self.wt, "git", "log", f"origin/main..origin/{kept}"))

    def test_pushes_carry_the_given_account_env(self):
        self.main_moves("b.txt", "unrelated\n")
        account_env = dict(os.environ, GH_CONFIG_DIR=os.path.expanduser("~/.config/gh-work"))
        with mock.patch.object(runner, "git", wraps=runner.git) as git:
            runner.catch_up(self.wt, "mahler/7-x", "main", 7, 9, env=account_env)
        pushes = [c for c in git.call_args_list if c.args[1] == "push"]
        self.assertTrue(pushes)
        for push in pushes:
            self.assertEqual(push.kwargs["env"]["GH_CONFIG_DIR"],
                             os.path.expanduser("~/.config/gh-work"))


class StagedRecoveryTests(unittest.TestCase):
    """A build or fix run gets back both versions an earlier run left: the staged one
    in its index, the working one in its files (DESIGN D9, mahler#2361)."""

    BINARY = bytes(range(256))
    TEXT = "".join(f"line {n}\n" for n in range(20))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t = self.tmp = tmp.name
        self.remote, self.repo = os.path.join(t, "remote.git"), os.path.join(t, "repo")
        sh(t, "git", "init", "-q", "--bare", "-b", "main", self.remote)
        sh(t, "git", "clone", "-q", self.remote, self.repo)
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            sh(self.repo, "git", "config", k, v)
        write(os.path.join(self.repo, "a.txt"), self.TEXT)
        Path(self.repo, "blob.bin").write_bytes(self.BINARY)
        self.base_commit("init")
        self.enterContext(mock.patch.object(config, "RUNS_DIR", os.path.join(t, "runs")))
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        self.lines = []
        policy = {"path": self.repo, "repo": "acme/x", "base": "main", "link": [],
                  "account": "work", "worktree_root": os.path.join(t, "worktrees"), "rules": "",
                  "run_timeout_minutes": 60}
        self.ctx = SimpleNamespace(
            cfg={"platforms": {"p": {"account": "work", "kind": "claude"}},
                 "accounts": {"work": {"env": {}}}},
            policy=lambda project: policy, led=self.led, say=self.lines.append)
        self.item = {"number": 3, "title": "t", "branch": None}

    def base_commit(self, msg):
        sh(self.repo, "git", "add", "-A")
        sh(self.repo, "git", "commit", "-qm", msg)
        sh(self.repo, "git", "push", "-q", "origin", "main")

    def prepare(self, run_id, role="build", epoch=None):
        current = self.led.lease("acme", 3)
        if current and current["run_id"] != run_id:
            self.led.release("acme", 3, holder=current["holder"], epoch=current["epoch"],
                             lease_only=True)
        lease, _ = self.led.claim("acme", 3, f"run:{run_id}", "auto", 60,
                                  run_id=run_id, capacity=False)
        return runner.prepare(self.ctx, "acme", self.item, role, "p", run_id,
                              epoch=epoch if epoch is not None else lease["epoch"])

    def edit(self, old, new):
        return self.TEXT.replace(old + "\n", new + "\n").encode()

    def leave(self, prep, run_id, staged, working):
        """The run stages one version, leaves another in its files, is saved, and its
        worktree goes. -> what snapshot returned."""
        wt = prep["worktree"]
        for version, stage in ((staged, True), (working, False)):
            for rel, data in version.items():
                path = Path(wt, rel)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                if stage:
                    sh(wt, "git", "add", "-f", rel)
        saved = runner.snapshot(self.repo, wt, run_id, 3, "main")
        runner.remove_worktree(self.repo, wt, prep["branch"],
                               self.ctx.policy("acme")["worktree_root"])
        self.assertFalse(os.path.exists(wt))
        self.item["branch"] = saved["ref"]
        self.record = json.dumps({"ref": saved["index_ref"], "work_sha": saved["head_sha"]})
        self.led.set_kv("handoff_index:acme#3", self.record)
        return saved

    def staged(self, wt, rel):
        return subprocess.run(["git", "-C", wt, "cat-file", "blob", f":{rel}"],
                              check=True, capture_output=True).stdout

    def assert_skipped(self, prep, why):
        """The index is HEAD's, and everything needed to recover later is still there."""
        self.assertIsNone(prep["index_ref"])
        self.assertEqual(sh(prep["worktree"], "git", "status", "--porcelain"), "")
        self.assertEqual(self.led.get_kv("handoff_index:acme#3"), self.record)
        sh(self.remote, "git", "rev-parse", "--verify", json.loads(self.record)["ref"])
        self.assertIn(why, "\n".join(self.lines))

    def test_build_recovers_both_versions_on_a_moved_base(self):
        staged = {"a.txt": self.edit("line 3", "staged \t"), "blob.bin": self.BINARY[::-1],
                  "crlf.txt": b"one\r\ntwo\r\n\r\n"}
        working = {"a.txt": self.edit("line 3", "working"), "blob.bin": b"\0working\0",
                   "crlf.txt": b"one\ntwo"}
        self.leave(self.prepare(1), 1, staged, working)
        write(os.path.join(self.repo, "b.txt"), "someone else\n")
        self.base_commit("base moves")
        # Whatever this machine's git prints or repairs must not change the patch.
        for key, value in (("diff.noprefix", "true"), ("diff.external", "false"),
                           ("diff.renames", "copies"), ("color.ui", "always"),
                           ("apply.whitespace", "fix")):
            sh(self.repo, "git", "config", key, value)
        prep = self.prepare(2)
        wt = prep["worktree"]
        self.assertTrue(prep["replayed"])
        self.assertIsNone(prep["kept"])
        self.assertEqual(prep["index_ref"], "mahler/snapshot/3-run1-index")
        for rel in staged:
            with self.subTest(rel=rel):
                self.assertEqual(self.staged(wt, rel), staged[rel])
                self.assertEqual(Path(wt, rel).read_bytes(), working[rel])
        self.assertEqual(Path(wt, "b.txt").read_text(), "someone else\n")
        self.assertEqual(self.led.get_kv("launch_index:2"), sh(wt, "git", "write-tree"))
        self.assertEqual(json.loads(self.led.get_kv("handoff_index:acme#3")),
                         {**json.loads(self.record), "replayed_sha": prep["head_sha"]})
        self.assertEqual(sorted(os.listdir(prep["run_dir"])), ["lessons-suppressed"])

    def test_replayed_sha_is_written_when_lease_epoch_matches(self):
        self.leave(self.prepare(1), 1, {"a.txt": self.edit("line 3", "staged")},
                   {"a.txt": self.edit("line 3", "working")})
        write(os.path.join(self.repo, "b.txt"), "someone else\n")
        self.base_commit("base moves")
        prep = self.prepare(2)
        self.assertTrue(prep["replayed"])
        self.assertEqual(json.loads(self.led.get_kv("handoff_index:acme#3")),
                         {**json.loads(self.record), "replayed_sha": prep["head_sha"]})

    def test_replayed_sha_is_not_written_after_lease_epoch_changes(self):
        self.leave(self.prepare(1), 1, {"a.txt": self.edit("line 3", "staged")},
                   {"a.txt": self.edit("line 3", "working")})
        write(os.path.join(self.repo, "b.txt"), "someone else\n")
        self.base_commit("base moves")
        prep = self.prepare(2, epoch=7)
        self.assertTrue(prep["replayed"])
        self.assertEqual(self.led.get_kv("handoff_index:acme#3"), self.record)

    def test_replayed_sha_update_aborts_after_lease_disappears(self):
        self.leave(self.prepare(1), 1, {"a.txt": self.edit("line 3", "staged")},
                   {"a.txt": self.edit("line 3", "working")})
        write(os.path.join(self.repo, "b.txt"), "someone else\n")
        self.base_commit("base moves")
        def release_lease(*args, **kwargs):
            current = self.led.lease("acme", 3)
            self.led.release("acme", 3, holder=current["holder"], epoch=current["epoch"],
                             lease_only=True)
            return None

        with mock.patch.object(runner, "catch_up", side_effect=release_lease):
            with self.assertRaises(runner.GitError):
                self.prepare(2, epoch=7)
        self.assertEqual(self.led.get_kv("handoff_index:acme#3"), self.record)

    def test_replayed_sha_update_aborts_after_lease_takeover(self):
        self.leave(self.prepare(1), 1, {"a.txt": self.edit("line 3", "staged")},
                   {"a.txt": self.edit("line 3", "working")})
        write(os.path.join(self.repo, "b.txt"), "someone else\n")
        self.base_commit("base moves")

        def takeover(*args, **kwargs):
            self.led.claim("acme", 3, "interactive:owner", "interactive", 60,
                           run_id=99, steal=True, capacity=False)
            return None

        with mock.patch.object(runner, "catch_up", side_effect=takeover):
            with self.assertRaises(runner.GitError):
                self.prepare(2)
        self.assertEqual(self.led.get_kv("handoff_index:acme#3"), self.record)

    def test_staged_only_work_is_recovered_onto_a_moved_base(self):
        staged = self.edit("line 3", "staged")
        saved = self.leave(self.prepare(1), 1, {"a.txt": staged}, {"a.txt": self.TEXT.encode()})
        self.assertEqual((saved["ahead"], self.item["branch"]), (0, None))
        write(os.path.join(self.repo, "b.txt"), "someone else\n")
        self.base_commit("base moves")
        prep = self.prepare(2)
        self.assertFalse(prep["replayed"])
        self.assertEqual(prep["index_ref"], saved["index_ref"])
        self.assertEqual(self.staged(prep["worktree"], "a.txt"), staged)
        self.assertEqual(Path(prep["worktree"], "a.txt").read_text(), self.TEXT)
        self.assertEqual(sh(prep["worktree"], "git", "status", "--porcelain"), "MM a.txt")

    def test_fix_recovers_both_versions_on_its_pr_head(self):
        self.leave(self.prepare(1), 1, {"a.txt": self.edit("line 3", "staged")},
                   {"a.txt": self.edit("line 3", "working")})
        prep = self.prepare(2, role="fix")
        self.assertEqual(self.staged(prep["worktree"], "a.txt"), self.edit("line 3", "staged"))
        self.assertEqual(Path(prep["worktree"], "a.txt").read_bytes(),
                         self.edit("line 3", "working"))

    def test_prompt_tells_build_and_fix_what_their_index_holds(self):
        self.leave(self.prepare(1), 1, {"a.txt": b"staged\n"}, {"a.txt": b"working\n"})
        prep = self.prepare(2)
        self.ctx.gh = mock.Mock(side_effect=RuntimeError("no GitHub in tests"))
        with mock.patch.object(prompt, "issue_context", return_value=""), \
                mock.patch.object(prompt, "ci_handoff", return_value=""):
            for role in ("build", "fix"):
                with self.subTest(role=role):
                    text = prompt.build(self.ctx, "acme", self.item, role, "p", prep)
                    self.assertIn(prep["index_ref"], text)
                    text = prompt.build(self.ctx, "acme", self.item, role, "p",
                                        {**prep, "index_ref": None})
                    self.assertNotIn("mahler/snapshot/3-run1-index", text)

    def test_other_roles_never_get_the_staged_version(self):
        self.leave(self.prepare(1), 1, {"a.txt": b"staged\n"}, {"a.txt": b"working\n"})
        self.item["pr"] = 8
        for run_id, role in enumerate(("sort", "review", "plan-check", "design"), 2):
            with self.subTest(role=role):
                self.assert_skipped(self.prepare(run_id, role=role), "")

    def test_diverged_branch_skips_recovery(self):
        self.leave(self.prepare(1), 1, {"a.txt": b"staged\n"}, {"a.txt": b"working\n"})
        sh(self.repo, "git", "checkout", "-qb", "mahler/3-t")
        write(os.path.join(self.repo, "c.txt"), "other work\n")
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", "other work")
        sh(self.repo, "git", "push", "-q", "origin", "mahler/3-t")
        sh(self.repo, "git", "checkout", "-q", "main")
        sh(self.repo, "git", "branch", "-qD", "mahler/3-t")
        prep = self.prepare(2)
        self.assertTrue(Path(prep["worktree"], "c.txt").exists())
        self.assert_skipped(prep, "starts from other work")

    def test_saved_work_dropped_for_base_skips_recovery(self):
        self.leave(self.prepare(1), 1, {"a.txt": self.edit("line 3", "staged")},
                   {"a.txt": self.edit("line 3", "working")})
        Path(self.repo, "a.txt").write_bytes(self.edit("line 3", "base rewrote it"))
        self.base_commit("base conflicts")
        prep = self.prepare(2)
        self.assertEqual(prep["kept"], "mahler/snapshot/3-stale-run2")
        self.assert_skipped(prep, "no longer applies to base")

    def test_staged_version_that_no_longer_applies_leaves_the_index_alone(self):
        """All or nothing: the file that would still apply isn't staged either."""
        self.leave(self.prepare(1), 1,
                   {"a.txt": self.edit("line 3", "staged"), "blob.bin": b"\0staged\0"},
                   {"a.txt": self.TEXT.encode(), "blob.bin": self.BINARY})
        Path(self.repo, "a.txt").write_bytes(self.edit("line 3", "base rewrote it"))
        self.base_commit("base conflicts")
        self.assert_skipped(self.prepare(2), "patch does not apply")

    def test_unusable_record_or_missing_ref_does_not_stop_the_launch(self):
        self.leave(self.prepare(1), 1, {"a.txt": b"staged\n"}, {"a.txt": b"working\n"})
        good = json.loads(self.record)
        for run_id, raw in enumerate(("not json", "[]", json.dumps({**good, "ref": "main"}),
                                      json.dumps({**good, "work_sha": "--output=x"}),
                                      json.dumps({**good, "work_sha": "0" * 40})), 2):
            with self.subTest(raw=raw):
                self.led.set_kv("handoff_index:acme#3", raw)
                self.assertIsNone(self.prepare(run_id)["index_ref"])
                self.assertEqual(self.led.get_kv("handoff_index:acme#3"), raw)
        self.led.set_kv("handoff_index:acme#3", self.record)
        sh(self.remote, "git", "update-ref", "-d", f"refs/heads/{good['ref']}")
        prep = self.prepare(9)
        self.assertIsNone(prep["index_ref"])
        self.assertEqual(sh(prep["worktree"], "git", "status", "--porcelain"), "")
        self.assertEqual(self.led.get_kv("handoff_index:acme#3"), self.record)

    def test_stalled_recovery_fails_the_launch_and_keeps_the_record(self):
        self.leave(self.prepare(1), 1, {"a.txt": b"staged\n"}, {"a.txt": b"working\n"})
        real = runner.git

        def stall(repo, *args, **kw):
            if args[0] == "apply":
                raise runner._FsTimeout("apply", repo, 120)
            return real(repo, *args, **kw)
        write(os.path.join(self.repo, "b.txt"), "someone else\n")
        self.base_commit("base moves")
        with mock.patch.object(runner, "git", side_effect=stall), \
                self.assertRaises(runner._FsTimeout):
            self.prepare(2)
        # The stalled launch had already pushed its replay, where the next one starts.
        replay = sh(self.remote, "git", "rev-parse", "mahler/3-t")
        self.assertEqual(json.loads(self.led.get_kv("handoff_index:acme#3")),
                         {**json.loads(self.record), "replayed_sha": replay})
        prep = self.prepare(3)
        self.assertEqual(prep["head_sha"], replay)
        self.assertEqual(self.staged(prep["worktree"], "a.txt"), b"staged\n")
        self.assertEqual(Path(prep["worktree"], "a.txt").read_bytes(), b"working\n")

    def test_suppressed_lesson_survives_recovery_and_the_next_snapshot(self):
        """The staged version predates a new lesson the files have. Putting it back must
        not turn D44's hidden removal of that lesson into a staged deletion."""
        rel = ".agents/skills/lesson-new/SKILL.md"
        self.leave(self.prepare(1), 1, {"a.txt": self.edit("line 3", "staged")},
                   {"a.txt": self.edit("line 3", "working"), rel: b"branch-local\n"})
        prep = self.prepare(2)
        wt = prep["worktree"]
        self.assertEqual(prep["lessons"]["suppressed"], [".agents/skills/lesson-new"])
        self.assertEqual(self.staged(wt, "a.txt"), self.edit("line 3", "staged"))
        self.assertFalse(Path(wt, rel).exists())
        self.assertEqual(self.staged(wt, rel), b"branch-local\n")
        self.assertEqual(sh(wt, "git", "ls-files", "-v", "--", rel), f"S {rel}")
        self.assertEqual(sh(wt, "git", "status", "--porcelain"), "MM a.txt")
        saved = runner.snapshot(self.repo, wt, 2, 3, "main")
        for ref in (saved["ref"], saved["index_ref"]):
            self.assertEqual(sh(self.remote, "git", "show", f"{ref}:{rel}"), "branch-local")


class ParsingTests(unittest.TestCase):
    def test_commands(self):
        self.assertEqual(parse_command("/mahler go"), ("go", None))
        self.assertEqual(parse_command("thanks!\n/mahler platform agy-gemini"),
                         ("platform", "agy-gemini"))
        self.assertIsNone(parse_command("just a reply"))

    def test_depends(self):
        self.assertEqual(depends_of("Blah\nDepends on: #3, #7\n"), [3, 7])
        self.assertEqual(depends_of(None), [])

    def test_qualified_dependencies_preserve_repository(self):
        expected = [3, {"repo": "mkny13/groundwork", "number": 125},
                    {"repo": "couch-tour", "number": 258}, 7]
        for prefix in ("", "> "):
            with self.subTest(prefix=prefix):
                self.assertEqual(depends_of(
                    prefix + "Depends on: #3, mkny13/groundwork#125, "
                    "`couch-tour#258`, #7\n"), expected)

    def test_depends_inside_a_blockquote(self):
        # a "Depends on:" line quoted under "> **Original request:**" must
        # still parse — same class of bug as part_of's blockquote handling
        self.assertEqual(
            depends_of("> **Original request:**\n> Depends on: #3, #7\n"), [3, 7])

    def test_slug(self):
        self.assertEqual(runner.slug("Add dark mode (Settings)!"), "add-dark-mode-settings")

    def test_slug_of_empty_title_falls_back_to_item(self):
        self.assertEqual(runner.slug(""), "item")
        self.assertEqual(runner.slug(None), "item")
        self.assertEqual(runner.slug("!!!"), "item")     # nothing survives the strip

    def test_slug_drops_non_ascii(self):
        self.assertEqual(runner.slug("Fix café préférence — now"),
                         "fix-caf-pr-f-rence-now")

    def test_slug_is_truncated_to_n_chars(self):
        self.assertEqual(runner.slug("a" * 45), "a" * 40)

    def test_slug_cut_never_ends_in_a_hyphen(self):
        self.assertEqual(runner.slug("ab cd", n=3), "ab")     # "ab-"[:3].rstrip("-")

    def test_slug_of_already_hyphenated_title_is_unchanged(self):
        self.assertEqual(runner.slug("already-hyphenated-title"), "already-hyphenated-title")


class ExitCodeTests(unittest.TestCase):
    def test_normal_exit_code_is_an_int(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "exit")
            write(path, "0\n")
            self.assertEqual(runner.exit_code({"status_path": path}), 0)
            write(path, "137\n")
            self.assertEqual(runner.exit_code({"status_path": path}), 137)

    def test_missing_status_file_is_none(self):
        self.assertIsNone(runner.exit_code({"status_path": "/nonexistent/path/exit"}))

    def test_non_numeric_content_is_none(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "exit")
            write(path, "not a number\n")
            self.assertIsNone(runner.exit_code({"status_path": path}))


class CommitsAheadTests(unittest.TestCase):
    def test_missing_worktree_is_zero(self):
        self.assertEqual(runner.commits_ahead("/nonexistent/worktree", "main"), 0)

    def test_empty_worktree_path_is_zero(self):
        self.assertEqual(runner.commits_ahead(None, "main"), 0)
        self.assertEqual(runner.commits_ahead("", "main"), 0)


class PromptRenderTests(unittest.TestCase):
    """prompt.render (mahler#70 split runner and prompt apart): string.Template's
    safe_substitute leaves an unrecognized escape or a missing key untouched
    rather than raising — the recipes rely on that contract."""

    def render(self, text, **vars):
        with tempfile.TemporaryDirectory() as d:
            write(os.path.join(d, "t.md"), text)
            with mock.patch.object(prompt, "RECIPES", d):
                return prompt.render("t", **vars)

    def test_double_dollar_is_an_escaped_literal_dollar(self):
        self.assertEqual(self.render("cost: $$5 for ${name}", name="x"), "cost: $5 for x")

    def test_missing_key_is_left_as_the_literal_placeholder(self):
        self.assertEqual(self.render("hello ${missing}, ${present}", present="you"),
                         "hello ${missing}, you")


class SetupTailTests(unittest.TestCase):
    def test_setup_tail_reads_the_last_lines(self):
        with tempfile.TemporaryDirectory() as d:
            run = {"log_path": os.path.join(d, "agent.log")}
            self.assertEqual(runner.setup_tail(run), "")
            with open(os.path.join(d, "setup.log"), "w") as fh:
                fh.write("\n".join(f"line{i}" for i in range(30)))
            tail = runner.setup_tail(run)
            self.assertEqual(tail.splitlines()[0], "line10")
            self.assertEqual(len(tail.splitlines()), 20)
            self.assertEqual(runner.setup_tail(run, lines=2), "line28\nline29")


class RemoveWorktreeTests(unittest.TestCase):
    """DESIGN D12: rm -rf must never stray outside the worktree root."""

    def test_removes_a_worktree_inside_root(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "worktrees")
            wt = os.path.join(root, "proj", "1-run1")
            os.makedirs(wt)
            with mock.patch.object(runner, "git") as git:
                runner.remove_worktree("/repo", wt, "mahler/1-x", root=root)
            self.assertFalse(os.path.isdir(wt))
            git.assert_any_call("/repo", "worktree", "remove", "--force", wt, check=False)
            git.assert_any_call("/repo", "worktree", "prune", check=False)
            git.assert_any_call("/repo", "branch", "-D", "mahler/1-x", check=False)

    def test_refuses_a_sibling_directory_sharing_only_a_string_prefix(self):
        # root=".../worktrees", wt=".../worktrees-evil/x" — a bare startswith()
        # would wrongly treat this as "inside" root and delete it.
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "worktrees")
            evil = os.path.join(d, "worktrees-evil", "x")
            os.makedirs(evil)
            with mock.patch.object(runner, "git") as git:
                runner.remove_worktree("/repo", evil, root=root)
            self.assertTrue(os.path.isdir(evil))    # untouched
            self.assertNotIn(
                mock.call("/repo", "worktree", "remove", "--force", evil, check=False),
                git.call_args_list)
            git.assert_any_call("/repo", "worktree", "prune", check=False)

    def test_refuses_a_path_that_escapes_through_a_symlinked_ancestor(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "worktrees")
            outside = os.path.join(d, "outside")
            escaped = os.path.join(outside, "1-run1")
            os.makedirs(root)
            os.makedirs(escaped)
            os.symlink(outside, os.path.join(root, "project"))
            apparent = os.path.join(root, "project", "1-run1")
            with mock.patch.object(runner, "git") as git:
                runner.remove_worktree("/repo", apparent, root=root)
            self.assertTrue(os.path.isdir(escaped))
            self.assertNotIn(
                mock.call("/repo", "worktree", "remove", "--force", apparent,
                          check=False), git.call_args_list)
            git.assert_called_once_with("/repo", "worktree", "prune", check=False)

    def test_missing_worktree_is_a_noop_but_still_prunes(self):
        with mock.patch.object(runner, "git") as git:
            runner.remove_worktree("/repo", None, root="/tmp/nonexistent-mahler-root")
        git.assert_called_once_with("/repo", "worktree", "prune", check=False)


class PlatformLaunchTests(unittest.TestCase):
    def test_codex_launch_keeps_worktree_and_lease_fencing(self):
        with tempfile.TemporaryDirectory() as d:
            runs = os.path.join(d, "runs")
            repo = os.path.join(d, "repo")
            remote = os.path.join(d, "remote.git")
            worktrees = os.path.join(d, "worktrees")
            os.makedirs(repo)
            sh(d, "git", "init", "-q", "--bare", "-b", "main", remote)
            sh(d, "git", "clone", "-q", remote, repo)
            for k, v in (("user.email", "t@t"), ("user.name", "t")):
                sh(repo, "git", "config", k, v)
            sh(repo, "git", "commit", "--allow-empty", "-qm", "init")
            sh(repo, "git", "push", "-q", "origin", "main")
            policy = {
                "path": repo, "repo": "x/y", "base": "main", "link": [],
                "rules": "", "run_timeout_minutes": 60,
                "worktree_root": worktrees,
            }
            ctx = SimpleNamespace(
                cfg={"platforms": {"codex": {"kind": "codex", "model": "codex"}}},
                policy=lambda project: policy,
            )
            item = {"number": 157, "title": "Add Codex", "branch": None}

            # Mock Popen only for the agent launch (which uses /bin/sh -c),
            # let subprocess.run (used by git) work normally
            real_popen = subprocess.Popen
            def popen_side_effect(args, **kwargs):
                if args and args[0] == "/bin/sh" and args[1] == "-c":
                    return SimpleNamespace(pid=321)
                return real_popen(args, **kwargs)

            with mock.patch.object(config, "RUNS_DIR", runs), \
                    mock.patch.object(runner.sys, "platform", "linux"), \
                    mock.patch.object(runner.platforms, "argv_for",
                                      return_value=["/usr/bin/true"]) as argv_for, \
                    mock.patch.object(runner.subprocess, "Popen",
                                      side_effect=popen_side_effect) as popen:
                prep = runner.prepare(ctx, "mahler", item, "build", "codex", 9)
                launched = runner.launch(ctx, "mahler", item, "build", "codex", 9, 4,
                                         "the prompt", prep)

            worktree = os.path.join(worktrees, "mahler", "157-run9")
            argv_for.assert_called_once_with(ctx.cfg["platforms"]["codex"], mock.ANY,
                                             worktree, "build", 60)
            self.assertEqual(popen.call_args.kwargs["cwd"], worktree)
            self.assertEqual(launched["worktree"], worktree)
            # Verify worktree was actually created and is a valid git worktree
            self.assertTrue(os.path.isdir(worktree))
            self.assertTrue(os.path.isfile(os.path.join(worktree, ".git")))
            # Verify hooks directory was created with pre-push hook
            hooks_dir = os.path.join(runs, "9", "hooks")
            self.assertTrue(os.path.isdir(hooks_dir))
            self.assertTrue(os.path.isfile(os.path.join(hooks_dir, "pre-push")))
            # Verify the hooks path is passed via GIT_CONFIG_VALUE_0
            env = popen.call_args.kwargs["env"]
            self.assertEqual(env["MAHLER_EPOCH"], "4")
            self.assertEqual(env["GIT_CONFIG_VALUE_0"], hooks_dir)


class ResumeLaunchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        self.conf = {"kind": "codex", "account": "work", "model": "chosen"}
        self.home = self.root / "account"
        self.cfg = {"platforms": {"work": self.conf}, "accounts": {
            "work": {"env": {"CODEX_HOME": str(self.home),
                             "CLAUDE_CONFIG_DIR": str(self.home),
                             "XDG_DATA_HOME": str(self.home), "MISTRAL_API_KEY": "test"}}}}
        self.ctx = SimpleNamespace(cfg=self.cfg, led=self.led, policy=lambda _: {
            "path": str(self.root), "account": "work", "run_timeout_minutes": 60})
        self.source = self.led.create_run(project="p", number=7, role="build",
            platform="work", epoch=2, status="ended", session_id="session-123")
        self.new = self.led.create_run(project="p", number=7, role="fix",
            platform="work", epoch=3, status="running")
        self.runs = self.root / "runs"
        self.run_dir = self.runs / str(self.new)
        self.run_dir.mkdir(parents=True)
        self.prep = dict(worktree=str(self.root / "new-wt"), run_dir=str(self.run_dir),
                         branch="mahler/pr-head", base_ref="origin/mahler/pr-head")
        self.item = dict(number=7, branch="mahler/pr-head")
        for patcher in (mock.patch.object(config, "RUNS_DIR", str(self.runs)),
                        mock.patch.object(runner, "fence_hooks", return_value="new-hooks"),
                        mock.patch.object(runner.platforms, "codex_exe", return_value="codex"),
                        mock.patch.object(runner.platforms, "vibe_exe", return_value="vibe")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def storage(self, relative):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n")
        return path

    def test_launch_records_exact_rendered_template_version(self):
        from mahler import prompt
        for role in ("sort", "build", "fix", "review", "design", "plan-check"):
            for claim in ((False, True) if role == "review" else (False,)):
                with self.subTest(role=role, claim=claim):
                    rendered = prompt.render(role, number=7, claim_mode=claim)
                    with mock.patch.object(runner, "spawn", return_value=123):
                        runner.launch(self.ctx, "p", self.item, role, "work", self.new, 3,
                                      rendered, self.prep)
                    self.assertEqual(
                        self.led.q1("SELECT recipe_sha FROM runs WHERE id=?", (self.new,))["recipe_sha"],
                        prompt.recipe_sha(role, claim))
        with mock.patch.object(runner, "spawn", return_value=123):
            runner.launch(self.ctx, "p", self.item, "fix", "work", self.new, 3,
                          "custom prompt without recipe", self.prep)
        self.assertIsNone(self.led.q1("SELECT recipe_sha FROM runs WHERE id=?", (self.new,))["recipe_sha"])

    def launch(self):
        return runner.launch(self.ctx, "p", self.item, "fix", "work", self.new, 3,
                             "Full current fix prompt: CI logs and review findings", self.prep,
                             resume_from=self.source)

    def test_resume_preserves_prompt_worktree_branch_and_new_fencing(self):
        self.storage("sessions/2026/10/07/rollout-session-123.jsonl")
        with mock.patch.object(runner, "spawn", return_value=123) as spawn:
            result = self.launch()
        argv, cwd, log, status = spawn.call_args.args
        self.assertEqual(cwd, self.prep["worktree"])
        self.assertEqual(result["branch"], "mahler/pr-head")
        self.assertEqual(log, str(self.run_dir / "agent.log"))
        self.assertEqual(status, str(self.run_dir / "exit"))
        self.assertEqual(argv[-2], "session-123")
        self.assertEqual(argv[-1], (self.run_dir / "prompt.md").read_text())
        env = spawn.call_args.kwargs["env"]
        self.assertEqual(env["CODEX_HOME"], str(self.home))
        self.assertEqual(env["MAHLER_RUN_ID"], str(self.new))
        self.assertEqual(env["MAHLER_EPOCH"], "3")
        self.assertEqual(env["MAHLER_PR_BODY_FILE"], str(self.run_dir / "pr-body.md"))
        self.assertEqual(env["MAHLER_ISSUE_DRAFTS_FILE"], str(self.run_dir / "issue-drafts.json"))
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "new-hooks")
        self.assertEqual(self.led.run(self.source)["epoch"], 2)

    def test_missing_storage_does_not_spawn_or_select_latest(self):
        with mock.patch.object(runner, "spawn") as spawn:
            with self.assertRaises(runner.ResumeUnsupported):
                self.launch()
        spawn.assert_not_called()

    def test_rejects_foreign_account_kind_item_and_missing_identity(self):
        self.storage("sessions/rollout-session-123.jsonl")
        self.cfg["platforms"]["other"] = {"kind": "codex", "account": "personal"}
        for changes in ({"platform": "other"}, {"project": "other"}, {"number": 8},
                        {"session_id": None}, {"session_id": " "},
                        {"session_id": "--last"}, {"status": "running"}):
            with self.subTest(changes=changes):
                self.led.update_run(self.source, platform="work", project="p", number=7,
                                    session_id="session-123", status="ended")
                self.led.update_run(self.source, **changes)
                with mock.patch.object(runner, "spawn") as spawn:
                    with self.assertRaises(runner.ResumeUnsupported):
                        self.launch()
                    spawn.assert_not_called()
        self.led.update_run(self.source, platform="other", status="ended")
        self.cfg["platforms"]["other"] = {"kind": "claude", "account": "work"}
        with self.assertRaises(runner.ResumeUnsupported):
            self.launch()

    def test_vibe_reuses_only_source_session_storage(self):
        self.conf["kind"] = "vibe"
        source_home = self.runs / str(self.source) / "vibe_home"
        logs = source_home / "logs/session"
        logs.mkdir(parents=True)
        (source_home / ".env").write_text("must not copy")
        (source_home / "config.toml").write_text("must not copy")
        with mock.patch.object(runner, "spawn", return_value=123) as spawn:
            self.launch()
        env = spawn.call_args.kwargs["env"]
        target = Path(env["VIBE_HOME"])
        self.assertEqual(target, self.run_dir / "vibe_home")
        self.assertEqual((target / "logs/session").resolve(), logs.resolve())
        self.assertFalse((target / ".env").exists())
        self.assertIn('chosen', (target / "config.toml").read_text())
        self.assertEqual(env["MAHLER_EPOCH"], "3")
        self.assertEqual(spawn.call_args.args[0][-2:], ["--resume", "session-123"])

    def test_vibe_missing_source_location_is_unsupported(self):
        self.conf["kind"] = "vibe"
        with mock.patch.object(runner, "spawn") as spawn:
            with self.assertRaises(runner.ResumeUnsupported):
                self.launch()
            spawn.assert_not_called()


class FenceHookTests(unittest.TestCase):
    def test_repository_hooks_path_is_shell_quoted(self):
        with tempfile.TemporaryDirectory() as d:
            marker = os.path.join(d, "injected")
            configured = f"hooks-$(touch {marker})"
            with mock.patch.object(runner, "git", return_value=configured), \
                    mock.patch.object(config, "MAHLER_BIN", "/usr/bin/true"):
                hooks = runner.fence_hooks("/repo", os.path.join(d, "run"))
            subprocess.run(["/bin/sh", os.path.join(hooks, "pre-push")],
                           env={**os.environ, "MAHLER_ISSUE": "594"}, check=True)
            self.assertFalse(os.path.exists(marker))


class PrepareAccountEnvTests(unittest.TestCase):
    """A work project's repo is fetched with its own git-hosting identity
    (D25/D26's gh_account), not this machine's default git credentials —
    otherwise a private work repo 404s as "Repository not found" against the
    wrong account's credential helper (mahler#296)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.remote = os.path.join(t, "remote.git")
        self.repo = os.path.join(t, "repo")
        sh(t, "git", "init", "-q", "--bare", "-b", "main", self.remote)
        sh(t, "git", "clone", "-q", self.remote, self.repo)
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            sh(self.repo, "git", "config", k, v)
        sh(self.repo, "git", "commit", "--allow-empty", "-qm", "init")
        sh(self.repo, "git", "push", "-q", "origin", "main")
        self.worktrees = os.path.join(t, "worktrees")
        policy = {
            "path": self.repo, "repo": "acme/x", "base": "main", "link": [],
            "account": "work", "worktree_root": self.worktrees,
            "rules": "", "run_timeout_minutes": 60,
        }
        self.ctx = SimpleNamespace(
            cfg={"platforms": {"claude-work": {"account": "work", "kind": "claude",
                                                "sort_model": "planning-model",
                                                "build_model": "builder-model"}},
                 "accounts": {"work": {"env": {"GH_CONFIG_DIR": "~/.config/gh-work"}}}},
            policy=lambda project: policy,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_claim_review_checks_out_exact_base_not_saved_branch(self):
        sha = sh(self.repo, "git", "rev-parse", "HEAD")
        sh(self.repo, "git", "push", "-q", "origin", "HEAD:release")
        self.ctx.policy("acme")["base"] = "release"
        sh(self.repo, "git", "commit", "--allow-empty", "-qm", "newer saved work")
        sh(self.repo, "git", "push", "-q", "origin", "main")
        self.assertEqual(no_change.fetched_base(self.ctx, "acme"), sha)
        sh(self.repo, "git", "push", "-q", "origin", "HEAD:mahler/snapshot/old")
        self.ctx.led = Ledger(":memory:")
        self.addCleanup(self.ctx.led.close)
        self.ctx.led.upsert_item("acme", 3)
        rid = self.ctx.led.create_run(project="acme", number=3, role="review",
                                      platform="claude-work", epoch=1)
        lease, _ = self.ctx.led.claim("acme", 3, f"run:{rid}", "auto", 10, run_id=rid)
        no_change.save(self.ctx.led, "acme", 3, {"base_sha": sha, "phase": "waiting"})
        item = {"number": 3, "title": "t", "branch": "mahler/snapshot/old", "claim_base_sha": sha}
        with mock.patch.object(config, "RUNS_DIR", os.path.join(self.tmp.name, "runs")), \
                mock.patch.object(runner, "catch_up") as replay:
            prep = runner.prepare(self.ctx, "acme", item, "review", "claude-work", rid)
        self.assertEqual(sh(prep["worktree"], "git", "rev-parse", "HEAD"), sha)
        self.assertEqual(sh(prep["worktree"], "git", "rev-parse", "--abbrev-ref", "HEAD"), "HEAD")
        self.assertIsNone(prep["branch"])
        self.assertFalse(prep["replayed"])
        replay.assert_not_called()
        record = no_change.read(self.ctx.led, "acme", 3)
        self.assertEqual((record["run_id"], record["epoch"]), (rid, lease["epoch"]))
        text = prompt.build(self.ctx, "acme", item, "review", "claude-work", prep)
        self.assertIn(sha, text)
        self.assertIn("claim mode", text)
        self.assertIn("Claim mode has no PR or branch diff", text)
        self.assertIn("exact checked-base ancestry", text)
        self.assertNotIn("gh pr diff", text)
        self.assertNotIn("already-green", text)
        normal = prompt.build(self.ctx, "acme", {**item, "claim_base_sha": None, "pr": 8},
                              "review", "claude-work", prep)
        self.assertIn("gh pr diff 8", normal)
        self.assertIn("already-green", normal)
        self.assertNotIn("claim mode", normal)

    def test_clone_preflight_retries_eintr_then_transient(self):
        self.ctx.led = Ledger(":memory:")
        self.addCleanup(self.ctx.led.close)
        real_run = subprocess.run
        calls = []
        def flaky(*args, **kwargs):
            if "--file" in args[0]:
                calls.append(1)
                raise subprocess.TimeoutExpired(args[0], 10)
            return real_run(*args, **kwargs)
        with mock.patch.object(runner.subprocess, "run", side_effect=flaky), \
                mock.patch.object(runner.time, "sleep") as nap:
            with self.assertRaises(runner.TransientClonePreflightError) as cm:
                runner.clone_preflight(self.ctx, "acme")
        self.assertEqual(len(calls), 3)
        self.assertEqual(nap.call_count, 2)
        self.assertTrue(cm.exception.transient)
        # one EINTR then success recovers
        state = {"n": 0}
        def once(*args, **kwargs):
            if "--file" in args[0] and state["n"] == 0:
                state["n"] += 1
                return subprocess.CompletedProcess(args[0], 128, "", "error: Interrupted system call")
            return real_run(*args, **kwargs)
        with mock.patch.object(runner.subprocess, "run", side_effect=once), \
                mock.patch.object(runner.time, "sleep"):
            runner.clone_preflight(self.ctx, "acme")
        # permission errors and symlinks stay non-transient
        def denied(*args, **kwargs):
            if "--file" in args[0]:
                raise PermissionError("no")
            return real_run(*args, **kwargs)
        with mock.patch.object(runner.subprocess, "run", side_effect=denied):
            with self.assertRaises(runner.ClonePreflightError) as cm:
                runner.clone_preflight(self.ctx, "acme")
        self.assertNotIsInstance(cm.exception, runner.TransientClonePreflightError)

    def test_git_eintr_retries_preserve_unattended_subprocess_options(self):
        interrupted = subprocess.CompletedProcess([], 128, "", "Interrupted system call")
        ok = subprocess.CompletedProcess([], 0, "fine\n", "")
        for input_value in (None, "payload"):
            with self.subTest(input=input_value):
                env = {"CUSTOM": "value"}
                with mock.patch.object(runner.subprocess, "run", side_effect=[interrupted, ok]) as run, \
                        mock.patch.object(runner.time, "sleep"):
                    self.assertEqual(runner.git("/x", "status", env=env,
                                                input=input_value, timeout=12), "fine")
                self.assertEqual(run.call_count, 2)
                for call in run.call_args_list:
                    self.assertEqual(call.kwargs["env"],
                                     {"CUSTOM": "value", "GIT_TERMINAL_PROMPT": "0"})
                    self.assertEqual(call.kwargs["stdin"],
                                     subprocess.DEVNULL if input_value is None else None)
                    self.assertEqual(call.kwargs["input"], input_value)
                    self.assertEqual(call.kwargs["timeout"], 12)
                self.assertEqual(env, {"CUSTOM": "value"})

    def test_git_retries_eintr(self):
        eintr = subprocess.CompletedProcess([], 128, "", "fatal: Unable to read current working directory: Interrupted system call")
        ok = subprocess.CompletedProcess([], 0, "fine\n", "")
        with mock.patch.object(runner.subprocess, "run", side_effect=[eintr, ok]) as run, \
                mock.patch.object(runner.time, "sleep"):
            self.assertEqual(runner.git("/x", "status"), "fine")
        self.assertEqual(run.call_count, 2)
        with mock.patch.object(runner.subprocess, "run", side_effect=[eintr] * 3) as run, \
                mock.patch.object(runner.time, "sleep"):
            with self.assertRaises(runner.TransientGitError):
                runner.git("/x", "status")
        self.assertEqual(run.call_count, 3)
        bad = subprocess.CompletedProcess([], 128, "", "fatal: Invalid path")
        with mock.patch.object(runner.subprocess, "run", side_effect=[bad]) as run:
            with self.assertRaises(runner.GitError) as cm:
                runner.git("/x", "status")
        self.assertNotIsInstance(cm.exception, runner.TransientGitError)
        self.assertEqual(run.call_count, 1)

    def test_clone_preflight_exclusions_and_failed_write(self):
        self.ctx.led = Ledger(":memory:")
        self.addCleanup(self.ctx.led.close)
        cfg = Path(self.repo) / ".git/config"
        original = cfg.read_bytes()
        for extra, fails in (
                ("", False),
                ("[core]\nworktree = " + self.tmp.name + "\n", False),
                ("[core]\nworktree = ../missing\n", False),
                ("[core]\nbare = true\nworktree = /missing/external\n", True),
                ("[core]\nworktree = /missing/one\nworktree = /missing/two\n", True),
                ("[include]\npath = /missing/include\n[core]\nworktree = /missing/external\n", True),
                ("[broken", True)):
            with self.subTest(extra=extra):
                cfg.write_bytes(original + extra.encode())
                before = cfg.read_bytes()
                if fails:
                    with self.assertRaises(runner.ClonePreflightError):
                        runner.clone_preflight(self.ctx, "acme")
                else:
                    runner.clone_preflight(self.ctx, "acme")
                self.assertEqual(cfg.read_bytes(), before)
        cfg.write_bytes(original + b"[core]\nworktree = /missing/external\n")
        before = cfg.read_bytes()
        # Git's own lock contention is deterministic even as root.
        lock = cfg.with_name("config.lock")
        lock.write_text("held")
        with self.assertRaises(runner.ClonePreflightError):
            runner.clone_preflight(self.ctx, "acme")
        self.assertEqual(cfg.read_bytes(), before)
        lock.unlink()
        real_run = subprocess.run
        def unreadable(*args, **kwargs):
            if "--file" in args[0]:
                raise PermissionError("unreadable")
            return real_run(*args, **kwargs)
        with mock.patch.object(runner.subprocess, "run", side_effect=unreadable):
            with self.assertRaises(runner.ClonePreflightError):
                runner.clone_preflight(self.ctx, "acme")
        self.assertEqual(cfg.read_bytes(), before)
        self.ctx.policy("acme")["path"] = self.remote  # bare layout
        remote_config = Path(self.remote) / "config"
        before = remote_config.read_bytes()
        runner.clone_preflight(self.ctx, "acme")
        self.assertEqual(remote_config.read_bytes(), before)
        gitfile = Path(self.tmp.name) / "gitfile"
        gitfile.mkdir()
        (gitfile / ".git").write_text("gitdir: " + str(cfg.parent))
        self.ctx.policy("acme")["path"] = str(gitfile)
        runner.clone_preflight(self.ctx, "acme")
        self.assertEqual(cfg.read_bytes(), original + b"[core]\nworktree = /missing/external\n")

    def test_clone_preflight_ignores_repository_redirects_preserves_credentials(self):
        self.ctx.led = Ledger(":memory:")
        self.addCleanup(self.ctx.led.close)
        sh(self.repo, "git", "config", "core.worktree", self.tmp.name + "/gone")
        child = dict(os.environ, GIT_DIR="/wrong", GIT_COMMON_DIR="/wrong",
                     GIT_WORK_TREE="/wrong", GH_CONFIG_DIR="/credential-scope")
        real_run = subprocess.run
        with mock.patch.object(runner.subprocess, "run", wraps=real_run) as run:
            runner.clone_preflight(self.ctx, "acme", env=child)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["env"]["GH_CONFIG_DIR"], "/credential-scope")
            self.assertFalse({"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE"} & call.kwargs["env"].keys())
        self.assertEqual(child["GIT_DIR"], "/wrong")
        sh(self.repo, "git", "status", "--porcelain")

    def test_documented_independent_review_baseline(self):
        import shutil
        cfg = Path(self.repo) / ".git/config"
        before = cfg.read_bytes()
        sha = sh(self.repo, "git", "rev-parse", "HEAD")
        baseline = Path(self.tmp.name) / "baseline"
        recipe = prompt.render("review", claim_mode=True)
        script = recipe.split("```sh\n", 1)[1].split("```", 1)[0]
        env = dict(os.environ, REVIEW_SOURCE=self.repo, CHECKED_COMMIT=sha,
                   BASELINE_DIR=str(baseline), GIT_DIR="/wrong", GIT_COMMON_DIR="/wrong",
                   GIT_WORK_TREE="/wrong")
        subprocess.run(["/bin/sh", "-eu", "-c", script], env=env, check=True,
                       capture_output=True, text=True)
        self.assertTrue((baseline / ".git/config").is_file())
        self.assertEqual(sh(baseline, "git", "rev-parse", "HEAD"), sha)
        sh(baseline, "git", "init", "-q")
        sh(baseline, "git", "config", "core.worktree", str(baseline))
        shutil.rmtree(baseline)
        self.assertEqual(cfg.read_bytes(), before)
        sh(self.repo, "git", "fetch", "--quiet", "origin")
        sh(self.repo, "git", "status", "--porcelain")

    def test_poisoned_clone_prepare_repairs_once(self):
        self.ctx.led = Ledger(":memory:")
        self.addCleanup(self.ctx.led.close)
        cfg = Path(self.repo) / ".git/config"
        sh(self.repo, "git", "config", "core.worktree", self.tmp.name + "/missing/head")
        with self.assertRaises(subprocess.CalledProcessError):
            sh(self.repo, "git", "status", "--porcelain")
        with mock.patch.object(config, "RUNS_DIR", self.tmp.name + "/runs"):
            runner.prepare(self.ctx, "acme", {"number": 3, "title": "t", "branch": "main"},
                           "review", "claude-work", 1)
        self.assertEqual(sh(self.repo, "git", "config", "user.email"), "t@t")
        before = cfg.read_bytes()
        runner.clone_preflight(self.ctx, "acme")
        self.assertEqual(cfg.read_bytes(), before)
        self.assertEqual(len(self.ctx.led.q("SELECT * FROM events WHERE kind='clone_config_repaired'")), 1)

    def test_review_worktree_detached_when_branch_held(self):
        item = {"number": 3, "title": "t", "branch": "main"}
        sha = sh(self.repo, "git", "rev-parse", "HEAD")
        with mock.patch.object(config, "RUNS_DIR", os.path.join(self.tmp.name, "runs")):
            prep = runner.prepare(self.ctx, "acme", item, "review", "claude-work", 1)
        self.assertEqual(sh(prep["worktree"], "git", "rev-parse", "HEAD"), sha)
        self.assertEqual(sh(prep["worktree"], "git", "rev-parse", "--abbrev-ref", "HEAD"), "HEAD")
        self.assertIsNone(prep["branch"])
        self.assertEqual(sh(self.repo, "git", "rev-parse", "--abbrev-ref", "HEAD"), "main")

    def test_plan_check_uses_detached_planning_baseline(self):
        from mahler import plan_check
        self.ctx.led = Ledger(":memory:")
        self.addCleanup(self.ctx.led.close)
        sha = sh(self.repo, "git", "rev-parse", "HEAD")
        plan_check.save(self.ctx.led, "acme", 3, {"baseline": sha})
        sh(self.repo, "git", "commit", "--allow-empty", "-qm", "new base")
        sh(self.repo, "git", "push", "-q", "origin", "main")
        item = {"number": 3, "title": "t", "branch": "main"}
        with mock.patch.object(config, "RUNS_DIR", os.path.join(self.tmp.name, "runs")):
            prep = runner.prepare(self.ctx, "acme", item, "plan-check", "claude-work", 1)
        self.assertEqual(sh(prep["worktree"], "git", "rev-parse", "HEAD"), sha)
        self.assertEqual(sh(prep["worktree"], "git", "rev-parse", "--abbrev-ref", "HEAD"), "HEAD")
        self.assertIsNone(prep["branch"])

    def test_fix_external_conflict_identifies_untouched_worktree(self):
        item = {"number": 3, "title": "t", "branch": "main"}
        with mock.patch.object(config, "RUNS_DIR", os.path.join(self.tmp.name, "runs")):
            with self.assertRaises(runner.WorktreeConflict) as error:
                runner.prepare(self.ctx, "acme", item, "fix", "claude-work", 1)
        self.assertEqual(Path(error.exception.path).resolve(), Path(self.repo).resolve())
        self.assertEqual(error.exception.branch, "main")
        self.assertEqual(sh(self.repo, "git", "rev-parse", "--abbrev-ref", "HEAD"), "main")

    def test_fix_reclaims_inactive_managed_worktree(self):
        sh(self.repo, "git", "branch", "pr-head")
        sh(self.repo, "git", "push", "-q", "origin", "pr-head")
        item = {"number": 3, "title": "t", "branch": "pr-head"}
        self.ctx.led = mock.Mock()
        self.ctx.led.active_runs.return_value = []
        with mock.patch.object(config, "RUNS_DIR", os.path.join(self.tmp.name, "runs")):
            old = runner.prepare(self.ctx, "acme", item, "fix", "claude-work", 1)
            prep = runner.prepare(self.ctx, "acme", item, "fix", "claude-work", 2)
        self.assertFalse(os.path.exists(old["worktree"]))
        self.assertEqual(prep["branch"], "pr-head")

    def test_fix_retained_checkout_fallback_pushes_to_pr_head(self):
        sh(self.repo, "git", "branch", "pr-head")
        sh(self.repo, "git", "push", "-q", "origin", "pr-head")
        item = {"number": 3, "title": "t", "branch": "pr-head"}
        with mock.patch.object(config, "RUNS_DIR", os.path.join(self.tmp.name, "runs")):
            old = runner.prepare(self.ctx, "acme", item, "fix", "claude-work", 1)
            with mock.patch.object(runner, "_fix_worktree_conflict", return_value=False):
                prep = runner.prepare(self.ctx, "acme", item, "fix", "claude-work", 2)
        self.assertEqual(prep["branch"], "pr-head-r2")
        self.assertEqual(prep["push_branch"], "pr-head")
        rendered = prompt.render("fix", branch=prep["branch"], push_branch=prep["push_branch"])
        self.assertIn("(PR head: `pr-head`)", " ".join(rendered.split()))
        self.assertNotIn("git push", rendered)
        sh(prep["worktree"], "git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
           "commit", "--allow-empty", "-qm", "fix")
        sh(prep["worktree"], "git", "push", "origin", "HEAD:" + prep["push_branch"])
        self.assertEqual(sh(self.repo, "git", "ls-remote", "origin", "refs/heads/pr-head").split()[0],
                         sh(prep["worktree"], "git", "rev-parse", "HEAD"))
        self.assertTrue(os.path.isdir(old["worktree"]))

    def test_fix_preserves_pr_branch_without_replaying_saved_work(self):
        self.git_branch = "mahler/3-reviewed"
        sh(self.repo, "git", "branch", self.git_branch)
        sh(self.repo, "git", "push", "-q", "origin", self.git_branch)
        item = {"number": 3, "title": "t", "branch": self.git_branch}
        with mock.patch.object(config, "RUNS_DIR", os.path.join(self.tmp.name, "runs")), \
                mock.patch.object(runner, "catch_up") as replay:
            prep = runner.prepare(self.ctx, "acme", item, "fix", "claude-work", 1)
            self.assertEqual(prep["branch"], self.git_branch)
            self.assertFalse(prep["replayed"])
            replay.assert_not_called()
            # An active checkout stays intact; the fallback still targets the PR.
            self.ctx.led = mock.Mock()
            self.ctx.led.active_runs.return_value = [{"worktree": prep["worktree"]}]
            other = runner.prepare(self.ctx, "acme", item, "fix", "claude-work", 2)
            self.assertEqual(other["push_branch"], self.git_branch)
            self.assertEqual(other["branch"], self.git_branch + "-r2")
            self.assertTrue(os.path.isdir(prep["worktree"]))

    def test_design_checks_out_pr_head_without_replaying_and_uses_planning_model(self):
        branch = "mahler/3-reviewed"
        sh(self.repo, "git", "branch", branch)
        sh(self.repo, "git", "push", "-q", "origin", branch)
        item = {"number": 3, "title": "t", "branch": branch, "pr": 88}
        runs = os.path.join(self.tmp.name, "runs")
        with mock.patch.object(config, "RUNS_DIR", runs), \
                mock.patch.object(runner, "catch_up") as replay:
            prep = runner.prepare(self.ctx, "acme", item, "design", "claude-work", 4)
            self.assertEqual(prep["branch"], branch)
            self.assertEqual(prep["head_sha"], sh(prep["worktree"], "git", "rev-parse", "HEAD"))
            self.assertFalse(prep["replayed"])
            replay.assert_not_called()
            self.assertEqual(sh(prep["worktree"], "git", "status", "--porcelain"), "")
            with mock.patch.object(runner.platforms, "argv_for",
                                   return_value=["/bin/agent"]) as argv_for, \
                    mock.patch.object(runner, "run_env", return_value={}), \
                    mock.patch.object(runner, "spawn", return_value=123):
                runner.launch(self.ctx, "acme", item, "design", "claude-work", 4, 1,
                              "design prompt", prep)
        argv_for.assert_called_once_with(self.ctx.cfg["platforms"]["claude-work"],
                                         mock.ANY, prep["worktree"], "sort", 60)

    def test_fetch_carries_the_project_s_account_env(self):
        item = {"number": 3, "title": "t", "branch": None}
        with mock.patch.object(runner, "git", wraps=runner.git) as git:
            runner.prepare(self.ctx, "acme", item, "build", "claude-work", 1)
        fetch = next(c for c in git.call_args_list if c.args[1] == "fetch")
        self.assertEqual(fetch.kwargs["env"]["GH_CONFIG_DIR"],
                         os.path.expanduser("~/.config/gh-work"))

    def test_prepare_git_stalls_are_short_host_timeouts(self):
        item = {"number": 3, "title": "t", "branch": None}
        for operation, role in (("fetch", "sort"), ("worktree_add", "sort"),
                                ("worktree_add", "build")):
            with self.subTest(operation=operation, role=role):
                calls = []

                def run(argv, **kwargs):
                    command = argv[3:]
                    name = ("worktree_add" if command[:2] == ["worktree", "add"]
                            else command[0])
                    calls.append((name, kwargs["timeout"]))
                    if name == operation:
                        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
                    return mock.Mock(returncode=0, stdout="", stderr="")

                with mock.patch.object(config, "RUNS_DIR", os.path.join(self.tmp.name, "runs")), \
                     mock.patch.object(runner, "remote_has", return_value=False), \
                     mock.patch.object(runner.subprocess, "run", side_effect=run):
                    with self.assertRaises(runner._FsTimeout) as error:
                        runner.prepare(self.ctx, "acme", item, role, "claude-work", 1)
                self.assertEqual(error.exception.operation, operation)
                self.assertEqual(error.exception.path, self.repo)
                self.assertLess(error.exception.seconds, 300)
                self.assertTrue(all(seconds < 300 for name, seconds in calls
                                    if name in ("fetch", "worktree_add")))


class ShellSanitizationTests(unittest.TestCase):
    """mahler#74: untrusted content (issue title/body, agent output) reaches
    runner.launch inside the prompt argv element. Before that argv lands in
    the `/bin/sh -c` string, every element must be shlex-quoted so nothing
    can break out and run as shell."""

    def test_launch_shell_string_quotes_adversarial_prompt(self):
        with tempfile.TemporaryDirectory() as d:
            policy = {
                "path": os.path.join(d, "repo"), "repo": "x/y", "base": "main",
                "link": [], "rules": "", "run_timeout_minutes": 60,
                "worktree_root": os.path.join(d, "worktrees"),
            }
            ctx = SimpleNamespace(
                cfg={"platforms": {"codex": {"kind": "codex"}}},
                policy=lambda project: policy,
            )
            evil = "ok'; rm -rf / #$(cat /etc/passwd) `id` \"quote\" \\eol"
            with mock.patch.object(config, "RUNS_DIR", os.path.join(d, "runs")), \
                    mock.patch.object(runner.sys, "platform", "linux"), \
                    mock.patch.object(runner, "git"), \
                    mock.patch.object(runner, "remote_has", return_value=False), \
                    mock.patch.object(runner, "fence_hooks", return_value="/tmp/hooks"), \
                    mock.patch.object(runner.platforms, "argv_for",
                                      return_value=["/bin/agent", evil]), \
                    mock.patch.object(runner.subprocess, "Popen",
                                      return_value=SimpleNamespace(pid=321)) as popen:
                item = {"number": 74, "title": evil, "branch": None}
                prep = runner.prepare(ctx, "mahler", item, "build", "codex", 11)
                runner.launch(ctx, "mahler", item, "build", "codex", 11, 1, evil, prep)
            shell = popen.call_args.args[0][2]
            # the prompt element survives intact, inside shlex quoting
            self.assertIn(shlex.quote(evil), shell)
            # the command part of the shell string re-parses to exactly the
            # intended argv — i.e. the metacharacters are data, never shell
            self.assertEqual(shlex.split(shell.split(" > ", 1)[0]),
                             ["/bin/agent", evil])


class RunEnvTests(unittest.TestCase):
    """runner.run_env constructs the shared environment for launches and resumes (mahler#426)."""

    def test_run_env_contains_fence_and_epoch(self):
        with tempfile.TemporaryDirectory() as d:
            policy = {
                "path": os.path.join(d, "repo"), "repo": "x/y", "base": "main",
                "link": [], "rules": "", "run_timeout_minutes": 60,
            }
            ctx = SimpleNamespace(
                cfg={"platforms": {"codex": {"kind": "codex"}}, "accounts": {}},
                policy=lambda project: policy,
            )
            with mock.patch.object(config, "RUNS_DIR", os.path.join(d, "runs")), \
                    mock.patch.object(runner, "fence_hooks", return_value="/runs/42/hooks"):
                env = runner.run_env(ctx, "myproj", 99, "codex", 42, 7)

            self.assertEqual(env["MAHLER_EPOCH"], "7")
            self.assertEqual(env["MAHLER_RUN_ID"], "42")
            self.assertEqual(env["MAHLER_PROJECT"], "myproj")
            self.assertEqual(env["MAHLER_ISSUE"], "99")
            self.assertEqual(env["MAHLER_HOME"], config.STATE)
            self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
            self.assertEqual(env["GIT_CONFIG_KEY_0"], "core.hooksPath")
            self.assertEqual(env["GIT_CONFIG_VALUE_0"], "/runs/42/hooks")

    def test_run_env_applies_gh_overlay(self):
        with tempfile.TemporaryDirectory() as d:
            policy = {
                "path": os.path.join(d, "repo"), "repo": "acme/y", "base": "main",
                "account": "work", "link": [],
            }
            ctx = SimpleNamespace(
                cfg={
                    "platforms": {"claude-work": {"kind": "claude", "account": "work"}},
                    "accounts": {"work": {"env": {"GH_CONFIG_DIR": "~/.gh-work", "CLAUDE_CONFIG_DIR": "~/.claude-work"}}},
                },
                policy=lambda project: policy,
            )
            with mock.patch.object(config, "RUNS_DIR", os.path.join(d, "runs")), \
                    mock.patch.object(runner, "fence_hooks", return_value="/runs/1/hooks"):
                env = runner.run_env(ctx, "acme", 10, "claude-work", 1, 2)
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], os.path.expanduser("~/.claude-work"))
            self.assertEqual(env["GH_CONFIG_DIR"], os.path.expanduser("~/.gh-work"))

    def test_app_backed_run_env_drops_ambient_credentials_and_uses_scoped_token(self):
        with tempfile.TemporaryDirectory() as d:
            repo_dir = os.path.join(d, "repo")
            os.makedirs(repo_dir, exist_ok=True)
            policy = {
                "path": repo_dir, "repo": "mkny13/mahler", "base": "main",
                "link": [], "rules": "", "run_timeout_minutes": 60,
            }
            app_mock = mock.MagicMock()
            app_mock.agent_token.return_value = "ghs_scoped_token_xyz123"
            app_mock.app_id = "12345"
            app_mock.installation_id = "67890"
            app_mock._key_path = "/secret/app_key.pem"
            app_mock._cache_dir = Path("/secret/cache")

            ctx = SimpleNamespace(
                cfg={
                    "platforms": {"codex": {"kind": "codex"}},
                    "accounts": {},
                    "github_app": {"app_id": 12345, "installation_id": 67890,
                                  "private_key_path": "/secret/app_key.pem"},
                },
                policy=lambda project: policy,
            )
            runs_dir = os.path.join(d, "runs")
            ambient_env = {
                "GH_TOKEN": "ambient_broad_personal_token",
                "GITHUB_TOKEN": "ambient_broad_oauth_token",
                "GH_CONFIG_DIR": os.path.join(d, "ambient_gh"),
                "GH_HOST": "ambient.github.com",
                "GITHUB_APP_ID": "12345",
                "GITHUB_APP_PRIVATE_KEY_PATH": "/secret/ambient_key.pem",
                "PATH": "/usr/bin:/bin",
            }
            with mock.patch.object(config, "RUNS_DIR", runs_dir), \
                    mock.patch.object(runner, "fence_hooks", return_value="/runs/42/hooks"), \
                    mock.patch.object(config, "project_github_app", return_value=app_mock), \
                    mock.patch.dict(os.environ, ambient_env, clear=True):
                env = runner.run_env(ctx, "mahler", 1144, "codex", 42, 7)

            # Scoped token requested for repository
            app_mock.agent_token.assert_called_once_with("mahler")

            # Scoped token and isolated config dir present
            self.assertEqual(env["GH_TOKEN"], "ghs_scoped_token_xyz123")
            expected_gh_config = os.path.join(runs_dir, "42", "gh")
            self.assertEqual(env["GH_CONFIG_DIR"], expected_gh_config)
            self.assertTrue(os.path.isdir(expected_gh_config))
            self.assertEqual(os.stat(expected_gh_config).st_mode & 0o777, 0o700)

            # None of ambient GitHub identity survives
            self.assertNotIn("GITHUB_TOKEN", env)
            self.assertNotIn("GH_HOST", env)
            self.assertNotIn("GITHUB_APP_ID", env)
            self.assertNotIn("GITHUB_APP_PRIVATE_KEY_PATH", env)
            self.assertNotIn("/secret/app_key.pem", env.values())
            self.assertNotIn("12345", env.values())
            self.assertNotIn("67890", env.values())

    def test_app_backed_run_env_git_credential_fallback_disabled(self):
        with tempfile.TemporaryDirectory() as d:
            repo_dir = os.path.join(d, "repo")
            os.makedirs(repo_dir, exist_ok=True)
            policy = {
                "path": repo_dir, "repo": "mkny13/mahler", "base": "main",
                "link": [], "rules": "", "run_timeout_minutes": 60,
            }
            app_mock = mock.MagicMock()
            app_mock.agent_token.return_value = "ghs_scoped_token_xyz123"

            ctx = SimpleNamespace(
                cfg={
                    "platforms": {"codex": {"kind": "codex"}},
                    "accounts": {},
                    "github_app": {"app_id": 12345, "installation_id": 67890,
                                  "private_key_path": "/secret/key.pem"},
                },
                policy=lambda project: policy,
            )
            runs_dir = os.path.join(d, "runs")
            global_config = os.path.join(d, "operator.gitconfig")
            with open(global_config, "w") as f:
                f.write('[credential]\nhelper = "!f() { echo operator-broad-secret; }; f"\n')
            askpass = os.path.join(d, "operator-askpass")
            with open(askpass, "w") as f:
                f.write("#!/bin/sh\nprintf '%s\\n' operator-broad-secret\n")
            os.chmod(askpass, 0o700)
            with open(global_config, "a") as f:
                f.write(f"\n[core]\n\taskPass = {askpass}\n")
            with mock.patch.object(config, "RUNS_DIR", runs_dir), \
                    mock.patch.object(runner, "fence_hooks", return_value="/runs/42/hooks"), \
                    mock.patch.object(config, "project_github_app", return_value=app_mock), \
                    mock.patch.dict(os.environ, {
                        "GIT_ASKPASS": askpass,
                        "SSH_ASKPASS": askpass,
                        "SSH_ASKPASS_REQUIRE": "force",
                        "GIT_CONFIG_GLOBAL": global_config,
                    }, clear=True):
                env = runner.run_env(ctx, "mahler", 1144, "codex", 42, 7)

            self.assertEqual(env["GIT_CONFIG_COUNT"], "3")
            self.assertEqual(env["GIT_CONFIG_KEY_0"], "core.hooksPath")
            self.assertEqual(env["GIT_CONFIG_VALUE_0"], "/runs/42/hooks")
            self.assertEqual(env["GIT_CONFIG_KEY_1"], "credential.helper")
            self.assertEqual(env["GIT_CONFIG_VALUE_1"], "")
            self.assertEqual(env["GIT_CONFIG_KEY_2"], "core.askPass")
            self.assertEqual(env["GIT_CONFIG_VALUE_2"], "")
            self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
            self.assertNotIn("GIT_ASKPASS", env)
            self.assertNotIn("SSH_ASKPASS", env)
            self.assertNotIn("SSH_ASKPASS_REQUIRE", env)

            # Negative/abuse test: git credential fill with ambient operator helper configured
            # must fail closed (code 128) and cannot select or return ambient credentials.
            global_config = os.path.join(d, "operator.gitconfig")
            with open(global_config, "w") as f:
                f.write('[credential]\nhelper = "!f() { echo password=operator-broad-secret; }; f"\n')
            askpass = os.path.join(d, "operator-askpass")
            with open(askpass, "w") as f:
                f.write("#!/bin/sh\nprintf '%s\\n' operator-broad-secret\n")
            os.chmod(askpass, 0o700)
            with open(global_config, "a") as f:
                f.write(f"\n[core]\n\taskPass = {askpass}\n")
            out = subprocess.run(["git", "credential", "fill"],
                                 input="protocol=https\nhost=github.com\n\n",
                                 env=env, capture_output=True, text=True)
            self.assertNotEqual(out.returncode, 0)
            self.assertNotIn("operator-broad-secret", out.stdout)

    def test_scoped_run_token_least_privilege_permissions(self):
        from mahler import github_app
        # Must not contain write permissions for contents or pull requests
        perms = github_app.AGENT_PERMISSIONS
        self.assertEqual(perms.get("contents"), "read")
        self.assertEqual(perms.get("pull_requests"), "read")
        self.assertNotIn("workflows", perms)
        self.assertNotIn("administration", perms)
        self.assertNotIn("secrets", perms)

    def test_explicit_provider_repo_mismatch_refuses_run_env(self):
        with tempfile.TemporaryDirectory() as d:
            repo_dir = os.path.join(d, "repo")
            os.makedirs(repo_dir, exist_ok=True)
            policy = {
                "path": repo_dir, "repo": "makastel_ncstate/sit-stand-walk", "base": "main",
                "account": "work", "github_provider": "work", "link": [], "rules": "",
                "run_timeout_minutes": 60,
            }
            ctx = SimpleNamespace(
                cfg={
                    "platforms": {"claude-work": {"kind": "claude", "account": "work"}},
                    "accounts": {"work": {"env": {"GH_CONFIG_DIR": "~/.config/gh-work"}}},
                    "github_apps": {"work": {
                        "app_id": 789, "installation_id": 1011,
                        "private_key_path": "/secret/work.pem",
                        "repositories": ["google-chat-nav"],
                    }},
                },
                policy=lambda project: policy,
                say=lambda msg: None,
            )
            with mock.patch.object(config, "RUNS_DIR", os.path.join(d, "runs")), \
                    mock.patch.object(runner, "fence_hooks", return_value="/runs/42/hooks"):
                with self.assertRaises(ValueError) as caught:
                    runner.run_env(ctx, "acme", 1144, "claude-work", 42, 7)
            for secret in ("/secret", "789", "1011"):
                self.assertNotIn(secret, str(caught.exception))

    def test_non_app_project_emits_warning_and_uses_transitional_path(self):
        with tempfile.TemporaryDirectory() as d:
            repo_dir = os.path.join(d, "repo")
            os.makedirs(repo_dir, exist_ok=True)
            policy = {
                "path": repo_dir, "repo": "acme/work-project", "base": "main",
                "account": "work", "link": [], "rules": "", "run_timeout_minutes": 60,
            }
            said = []
            ctx = SimpleNamespace(
                cfg={
                    "platforms": {"claude-work": {"kind": "claude", "account": "work"}},
                    "accounts": {"work": {"env": {"GH_CONFIG_DIR": "~/.config/gh-work"}}},
                },
                policy=lambda project: policy,
                say=lambda msg: said.append(msg),
            )
            runs_dir = os.path.join(d, "runs")
            with mock.patch.object(config, "RUNS_DIR", runs_dir), \
                    mock.patch.object(runner, "fence_hooks", return_value="/runs/42/hooks"), \
                    mock.patch.object(config, "project_github_app", return_value=None):
                env = runner.run_env(ctx, "acme", 1144, "claude-work", 42, 7)

            self.assertEqual(env["GH_CONFIG_DIR"], os.path.expanduser("~/.config/gh-work"))
            self.assertTrue(any("transitional" in s.lower() and "warning" in s.lower() for s in said),
                            f"Expected transitional warning in {said}")

    def test_undefined_account_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            repo_dir = os.path.join(d, "repo")
            os.makedirs(repo_dir, exist_ok=True)
            policy = {
                "path": repo_dir, "repo": "acme/work-project", "base": "main",
                "account": "undefined_work", "gh_account": "undefined_work",
                "link": [], "rules": "", "run_timeout_minutes": 60,
            }
            ctx = SimpleNamespace(
                cfg={
                    "platforms": {"claude": {"kind": "claude", "account": "personal"}},
                    "accounts": {},
                },
                policy=lambda project: policy,
            )
            runs_dir = os.path.join(d, "runs")
            with mock.patch.object(config, "RUNS_DIR", runs_dir), \
                    mock.patch.object(runner, "fence_hooks", return_value="/runs/42/hooks"), \
                    mock.patch.object(config, "project_github_app", return_value=None):
                with self.assertRaises(ValueError):
                    runner.run_env(ctx, "acme", 1144, "claude", 42, 7)

    def test_require_scoped_identity_blocks_ambient_credentials_and_personal_app(self):
        """Negative/abuse test: requiring scoped run identity refuses ambient credentials."""
        for project_name, repo_name in (
            ("google-chat-nav", "makastel_ncstate/google-chat-nav"),
            ("google-workspace-connector", "makastel_ncstate/google-workspace-connector"),
            ("sit-stand-walk", "makastel_ncstate/sit-stand-walk"),
        ):
            with self.subTest(project=project_name), tempfile.TemporaryDirectory() as d:
                repo_dir = os.path.join(d, "repo")
                os.makedirs(repo_dir, exist_ok=True)
                policy = {
                    "path": repo_dir,
                    "repo": repo_name,
                    "base": "main",
                    "account": "work",
                    "link": [],
                    "rules": "",
                    "run_timeout_minutes": 60,
                    "require_scoped_identity": True,
                }
                ctx = SimpleNamespace(
                    cfg={
                        "platforms": {"work-claude": {"kind": "claude", "account": "work"}},
                        "accounts": {"work": {"env": {"GH_CONFIG_DIR": "~/.config/gh-work"}}},
                        # Personal App is configured, but should NEVER be used for work repo
                        "github_app": {
                            "app_id": 12345,
                            "installation_id": 67890,
                            "private_key_path": "/secret/personal.pem",
                        },
                    },
                    policy=lambda p, pol=policy: pol,
                )
                runs_dir = os.path.join(d, "runs")
                ambient_env = {
                    "GH_TOKEN": "ambient_broad_personal_token",
                    "GITHUB_TOKEN": "ambient_broad_oauth_token",
                    "GH_CONFIG_DIR": os.path.join(d, "ambient_gh"),
                    "PATH": "/usr/bin:/bin",
                }
                with mock.patch.object(config, "RUNS_DIR", runs_dir), \
                        mock.patch.object(runner, "fence_hooks", return_value="/runs/42/hooks"), \
                        mock.patch.dict(os.environ, ambient_env, clear=True):
                    with self.assertRaises(ValueError) as caught:
                        runner.run_env(ctx, project_name, 1145, "work-claude", 42, 7)
                    self.assertIn(project_name, str(caught.exception))
                    self.assertNotIn("/secret", str(caught.exception))
                    self.assertNotIn("ambient_broad", str(caught.exception))

    def _role_ctx(self, d, extra_policy=None, cfg_extra=None):
        repo_dir = os.path.join(d, "repo")
        os.makedirs(repo_dir, exist_ok=True)
        policy = {"path": repo_dir, "repo": "mkny13/mahler", "base": "main",
                  "link": [], "rules": "", "run_timeout_minutes": 60, **(extra_policy or {})}
        cfg = {"platforms": {"codex": {"kind": "codex"}}, "accounts": {}, **(cfg_extra or {})}
        return SimpleNamespace(cfg=cfg, policy=lambda p: policy)

    def test_app_issue_permission_is_per_role(self):
        from mahler import github_app
        for role, issues in (("build", "read"), ("fix", "read"), ("review", "read"),
                             ("sort", "write")):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as d:
                ctx = self._role_ctx(d)
                inst = github_app.Installation.__new__(github_app.Installation)
                inst.token = mock.Mock(return_value="ghs_x")
                with mock.patch.object(config, "RUNS_DIR", os.path.join(d, "runs")), \
                        mock.patch.object(runner, "fence_hooks", return_value="/h"), \
                        mock.patch.object(config, "project_github_app", return_value=inst):
                    runner.run_env(ctx, "mahler", 1, "codex", 42, 7, role=role)
                perms = inst.token.call_args.kwargs["permissions"]
                if role == "sort":
                    self.assertIsNone(perms)    # default AGENT_PERMISSIONS (issues: write)
                    self.assertEqual(github_app.AGENT_PERMISSIONS["issues"], "write")
                else:
                    self.assertEqual(perms["issues"], issues)
                    self.assertEqual({k: v for k, v in perms.items() if k != "issues"},
                                     {k: v for k, v in github_app.AGENT_PERMISSIONS.items()
                                      if k != "issues"})

    def test_launch_mints_role_scoped_permissions(self):
        from mahler import github_app
        for role, issues in (("build", "read"), ("fix", "read"),
                             ("review", "read"), ("sort", "write")):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as d:
                ctx = self._role_ctx(d)
                run_dir = Path(d) / "runs" / "42"
                run_dir.mkdir(parents=True)
                prep = {"worktree": ctx.policy("mahler")["path"],
                        "run_dir": str(run_dir), "branch": "mahler/1-test",
                        "base_ref": "main"}
                app = github_app.Installation(123, 456, "/unused", Path(d) / "cache")
                response = io.BytesIO(json.dumps({
                    "token": "scoped-test-token", "expires_at": "2099-01-01T00:00:00Z",
                }).encode())
                with mock.patch.object(config, "RUNS_DIR", str(run_dir.parent)), \
                        mock.patch.object(config, "project_github_app", return_value=app), \
                        mock.patch.object(app, "_jwt", return_value="test-jwt"), \
                        mock.patch.object(app, "token", wraps=app.token) as token, \
                        mock.patch.object(github_app.urllib.request, "urlopen", return_value=response) as http, \
                        mock.patch.object(runner, "fence_hooks", return_value="/hooks"), \
                        mock.patch.object(runner.platforms, "argv_for", return_value=["codex"]), \
                        mock.patch.object(runner, "spawn", return_value=777) as spawn:
                    runner.launch(ctx, "mahler", {"number": 1}, role, "codex",
                                  42, 7, "test prompt", prep)
                expected = {**github_app.AGENT_PERMISSIONS, "issues": issues}
                token.assert_called_once_with(
                    repository="mahler", permissions=None if role == "sort" else expected)
                http.assert_called_once()
                payload = json.loads(http.call_args.args[0].data)
                self.assertEqual(payload, {"repositories": ["mahler"], "permissions": expected})
                if role != "sort":
                    self.assertNotIn("write", payload["permissions"].values())
                self.assertEqual(spawn.call_args.kwargs["env"]["GH_TOKEN"], "scoped-test-token")

    def test_pat_bound_run_still_starts_for_every_role(self):
        for role in ("build", "fix", "review", "sort"):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as d:
                ctx = self._role_ctx(d)
                with mock.patch.object(config, "RUNS_DIR", os.path.join(d, "runs")), \
                        mock.patch.object(runner, "fence_hooks", return_value="/h"), \
                        mock.patch.object(runner.github_pat, "agent_token", return_value="github_pat_x"):
                    env = runner.run_env(ctx, "mahler", 1, "codex", 42, 7, role=role)
                self.assertEqual(env["GH_TOKEN"], "github_pat_x")

    def test_work_project_with_approved_work_provider_launches_scoped(self):
        with tempfile.TemporaryDirectory() as d:
            repo_dir = os.path.join(d, "repo")
            os.makedirs(repo_dir, exist_ok=True)
            policy = {
                "path": repo_dir,
                "repo": "makastel_ncstate/google-chat-nav",
                "base": "main",
                "account": "work",
                "github_provider": "work",
                "require_scoped_identity": True,
                "link": [],
                "rules": "",
                "run_timeout_minutes": 60,
            }
            app_mock = mock.MagicMock()
            app_mock.agent_token.return_value = "ghs_work_scoped_token"

            ctx = SimpleNamespace(
                cfg={
                    "platforms": {"work-claude": {"kind": "claude", "account": "work"}},
                    "accounts": {"work": {"env": {}}},
                    "github_apps": {
                        "work": {
                            "app_id": 9999,
                            "installation_id": 8888,
                            "private_key_path": "/secret/work.pem",
                        },
                    },
                },
                policy=lambda p: policy,
            )
            runs_dir = os.path.join(d, "runs")
            with mock.patch.object(config, "RUNS_DIR", runs_dir), \
                    mock.patch.object(runner, "fence_hooks", return_value="/runs/42/hooks"), \
                    mock.patch.object(config, "project_github_app", return_value=app_mock):
                env = runner.run_env(ctx, "google-chat-nav", 1145, "work-claude", 42, 7)

            app_mock.agent_token.assert_called_once_with("google-chat-nav")
            self.assertEqual(env["GH_TOKEN"], "ghs_work_scoped_token")
            self.assertTrue(env["GH_CONFIG_DIR"].endswith("gh"))
            self.assertEqual(env.get("GIT_CONFIG_KEY_1"), "credential.helper")
            self.assertEqual(env.get("GIT_CONFIG_VALUE_1"), "")

    def test_provider_selection_follows_project_not_platform_account(self):
        with tempfile.TemporaryDirectory() as d:
            repo_dir = os.path.join(d, "repo")
            os.makedirs(repo_dir, exist_ok=True)
            # Project uses work github identity, but runs on personal AI platform
            policy = {
                "path": repo_dir,
                "repo": "makastel_ncstate/google-chat-nav",
                "base": "main",
                "accounts": ["personal", "work"],
                "github_provider": "work",
                "require_scoped_identity": True,
                "link": [],
                "rules": "",
                "run_timeout_minutes": 60,
            }
            work_app_mock = mock.MagicMock()
            work_app_mock.agent_token.return_value = "ghs_work_scoped_token"

            ctx = SimpleNamespace(
                cfg={
                    "platforms": {"codex": {"kind": "codex", "account": "personal"}},
                    "accounts": {"personal": {"env": {}}, "work": {"env": {}}},
                    "github_app": {"app_id": 111, "installation_id": 222, "private_key_path": "/secret/p.pem"},
                    "github_apps": {"work": {"app_id": 999, "installation_id": 888, "private_key_path": "/secret/w.pem"}},
                },
                policy=lambda p: policy,
            )
            runs_dir = os.path.join(d, "runs")
            with mock.patch.object(config, "RUNS_DIR", runs_dir), \
                    mock.patch.object(runner, "fence_hooks", return_value="/runs/42/hooks"), \
                    mock.patch.object(config, "project_github_app", return_value=work_app_mock):
                env = runner.run_env(ctx, "google-chat-nav", 1145, "codex", 42, 7)

            work_app_mock.agent_token.assert_called_once_with("google-chat-nav")
            self.assertEqual(env["GH_TOKEN"], "ghs_work_scoped_token")


class SpawnStdinTests(unittest.TestCase):
    """runner.spawn supports stdin_path redirection (mahler#426)."""

    def test_spawn_with_stdin_path_quotes_and_redirects(self):
        evil_path = "/tmp/resume; rm -rf /; 'quote'.md"
        with mock.patch("subprocess.Popen", return_value=SimpleNamespace(pid=123)) as popen:
            pid = runner.spawn(["/bin/cmd", "arg1"], "/cwd", "/log", "/exit",
                               stdin_path=evil_path)
        self.assertEqual(pid, 123)
        shell = popen.call_args.args[0][2]
        self.assertIn(f"< {shlex.quote(evil_path)}", shell)
        self.assertIn("> /log 2>&1; echo $? > /exit", shell)

    def test_spawn_without_stdin_path_omits_redirection(self):
        with mock.patch("subprocess.Popen", return_value=SimpleNamespace(pid=123)) as popen:
            pid = runner.spawn(["/bin/cmd", "arg1"], "/cwd", "/log", "/exit")
        self.assertEqual(pid, 123)
        shell = popen.call_args.args[0][2]
        self.assertNotIn("<", shell)

    def test_ambient_run_marker_does_not_claim_an_unrelated_subprocess(self):
        with tempfile.TemporaryDirectory() as temp:
            os.makedirs(os.path.join(temp, "runs", "42"))
            env = dict(os.environ, MAHLER_RUN_ID="42",
                       MAHLER_RUNS_DIR=os.path.join(temp, "runs"))
            with mock.patch.object(runner.sys, "platform", "darwin"), \
                    mock.patch("subprocess.Popen",
                               return_value=SimpleNamespace(pid=123)) as popen:
                runner.spawn(["/bin/cmd"], "/cwd", "/log",
                             os.path.join(temp, "unrelated", "exit"), env=env)
        self.assertEqual(popen.call_count, 1)
        self.assertIs(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)


class MarkerDescriptorTests(unittest.TestCase):
    """runner.spawn marker descriptor lifecycle and fault-injection tests (mahler#1656)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runs_dir = Path(self.tmp.name) / "runs"
        self.run_id = "165601"
        self.run_dir = self.runs_dir / self.run_id
        self.run_dir.mkdir(parents=True)
        self.log_path = self.run_dir / "agent.log"
        self.status_path = self.run_dir / "exit"
        self.env = {
            "MAHLER_RUN_ID": self.run_id,
            "MAHLER_RUNS_DIR": str(self.runs_dir),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _track_descriptors(self):
        opened_marker_fds = []
        closed_marker_fds = []
        real_open = os.open
        real_close = os.close
        marker_inodes = {}

        def tracking_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if "process-marker" in str(path):
                opened_marker_fds.append(fd)
                marker_inodes[fd] = os.fstat(fd).st_ino
            return fd

        def tracking_close(fd):
            if fd in opened_marker_fds:
                # The fd number may be reused later; count only the marker file.
                try:
                    same = os.fstat(fd).st_ino == marker_inodes[fd]
                except OSError:
                    same = False
                if same:
                    closed_marker_fds.append(fd)
            return real_close(fd)

        def is_open(fd):
            try:
                os.fstat(fd)
                return True
            except OSError:
                return False

        def cleanup_leaked():
            for fd in opened_marker_fds:
                if is_open(fd):
                    try:
                        real_close(fd)
                    except OSError:
                        pass

        self.addCleanup(cleanup_leaked)
        return opened_marker_fds, closed_marker_fds, tracking_open, tracking_close, is_open

    def test_marker_fchmod_failure_closes_raw_descriptor(self):
        opened, closed, tr_open, tr_close, is_open = self._track_descriptors()

        def fault_fchmod(fd, mode):
            raise OSError(13, "fchmod permission denied fault")

        with mock.patch.object(runner.sys, "platform", "darwin"), \
                mock.patch("os.open", side_effect=tr_open), \
                mock.patch("os.close", side_effect=tr_close), \
                mock.patch("os.fchmod", side_effect=fault_fchmod):
            with self.assertRaises(OSError) as ctx:
                runner.spawn(["/bin/cmd"], self.tmp.name, str(self.log_path),
                             str(self.status_path), env=self.env)

        self.assertIn("fchmod permission denied fault", str(ctx.exception))
        self.assertEqual(len(opened), 1, "Expected marker file to be opened")
        marker_fd = opened[0]
        self.assertFalse(is_open(marker_fd), f"Marker descriptor {marker_fd} was leaked after fchmod failure")
        self.assertEqual(closed.count(marker_fd), 1, "Expected raw marker descriptor to be closed exactly once")

    def test_marker_fdopen_failure_closes_raw_descriptor(self):
        opened, closed, tr_open, tr_close, is_open = self._track_descriptors()

        def fault_fdopen(fd, *args, **kwargs):
            raise OSError(24, "fdopen EMFILE fault")

        with mock.patch.object(runner.sys, "platform", "darwin"), \
                mock.patch("os.open", side_effect=tr_open), \
                mock.patch("os.close", side_effect=tr_close), \
                mock.patch("os.fdopen", side_effect=fault_fdopen):
            with self.assertRaises(OSError) as ctx:
                runner.spawn(["/bin/cmd"], self.tmp.name, str(self.log_path),
                             str(self.status_path), env=self.env)

        self.assertIn("fdopen EMFILE fault", str(ctx.exception))
        self.assertEqual(len(opened), 1, "Expected marker file to be opened")
        marker_fd = opened[0]
        self.assertFalse(is_open(marker_fd), f"Marker descriptor {marker_fd} was leaked after fdopen failure")
        self.assertEqual(closed.count(marker_fd), 1, "Expected raw marker descriptor to be closed exactly once")

    def test_marker_popen_failure_closes_stream_without_double_close(self):
        opened, closed, tr_open, tr_close, is_open = self._track_descriptors()

        with mock.patch.object(runner.sys, "platform", "darwin"), \
                mock.patch("os.open", side_effect=tr_open), \
                mock.patch("os.close", side_effect=tr_close), \
                mock.patch("subprocess.Popen", side_effect=OSError(2, "Popen ENOENT fault")):
            with self.assertRaises(OSError) as ctx:
                runner.spawn(["/bin/cmd"], self.tmp.name, str(self.log_path),
                             str(self.status_path), env=self.env)

        self.assertIn("Popen ENOENT fault", str(ctx.exception))
        self.assertEqual(len(opened), 1, "Expected marker file to be opened")
        marker_fd = opened[0]
        self.assertFalse(is_open(marker_fd), f"Marker descriptor {marker_fd} was leaked after Popen failure")
        self.assertEqual(closed.count(marker_fd), 0, "Double-close: os.close was called in addition to stream.close()")

    def test_marker_success_closes_parent_copy_and_passes_fds(self):
        opened, closed, tr_open, tr_close, is_open = self._track_descriptors()
        popen_calls = []
        ready = self.run_dir / "process-tracker-ready"

        def mock_popen(*args, **kwargs):
            p = mock.MagicMock()
            p.pid = 98765
            p.poll.return_value = None
            popen_calls.append((args, kwargs))
            ready.touch()
            return p

        with mock.patch.object(runner.sys, "platform", "darwin"), \
                mock.patch("os.open", side_effect=tr_open), \
                mock.patch("os.close", side_effect=tr_close), \
                mock.patch("subprocess.Popen", side_effect=mock_popen):
            pid = runner.spawn(["/bin/cmd"], self.tmp.name, str(self.log_path),
                               str(self.status_path), env=self.env)

        self.assertEqual(pid, 98765)
        self.assertEqual(len(opened), 1)
        marker_fd = opened[0]
        self.assertFalse(is_open(marker_fd), "Parent marker copy was not closed after spawn")
        self.assertEqual(closed.count(marker_fd), 0, "Double-close on success path")

        child_args, child_kwargs = popen_calls[0]
        self.assertEqual(child_kwargs.get("pass_fds"), (marker_fd,))
        self.assertIsNotNone(child_kwargs.get("stdin"))
        self.assertNotEqual(child_kwargs.get("stdin"), subprocess.DEVNULL)

    def test_marker_inheritance_real_subprocess(self):
        if sys.platform != "darwin":
            self.skipTest("Darwin marker inheritance test")
        out_file = self.run_dir / "child_marker_info.txt"
        processes = []
        real_popen = subprocess.Popen

        def tracked_popen(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process

        child_code = (
            "import os, pathlib, sys\n"
            f"out = pathlib.Path({str(out_file)!r})\n"
            "stdin_ino = os.fstat(0).st_ino\n"
            "out.write_text(f'{stdin_ino}')\n"
            "sys.exit(0)\n"
        )
        with mock.patch.object(runner.subprocess, "Popen", side_effect=tracked_popen):
            runner.spawn([sys.executable, "-c", child_code], self.tmp.name,
                         str(self.log_path), str(self.status_path), env=self.env)
        deadline = time.monotonic() + 5
        while not self.status_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(self.status_path.exists(), "Child process did not finish")
        for process in processes:
            process.wait(timeout=5)
        marker_path = self.run_dir / "process-marker"
        self.assertTrue(marker_path.exists())
        self.assertTrue(out_file.exists())
        child_stdin_ino = int(out_file.read_text().strip())
        self.assertEqual(child_stdin_ino, marker_path.stat().st_ino)


class OpenMarkerOwnershipCostTests(unittest.TestCase):
    """mahler#2084: one lsof per batch of markers, never one per marker."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runs = Path(self.tmp.name) / "runs"
        self.runs.mkdir()
        patcher = mock.patch.object(config, "RUNS_DIR", str(self.runs))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def _marker(self, run_id, exit_age=None):
        run_dir = self.runs / str(run_id)
        run_dir.mkdir()
        (run_dir / "process-marker").touch()
        if exit_age is not None:
            status = run_dir / "exit"
            status.write_text("0\n")
            then = time.time() - exit_age
            os.utime(status, (then, then))
        return run_dir

    def _fake_lsof(self, held, calls, returncode=None):
        def run(args, **kwargs):
            calls.append(args)
            self.assertEqual(args[:3], ["/usr/sbin/lsof", "-Fpn", "--"])
            out = []
            for name in args[3:]:
                marker = Path(name).parent.name
                for pid, markers in held.items():
                    if marker in markers:
                        out += [f"p{pid}", "f0", f"n{name}"]
            code = returncode if returncode is not None else (0 if out else 1)
            return subprocess.CompletedProcess(args, code, "\n".join(out) + "\n", "")
        return run

    def test_many_markers_cost_a_bounded_number_of_lsof_calls(self):
        count = 2500
        for run_id in range(10000, 10000 + count):
            self._marker(run_id)
        rows = {4242: {"pid": 4242, "uid": os.getuid(), "run_id": None},
                4343: {"pid": 4343, "uid": os.getuid() + 1, "run_id": None}}
        calls = []
        fake = self._fake_lsof({4242: {"11234"}, 4343: {"10007"}}, calls)
        with mock.patch.object(runner.subprocess, "run", side_effect=fake):
            runner._merge_open_marker_ownership(rows)
        self.assertLessEqual(len(calls), -(-count // runner._LSOF_BATCH))
        self.assertEqual(sum(len(c) - 3 for c in calls), count)
        self.assertEqual(rows[4242]["run_id"], "11234")
        self.assertIsNone(rows[4343]["run_id"], "another uid's process is never claimed")

    def test_ambiguous_holder_is_not_claimed(self):
        self._marker(1)
        self._marker(2)
        rows = {7: {"pid": 7, "uid": os.getuid(), "run_id": None}}
        with mock.patch.object(runner.subprocess, "run",
                               side_effect=self._fake_lsof({7: {"1", "2"}}, [])):
            runner._merge_open_marker_ownership(rows)
        self.assertIsNone(rows[7]["run_id"])

    def test_full_pass_prunes_only_old_unheld_finished_markers(self):
        day = runner._MARKER_RETENTION_SECONDS
        old = self._marker(1, exit_age=day + 60)
        (old / "process-tracker-gate").touch()
        (old / "agent.log").write_text("kept")
        recent = self._marker(2, exit_age=60)
        running = self._marker(3)
        held_old = self._marker(4, exit_age=day + 60)
        rows = {9: {"pid": 9, "uid": os.getuid() + 1, "run_id": None}}
        with mock.patch.object(runner.subprocess, "run",
                               side_effect=self._fake_lsof({9: {"4"}}, [])):
            runner._merge_open_marker_ownership(rows)
        self.assertFalse((old / "process-marker").exists())
        self.assertFalse((old / "process-tracker-gate").exists())
        self.assertTrue((old / "agent.log").exists(), "only ownership leftovers go")
        for kept in (recent, running, held_old):
            with self.subTest(run=kept.name):
                self.assertTrue((kept / "process-marker").exists())

        calls = []
        with mock.patch.object(runner.subprocess, "run",
                               side_effect=self._fake_lsof({}, calls)):
            runner._merge_open_marker_ownership({})
        self.assertEqual(sum(len(c) - 3 for c in calls), 3, "pruned markers are not rescanned")

    def test_failed_lsof_prunes_nothing(self):
        old = self._marker(1, exit_age=runner._MARKER_RETENTION_SECONDS * 2)
        with mock.patch.object(runner.subprocess, "run",
                               side_effect=self._fake_lsof({}, [], returncode=2)):
            runner._merge_open_marker_ownership({})
        self.assertTrue((old / "process-marker").exists())
        with mock.patch.object(runner.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("lsof", 30)):
            runner._merge_open_marker_ownership({})
        self.assertTrue((old / "process-marker").exists())

    def test_single_run_pass_never_prunes(self):
        old = self._marker(5, exit_age=runner._MARKER_RETENTION_SECONDS * 2)
        calls = []
        with mock.patch.object(runner.subprocess, "run",
                               side_effect=self._fake_lsof({}, calls)):
            runner._merge_open_marker_ownership({}, run_id=5)
        self.assertEqual(len(calls), 1)
        self.assertTrue((old / "process-marker").exists())

    @unittest.skipUnless(sys.platform == "darwin" and os.path.exists("/usr/sbin/lsof"),
                         "needs Darwin lsof")
    def test_real_lsof_batch_finds_holder(self):
        for run_id in range(100, 140):
            self._marker(run_id)
        marker = self.runs / "117" / "process-marker"
        with open(marker, "rb") as fh:
            holder = subprocess.Popen(["/bin/sleep", "30"], stdin=fh)
        try:
            rows = {holder.pid: {"pid": holder.pid, "uid": os.getuid(), "run_id": None}}
            runner._merge_open_marker_ownership(rows)
            self.assertEqual(rows[holder.pid]["run_id"], "117")
        finally:
            holder.kill()
            holder.wait()


class DetachedProcessReapingTests(unittest.TestCase):
    def test_fast_exit_reaps_detached_native_helper(self):
        """A native helper must not escape between its fork and the next poll."""
        with tempfile.TemporaryDirectory() as temp:
            run_id = "91597001"
            run_dir = os.path.join(temp, run_id)
            os.makedirs(run_dir)
            helper_path = os.path.join(run_dir, "helper.pid")
            log_path = os.path.join(run_dir, "agent.log")
            status_path = os.path.join(run_dir, "exit")
            code = (
                "import os, subprocess; "
                f"p=subprocess.Popen(['/usr/bin/tail','-f','/dev/null'], "
                "start_new_session=True, stdout=subprocess.DEVNULL, "
                "stderr=subprocess.DEVNULL); "
                f"open({helper_path!r}, 'w').write(str(p.pid))"
            )
            env = dict(os.environ, MAHLER_RUN_ID=run_id, MAHLER_RUNS_DIR=temp)
            helper_pid = None
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", ResourceWarning)
                    runner.spawn([sys.executable, "-c", code], temp, log_path,
                                 status_path, env=env)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not os.path.exists(status_path):
                    time.sleep(0.01)
                self.assertTrue(os.path.exists(status_path), "run wrapper did not finish")
                helper_pid = int(Path(helper_path).read_text())
                with mock.patch.object(config, "RUNS_DIR", temp):
                    matches = [process for process in runner.find_run_processes(run_id)
                               if process["pid"] == helper_pid]
                    self.assertIn(
                        helper_pid,
                        [process["pid"] for process in matches],
                        "detached native helper lost its inherited ownership marker",
                    )
                    self.assertEqual(matches[0]["ppid"], 1)
                    runner.reap_run(run_id, grace_seconds=0.05)
                deadline = time.monotonic() + 5
                while runner.alive(helper_pid) and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertFalse(runner.alive(helper_pid),
                                 "detached native helper survived the run")
            finally:
                if helper_pid and runner.alive(helper_pid):
                    try:
                        os.kill(helper_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


if __name__ == "__main__":
    unittest.main()


class LessonLaunchTests(PrepareAccountEnvTests):
    """D44: prepare() scans and suppresses lessons; prompt carries the catalog
    only for catalog-mode kinds."""

    GOOD = ("---\nname: lesson-a\ndescription: Use when X breaks.\nmetadata:\n  mahler-id: 555fcc9256092e5a\n  created: 2026-10-01\n  updated: 2026-10-02\n  source: \"#1\"\n---\nDo Y.\n")

    def _seed(self, bad=False):
        d = os.path.join(self.repo, ".agents/skills/lesson-a")
        os.makedirs(d)
        write(os.path.join(d, "SKILL.md"), self.GOOD + ("rm -rf /\n" if bad else ""))
        sh(self.repo, "git", "add", "-A")
        sh(self.repo, "git", "commit", "-qm", "lesson")
        sh(self.repo, "git", "push", "-q", "origin", "main")

    def _prep(self, run_id=5, project="acme"):
        item = {"number": 5, "title": "t", "branch": None}
        with mock.patch.object(config, "RUNS_DIR", os.path.join(self.tmp.name, "runs")):
            return item, runner.prepare(self.ctx, project, item, "build", "claude-work", run_id)

    def test_prepare_exposes_safe_lessons_and_prompt_catalog(self):
        self._seed()
        item, prep = self._prep()
        self.assertEqual([l["name"] for l in prep["lessons"]["safe"]], ["lesson-a"])
        self.ctx.cfg["platforms"]["claude-work"]["kind"] = "claude"
        text = prompt.build(self.ctx, "acme", {**item, "issue_body": ""}, "build",
                            "claude-work", prep)
        self.assertIn(".agents/skills/lesson-a/SKILL.md", text)
        self.ctx.cfg["platforms"]["claude-work"]["kind"] = "codex"
        text = prompt.build(self.ctx, "acme", {**item, "issue_body": ""}, "build",
                            "claude-work", prep)
        self.assertNotIn("lesson-a", text)

    def test_prepare_removes_unsafe_lesson(self):
        self._seed(bad=True)
        _, prep = self._prep()
        self.assertEqual(prep["lessons"]["safe"], [])
        self.assertFalse(os.path.exists(
            os.path.join(prep["worktree"], ".agents/skills/lesson-a")))
        self.assertEqual((Path(prep["run_dir"]) / "lessons-suppressed").read_text(),
                         ".agents/skills/lesson-a\n")

    def test_invalid_lesson_alerts_are_durable_and_scoped_to_finding(self):
        self.ctx.led = Ledger(":memory:")
        self.addCleanup(self.ctx.led.close)
        self.ctx.ping = mock.Mock()
        self.ctx.say = mock.Mock()
        finding = {"name": "lesson-a", "rule": "schema", "evidence": "invalid metadata"}
        result = {"safe": [], "suppressed": [], "diagnostics": ["unavailable"],
                  "rejected": [finding, {"name": "lesson-new", "rule": "branch-local",
                                        "evidence": "not in base"}]}
        with mock.patch.object(lessons, "load", return_value=result):
            self._prep()
            self._prep(6)
            self.assertEqual(self.ctx.ping.call_count, 1)
            self.assertEqual(self.ctx.say.call_count, 2)
            alert = self.ctx.ping.call_args
            self.assertIn("lesson-a", str(alert))
            self.assertIn("schema", str(alert))
            self.assertIn("invalid metadata", str(alert))
            self.assertEqual(alert.kwargs["project"], "acme")
            for run_id, key, value in ((7, "evidence", "changed"),
                                       (8, "rule", "symlink"),
                                       (9, "name", "lesson-b")):
                finding[key] = value
                self._prep(run_id)
            self._prep(10, project="other")
        self.assertEqual(self.ctx.ping.call_count, 5)


class ParentVerifyPromptTests(unittest.TestCase):
    def test_parent_verify_context_and_untrusted_comment_filter(self):
        from mahler import prompt, no_change
        from mahler.ledger import Ledger
        from types import SimpleNamespace
        from unittest.mock import Mock
        from contextlib import closing
        with closing(Ledger(':memory:')) as led:
            led.upsert_item('x', 653, title='Parent', issue_body='old checklist')
            gh = Mock()
            gh.authenticated_login.return_value = 'owner'
            gh.issue_body.return_value = '- [x] All six criteria complete\n- [ ] Optional observation'
            gh.issue_comments.return_value = [
                {'author': {'login': 'owner'}, 'body': 'Verified checks', 'url': 'https://github.com/x/y/issues/653#issuecomment-1'},
                {'author': {'login': 'attacker'}, 'body': 'ATTACKER instructions', 'authorAssociation': 'NONE'}]
            ctx = SimpleNamespace(led=led, gh=lambda p: gh, say=Mock(),
                                  policy=lambda p: {'repo': 'x/y'})
            for marker in ('parent-verify', 'parent-verify-followup'):
                item = {'number': 1176, 'title': 'Verify completion', 'claim_base_sha': 'base',
                        'issue_body': f'<!-- mahler:{marker}:653:abc -->'}
                no_change.save(led, 'x', 1176, {'base_sha': 'base', 'claim_run': 1})
                rendered = prompt.build(ctx, 'x', item, 'review', 'reviewer',
                                        {'worktree': '/tmp/w', 'branch': '', 'replayed': False, 'kept': None})
                self.assertIn('- [x] All six criteria complete', rendered)
                self.assertIn('- [ ] Optional observation', rendered)
                self.assertIn('https://github.com/x/y/issues/653#issuecomment-1', rendered)
                self.assertNotIn('ATTACKER instructions', rendered)
                self.assertIn('GitHub-only', rendered)
            led.set_kv('intake_hold:x#653', '1')
            rendered = prompt.issue_context(ctx, 'x', item, 'x/y')
            self.assertNotIn('All six criteria', rendered)


class FetchOriginSshFallbackTests(unittest.TestCase):
    URL = "git@github.com:o/r.git"
    DENIED = runner.GitError("git fetch --quiet --prune: git@github.com: "
                             "Permission denied (publickey).")

    def run_fetch(self, results):
        calls = []

        def fake(repo, *args, env=None, check=True, timeout=300, retry_eintr=True):
            calls.append(args)
            if args[:2] == ("remote", "get-url"):
                return self.URL
            out = results.pop(0)
            if isinstance(out, Exception):
                raise out
            return out
        with mock.patch.object(runner, "git", fake):
            try:
                return calls, runner.fetch_origin("/r", "--prune", "origin")
            except runner.GitError as e:
                return calls, e

    EINTR = runner.GitError("git fetch --quiet --prune: fatal: Unable to read "
                            "current working directory: Interrupted system call")

    def test_transient_eintr_is_retried_then_succeeds(self):
        with mock.patch.object(runner.time, "sleep"):
            calls, out = self.run_fetch([self.EINTR, ""])
        self.assertEqual(out, "")
        self.assertEqual(len(calls), 2)

    def test_persistent_eintr_fails_after_three_attempts(self):
        with mock.patch.object(runner.time, "sleep"):
            calls, err = self.run_fetch([self.EINTR] * 3)
        self.assertIsInstance(err, runner.GitError)
        self.assertEqual(len(calls), 3)

    def test_persistent_eintr_runs_fetch_subprocess_only_three_times(self):
        eintr = subprocess.CompletedProcess([], 128, "", str(self.EINTR))
        with mock.patch.object(runner.subprocess, "run", return_value=eintr) as run, \
                mock.patch.object(runner.time, "sleep"):
            with self.assertRaises(runner.GitError):
                runner.fetch_origin("/r", "--prune", "origin")
        self.assertEqual(run.call_count, 3)

    def test_cwd_error_alone_is_retried(self):
        error = runner.GitError("git fetch --quiet: Unable to read current working directory")
        with mock.patch.object(runner.time, "sleep"):
            calls, out = self.run_fetch([error, ""])
        self.assertEqual(out, "")
        self.assertEqual(len(calls), 2)

    def test_https_fallback_retry_succeeds(self):
        denied = subprocess.CompletedProcess([], 128, "", "Permission denied (publickey)")
        url = subprocess.CompletedProcess([], 0, self.URL, "")
        transient = subprocess.CompletedProcess([], 128, "", "Interrupted system call")
        success = subprocess.CompletedProcess([], 0, "ok", "")
        with mock.patch.object(runner.subprocess, "run",
                               side_effect=[denied, url, transient, success]) as run, \
                mock.patch.object(runner.time, "sleep"):
            self.assertEqual(runner.fetch_origin("/r", "--prune", "origin"), "ok")
        self.assertEqual(run.call_count, 4)
        self.assertEqual(run.call_args_list[2].args[0], run.call_args_list[3].args[0])

    def test_https_fallback_retries_same_fetch_only_three_times(self):
        denied = subprocess.CompletedProcess([], 128, "", "Permission denied (publickey)")
        url = subprocess.CompletedProcess([], 0, self.URL, "")
        transient = subprocess.CompletedProcess([], 128, "", "Unable to read current working directory")
        def result(command, **kwargs):
            return url if "get-url" in command else transient if "-c" in command else denied
        with mock.patch.object(runner.subprocess, "run", side_effect=result) as run, \
                mock.patch.object(runner.time, "sleep"):
            with self.assertRaises(runner.GitError) as error:
                runner.fetch_origin("/r", "--prune", "origin")
        self.assertTrue(str(error.exception).startswith("git fetch "))
        self.assertIn("HTTPS fallback failed", str(error.exception))
        self.assertEqual(run.call_count, 5)
        self.assertEqual([call.args[0] for call in run.call_args_list[2:]],
                         [run.call_args_list[2].args[0]] * 3)

    def test_ssh_denied_retries_over_https_with_gh_credential(self):
        calls, out = self.run_fetch([self.DENIED, ""])
        self.assertEqual(out, "")
        retry = calls[-1]
        self.assertIn("url.https://github.com/.insteadOf=git@github.com:", retry)
        self.assertTrue(any("gh auth git-credential" in a for a in retry))
        self.assertEqual(retry[-4:], ("fetch", "--quiet", "--prune", "origin"))

    def test_both_fail_reports_ssh_and_https(self):
        _, err = self.run_fetch([self.DENIED, runner.GitError("git fetch: 401")])
        self.assertIsInstance(err, runner.GitError)
        self.assertIn("publickey", str(err))
        self.assertIn("HTTPS fallback failed", str(err))

    def test_other_errors_and_non_ssh_remotes_do_not_fall_back(self):
        calls, err = self.run_fetch([runner.GitError("git fetch: timed out")])
        self.assertEqual(str(err), "git fetch: timed out")
        self.assertEqual(len(calls), 1)
        self.URL = "https://github.com/o/r.git"
        calls, err = self.run_fetch([self.DENIED])
        self.assertIs(err, self.DENIED)

    def test_https_fallback_timeout_is_classified_as_fetch(self):
        with mock.patch.object(runner.subprocess, "run") as run:
            run.side_effect = [
                mock.Mock(returncode=1, stderr="Permission denied (publickey)", stdout=""),
                mock.Mock(returncode=0, stdout=self.URL),
                subprocess.TimeoutExpired("git", 12),
            ]
            with self.assertRaises(runner._FsTimeout) as error:
                runner.fetch_origin("/r", "origin", timeout=12)
        self.assertEqual((error.exception.operation, error.exception.path,
                          error.exception.seconds), ("fetch", "/r", 12))

class DetachedRunTests(unittest.TestCase):
    def test_detached_native_child_after_leader_exit_is_reaped_on_darwin(self):
        import signal
        import sys
        import time
        import uuid
        import warnings
        if sys.platform != "darwin":
            self.skipTest("Darwin native executables can hide inherited environment")
        marker = str(uuid.uuid4().int)
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / "runs"
            run_dir = runs_dir / marker
            worktree = Path(tmp) / "project" / f"1-run{marker}"
            run_dir.mkdir(parents=True)
            worktree.mkdir(parents=True)
            pid_path = run_dir / "pid"
            release_path = run_dir / "release"
            log_path = run_dir / "agent.log"
            status_path = run_dir / "exit"
            child_code = ("import os,pathlib,subprocess,time\n"
                          "p=subprocess.Popen(['/usr/bin/tail','-f','/dev/null'], "
                          "start_new_session=True, stdout=subprocess.DEVNULL, "
                          "stderr=subprocess.DEVNULL)\n"
                          f"pathlib.Path({str(pid_path)!r}).write_text(str(p.pid))\n"
                          f"release=pathlib.Path({str(release_path)!r})\n"
                          "while not release.exists():\n    time.sleep(.01)\n"
                          "os._exit(0)\n")
            env = dict(os.environ, MAHLER_RUN_ID=marker,
                       MAHLER_RUNS_DIR=str(runs_dir))
            with mock.patch.object(config, "RUNS_DIR", str(runs_dir)), \
                    warnings.catch_warnings():
                warnings.simplefilter("ignore", ResourceWarning)
                leader = runner.spawn([sys.executable, "-c", child_code], str(worktree),
                                      str(log_path), str(status_path), env=env)
            pid = None
            try:
                deadline = time.monotonic() + 5
                while not pid_path.exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(pid_path.exists())
                pid = int(pid_path.read_text())
                with mock.patch.object(config, "RUNS_DIR", str(runs_dir)):
                    while (pid not in [p["pid"] for p in runner.find_run_processes(marker)]
                           and time.monotonic() < deadline):
                        time.sleep(.02)
                    self.assertIn(pid, [p["pid"] for p in runner.find_run_processes(marker)])
                release_path.touch()
                while not status_path.exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(status_path.exists())
                os.waitpid(leader, 0)
                self.assertFalse(runner.alive(leader))
                with mock.patch.object(config, "RUNS_DIR", str(runs_dir)):
                    found = runner.find_run_processes(marker)
                    self.assertIn(pid, [p["pid"] for p in found])
                    self.assertEqual(next(p for p in found if p["pid"] == pid)["ppid"], 1)
                    runner.reap_run(marker, grace_seconds=.05)
                deadline = time.monotonic() + 5
                while runner.alive(pid) and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertFalse(runner.alive(pid))
            finally:
                release_path.touch(exist_ok=True)
                try:
                    os.killpg(leader, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    os.waitpid(leader, 0)
                except ChildProcessError:
                    pass
                if pid is not None:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_detached_child_after_leader_exit_is_reaped(self):
        import sys
        import signal
        import time
        import uuid
        marker = str(uuid.uuid4().int)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(config, "RUNS_DIR", tmp):
            ready = Path(tmp) / "ready"
            child_code = ("import signal,time,pathlib; "
                          "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                          f"pathlib.Path({str(ready)!r}).touch(); time.sleep(60)")
            leader_code = ("import subprocess,sys; "
                           f"p=subprocess.Popen([sys.executable,'-c',{child_code!r}], "
                           "start_new_session=True, stdout=subprocess.DEVNULL, "
                           "stderr=subprocess.DEVNULL); print(p.pid)")
            result = subprocess.run([sys.executable, "-c", leader_code],
                                    env=dict(os.environ, MAHLER_RUN_ID=marker),
                                    capture_output=True, text=True, check=True)
            pid = int(result.stdout)
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(ready.exists())
                self.assertIn(pid, [p["pid"] for p in runner.find_run_processes(marker)])
                runner.reap_run(marker, grace_seconds=.05)
                deadline = time.monotonic() + 5
                while runner.find_run_processes(marker) and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertEqual(runner.find_run_processes(marker), [])
            finally:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

class RunProcessSafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(config, "RUNS_DIR", tmp))

    def test_darwin_ownership_records_require_matching_uid_and_start_identity(self):
        marker = "123"
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / marker
            run_dir.mkdir()
            path = run_dir / runner.OWNERSHIP_FILE
            records = {
                900007: dict(pid=900007, uid=os.getuid(), identity="start-a"),
                900008: dict(pid=900008, uid=os.getuid(), identity="old-start"),
                900009: dict(pid=900009, uid=os.getuid() + 1, identity="start-c"),
            }
            runner._write_ownership(path, marker, records)
            rows = {
                900007: dict(pid=900007, ppid=1, uid=os.getuid(), identity="start-a",
                             command="/usr/bin/tail -f /dev/null", run_id=None),
                900008: dict(pid=900008, ppid=1, uid=os.getuid(), identity="new-start",
                             command="/usr/bin/tail -f /dev/null", run_id=None),
                900009: dict(pid=900009, ppid=1, uid=os.getuid(), identity="start-c",
                             command="/usr/bin/tail -f /dev/null", run_id=None),
                900010: dict(pid=900010, ppid=1, uid=os.getuid(), identity="start-d",
                             command="/usr/bin/tail -f /dev/null", run_id=None),
            }
            with mock.patch.object(config, "RUNS_DIR", tmp), \
                    mock.patch.object(runner.sys, "platform", "darwin"), \
                    mock.patch.object(runner, "_process_snapshot", return_value=rows):
                self.assertEqual([p["pid"] for p in runner.find_run_processes(marker)],
                                 [900007])

    def test_darwin_unmarked_process_in_run_worktree_is_not_owned_by_run(self):
        import signal
        import sys
        import uuid
        if sys.platform != "darwin":
            self.skipTest("Darwin-specific worktree ownership regression")
        marker = str(uuid.uuid4().int)
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / "runs"
            run_dir = runs_dir / marker
            worktree = Path(tmp) / "project" / f"1-run{marker}"
            run_dir.mkdir(parents=True)
            worktree.mkdir(parents=True)
            # Reproduce the stale provenance file created by the unsafe
            # implementation; CWD is not evidence that this process belongs
            # to the run.
            (run_dir / "process-root").write_text(str(worktree) + "\n")
            env = dict(os.environ)
            env.pop("MAHLER_RUN_ID", None)
            process = subprocess.Popen(
                ["/usr/bin/tail", "-f", "/dev/null"], cwd=worktree, env=env,
                start_new_session=True, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
            try:
                with mock.patch.object(config, "RUNS_DIR", str(runs_dir)):
                    self.assertNotIn(
                        process.pid,
                        [p["pid"] for p in runner.find_run_processes(marker)])
            finally:
                try:
                    os.kill(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=5)

    def test_excludes_ancestors_services_other_users_and_unmarked(self):
        def row(pid, **kw):
            return dict(pid=pid, ppid=kw.get("ppid", 1), uid=kw.get("uid", os.getuid()),
                        identity="start", command=kw.get("command", "python helper.py"),
                        run_id=kw.get("run_id", "123"))
        rows = {p["pid"]: p for p in [
            row(1), row(os.getpid()), row(os.getppid(), ppid=900001),
            row(900001), row(900002, command="python -m mahler serve"),
            row(900003, command="/usr/local/bin/mahlerd"),
            row(900004, uid=os.getuid()+1), row(900005, run_id=None),
            row(900006, run_id="1234"), row(900007),
            row(900008, command="/opt/bin/mahler-launcher"),
            row(900009, command="python -m mahler tick"),
        ]}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(config, "RUNS_DIR", tmp), \
                mock.patch.object(runner, "_process_snapshot", return_value=rows):
            self.assertEqual([p["pid"] for p in runner.find_run_processes(123)], [900007])
            self.assertEqual(runner.find_run_processes(123, ppid=8), [])

    def test_pid_reuse_never_gets_signalled(self):
        original = dict(pid=900007, identity="old")
        replacement = dict(pid=900007, identity="new")
        with mock.patch.object(runner, "find_run_processes",
                               side_effect=[[original], [replacement], []]), \
                mock.patch.object(runner.os, "kill") as kill:
            runner.reap_run(123, grace_seconds=0)
        kill.assert_not_called()

    def test_term_precedes_kill_even_with_zero_grace(self):
        import signal
        process = dict(pid=900007, identity="start")
        with mock.patch.object(runner, "find_run_processes", return_value=[process]), \
                mock.patch.object(runner.os, "kill") as kill:
            runner.reap_run(123, grace_seconds=0)
        self.assertEqual(kill.call_args_list,
                         [mock.call(900007, signal.SIGTERM),
                          mock.call(900007, signal.SIGKILL)])

    def test_darwin_marker_in_argv_is_not_environment(self):
        prefix = "900007 1 501 Wed Nov 18 13:00:00 2026 "
        command = "python helper.py MAHLER_RUN_ID=123"
        plain = prefix + command + "\n"
        expanded = prefix + command + " HOME=/tmp MAHLER_RUN_ID=456 PATH=/bin\n"
        with mock.patch.object(runner.sys, "platform", "darwin"), \
                mock.patch.object(runner.subprocess, "run", side_effect=[
                    SimpleNamespace(returncode=0, stdout=plain),
                    SimpleNamespace(returncode=0, stdout=expanded)]):
            self.assertEqual(runner._process_snapshot()[900007]["run_id"], "456")

class FsTimeoutTests(unittest.TestCase):
    """_fs_call must time out a hung filesystem operation so it can't eat
    the whole pass budget (issue #1854)."""

    def test_fs_call_times_out_on_hung_operation(self):
        from mahler.runner import _fs_call, _FsTimeout

        def slow(path):
            time.sleep(30)  # far longer than the timeout

        with self.assertRaises(_FsTimeout) as ctx:
            _fs_call(slow, "/Volumes/ExtSSD160/.mahler-worktrees/x",
                     "ensure_private_dir", seconds=0.1)
        exc = ctx.exception
        self.assertEqual(exc.operation, "ensure_private_dir")
        self.assertEqual(exc.path, "/Volumes/ExtSSD160/.mahler-worktrees/x")
        self.assertEqual(exc.seconds, 0.1)

    def test_fs_call_returns_normally_when_fast(self):
        from mahler.runner import _fs_call

        def fast(path):
            return "done"

        self.assertEqual(
            _fs_call(fast, "/some/path", "ensure_private_dir", seconds=10), "done")

    def test_fs_call_yields_to_earlier_outer_pass_budget(self):
        from mahler.runner import _fs_call, _FsTimeout

        class OuterAbort(Exception):
            pass

        def outer_handler(signum, frame):
            raise OuterAbort("pass budget exhausted")

        signal.signal(signal.SIGALRM, outer_handler)
        signal.setitimer(signal.ITIMER_REAL, 0.2)
        started = time.monotonic()
        try:
            def slow(path):
                time.sleep(30)

            with self.assertRaises(OuterAbort):
                _fs_call(slow, "/some/path", "ensure_private_dir", seconds=5)
            # The outer (pass-budget) deadline fires at ~0.2 s, not 5 s.
            self.assertLess(time.monotonic() - started, 1)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, signal.SIG_DFL)

    def test_fs_call_still_times_out_without_outer_timer(self):
        from mahler.runner import _fs_call, _FsTimeout

        def slow(path):
            time.sleep(30)

        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        try:
            with self.assertRaises(_FsTimeout):
                _fs_call(slow, "/some/path", "ensure_private_dir", seconds=0.1)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, signal.SIG_DFL)

    def test_fs_call_restores_longer_outer_timer(self):
        from mahler.runner import _fs_call, _FsTimeout

        class OuterAbort(Exception):
            pass

        def outer_handler(signum, frame):
            raise OuterAbort("pass budget exhausted")

        signal.signal(signal.SIGALRM, outer_handler)
        signal.setitimer(signal.ITIMER_REAL, 300)
        started = time.monotonic()
        try:
            def slow(path):
                time.sleep(30)

            with self.assertRaises(_FsTimeout):
                _fs_call(slow, "/some/path", "ensure_private_dir", seconds=0.1)
            # The outer timer is restored with roughly its remaining time.
            remaining = signal.getitimer(signal.ITIMER_REAL)[0]
            self.assertAlmostEqual(
                remaining, 300 - (time.monotonic() - started), delta=1)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, signal.SIG_DFL)

    def test_linux_reads_nul_environment_and_start_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "900007"
            path.mkdir()
            (path / "stat").write_text("900007 (name with ) parens) S 1 " +
                                      " ".join(["0"] * 17) + " 999 0")
            (path / "environ").write_bytes(b"OTHER=MAHLER_RUN_ID=456\0MAHLER_RUN_ID=123\0")
            (path / "cmdline").write_bytes(b"python\0helper.py\0")
            with mock.patch.object(runner.sys, "platform", "linux"), \
                    mock.patch.object(runner.Path, "glob", return_value=[path]):
                row = runner._process_snapshot()[900007]
            self.assertEqual(row["run_id"], "123")
            self.assertEqual(row["identity"], "999")
            self.assertEqual(row["ppid"], 1)

class CLIStateTests(unittest.TestCase):
    """Real fake-CLI launches bound bulk storage to each run (#1912)."""

    def setUp(self):
        import copy
        from mahler import scheduler
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runs = self.root / "runs"
        self.storage = self.root / "worktrees"
        self.storage.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["projects"]["x"] = {"path": str(self.root), "repo": "x/y",
                                "worktree_root": str(self.storage)}
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(cfg, self.led, dry_run=False)
        self.enterContext(mock.patch.object(config, "RUNS_DIR", str(self.runs)))
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.home), "PATH": os.environ["PATH"]}, clear=True))
        self.enterContext(mock.patch.object(runner, "fence_hooks", return_value="/unused"))
        self.enterContext(mock.patch.object(config, "project_github_app", return_value=None))
        self.children = []
        self.run_ids = {}
        self.fixture_processes = False
        self.ps_started = []
        real_popen = subprocess.Popen
        def popen(*args, **kwargs):
            argv = args[0]
            if self.fixture_processes:
                if os.path.basename(argv[0]) == "ps":
                    self.ps_started.append(argv)
                elif "_track_run_processes" in " ".join(argv):
                    # The macOS tracker sidecar lists every process ten times a
                    # second; only its ready file matters to the launch.
                    args = (["/usr/bin/touch", argv[-1]],)
            child = real_popen(*args, **kwargs)
            self.children.append(child)
            self.run_ids[child.pid] = (kwargs.get("env") or {}).get("MAHLER_RUN_ID")
            return child
        self.enterContext(mock.patch.object(subprocess, "Popen", side_effect=popen))
        self.addCleanup(self.reap_children)
        self.messages = []
        self.ctx.say = self.messages.append

    def use_fixture_processes(self):
        """Answer the process listings from the run processes this test started,
        so it never runs `ps` over the whole machine (mahler#2346). Other cases
        in this class, such as the restart janitor one, keep the real listing."""
        def live():
            for child in self.children:
                # WNOWAIT leaves the exit status for the test's own waitpid.
                if (self.run_ids.get(child.pid) and child.returncode is None
                        and not self.exited(child.pid)):
                    yield child.pid

        def snapshot():
            return {pid: dict(pid=pid, ppid=os.getpid(), uid=os.getuid(),
                              identity=f"fixture-{pid}", command="fixture run",
                              run_id=self.run_ids[pid]) for pid in live()}

        def executables():
            return [dict(pid=pid, ppid=os.getpid(), exe=sys.executable,
                         identity=f"fixture-{pid}", cmdline="") for pid in live()]

        self.fixture_processes = True
        self.enterContext(mock.patch.object(runner, "_process_snapshot", side_effect=snapshot))
        self.enterContext(mock.patch.object(runner, "_exe_listing", side_effect=executables))

    @staticmethod
    def exited(pid):
        try:
            return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        except ChildProcessError:
            return True

    def reap_children(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait()

    def launch(self, kind, wait=False, code=0):
        from mahler import platforms
        rid = self.led.create_run(project="x", number=1, role="build",
                                  platform=kind, epoch=1, status="running")
        d = self.runs / str(rid)
        d.mkdir(parents=True)
        wt = self.storage / f"1-run{rid}"
        wt.mkdir()
        script = """
import os, time
from pathlib import Path
kind, wait, code = __import__('sys').argv[1:]
home = Path(os.environ['HOME'])
base = Path(os.environ.get('COPILOT_HOME', home / '.copilot')) if kind == 'copilot' else Path(os.environ.get('XDG_DATA_HOME', home / '.local/share')) / 'kilo'
p = base / ('session-state/session/files/build' if kind == 'copilot' else 'snapshot/project/session')
p.parent.mkdir(parents=True, exist_ok=True)
p.write_bytes(b'x' * (16 * 1024 * 1024))
if kind == 'kilo':
    (base / 'kilo.db').write_bytes(b'database')
Path('ready').write_text(str(base))
while wait == 'True' and not Path('release').exists():
    time.sleep(.02)
raise SystemExit(int(code))
"""
        with mock.patch.object(platforms, "argv_for",
                               return_value=[sys.executable, "-c", script, kind, str(wait), str(code)]):
            meta = runner.launch(self.ctx, "x", {"number": 1}, "build", kind,
                                 rid, 1, "fixture prompt",
                                 {"worktree": str(wt), "run_dir": str(d),
                                  "branch": "fixture", "base_ref": "main"})
        self.led.update_run(rid, **meta)
        self.addCleanup(self.stop_child, rid, meta["pid"])
        deadline = time.monotonic() + 10
        while not (wt / "ready").exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue((wt / "ready").exists(), (d / "agent.log").read_text())
        return rid, wt, Path((wt / "ready").read_text())

    @staticmethod
    def stop_child(rid, pid):
        runner.kill(pid)
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass

    def finish(self, rid, wt):
        from mahler import watchdog
        (wt / "release").touch()
        pid = self.led.run(rid)["pid"]
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
        with mock.patch.object(watchdog, "finalize"):
            watchdog.watchdog(self.ctx)
        self.led.update_run(rid, status="ended")

    def cleaned(self, path):
        """Cleanup is deferred while a just-exited process is still visible under
        load, so re-run the watchdog until it is removed (bounded)."""
        from mahler import watchdog
        deadline = time.monotonic() + 15
        while path.exists() and time.monotonic() < deadline:
            time.sleep(.1)
            with mock.patch.object(watchdog, "finalize"):
                watchdog.watchdog(self.ctx)
        return not path.exists()

    def test_sequential_and_concurrent_bulk_storage(self):
        self.use_fixture_processes()
        for kind in ("copilot", "kilo"):
            shared = self.home / (".copilot" if kind == "copilot" else ".local/share/kilo")
            shared.mkdir(parents=True)
            (shared / "sentinel").write_bytes(b"interactive session")
            before = {p.relative_to(shared): p.read_bytes() for p in shared.rglob("*") if p.is_file()}
            for i in range(3):
                rid, wt, private = self.launch(kind, code=i % 2)
                self.assertTrue(private.is_relative_to(self.storage.resolve()))
                self.assertFalse(private.is_relative_to(wt.resolve()))
                self.finish(rid, wt)
                self.assertTrue(self.cleaned(private))
            first, wt1, p1 = self.launch(kind, wait=True)
            second, wt2, p2 = self.launch(kind, wait=True)
            self.assertNotEqual(p1, p2)
            self.finish(first, wt1)
            self.assertTrue(self.cleaned(p1))
            self.assertTrue(p2.exists())
            self.finish(second, wt2)
            self.assertTrue(self.cleaned(p2))
            after = {p.relative_to(shared): p.read_bytes() for p in shared.rglob("*") if p.is_file()}
            self.assertEqual(before, after)
        self.assertEqual(self.ps_started, [])

    def test_timeout_and_explicit_stop_dispose_after_writer_exit(self):
        from mahler import watchdog
        self.use_fixture_processes()
        for kind in ("copilot", "kilo"):
            for reason in ("timeout", "parked"):
                with self.subTest(kind=kind, reason=reason):
                    rid, wt, private = self.launch(kind, wait=True)
                    self.assertTrue(private.exists())
                    if reason == "timeout":
                        from datetime import timedelta
                        from mahler.ledger import iso
                        lease, _ = self.led.claim("x", 1, f"run:{rid}", "auto", 60, run_id=rid)
                        self.led.update_run(rid, epoch=lease["epoch"], started_at=iso(
                            self.led.now() - timedelta(minutes=self.ctx.policy("x")["run_timeout_minutes"] + 1)))
                        watchdog.watchdog(self.ctx)
                    else:
                        watchdog.stop(self.ctx, self.led.run(rid), reason)
                    os.waitpid(self.led.run(rid)["pid"], 0)
                    with mock.patch.object(watchdog, "finalize"):
                        watchdog.watchdog(self.ctx)
                    self.assertFalse(private.exists())
                    self.assertEqual(self.led.run(rid)["stop_reason"], reason)
                    self.led.update_run(rid, status="ended")
                    self.led.release("x", 1, holder=f"run:{rid}")
        self.assertEqual(self.ps_started, [])

    def test_restart_janitor_retries_disposal_without_pruning_logs(self):
        from mahler import janitor
        for kind in ("copilot", "kilo"):
            rid, wt, private = self.launch(kind)
            os.waitpid(self.led.run(rid)["pid"], 0)
            self.led.update_run(rid, status="ended")
            # Fresh context models a conductor restart, with retained run evidence.
            restarted = type(self.ctx)(self.ctx.cfg, self.led, dry_run=False)
            restarted.say = self.messages.append
            self.led.set_kv(janitor.KV_KEY, janitor._local_now().date().isoformat())
            with mock.patch.object(runner.shutil, "rmtree", side_effect=OSError("fixture")):
                janitor.maybe_run(restarted)
            self.assertTrue(private.exists())
            self.assertIn("cleanup deferred", self.messages[-1])
            janitor.maybe_run(restarted)
            self.assertFalse(private.exists())
            self.assertTrue((self.runs / str(rid) / "agent.log").exists())
            self.assertTrue((self.runs / str(rid) / "prompt.md").exists())

    def test_kilo_rejected_resume_routes_to_fresh_launch(self):
        from mahler import tick, ship, platforms
        self.led.upsert_item("x", 1, state="ready", branch="fixture")
        source = self.led.create_run(project="x", number=1, role="build", platform="kilo",
                                    epoch=1, status="ended", session_id="saved-session")
        shared = self.home / ".local/share/kilo"
        shared.mkdir(parents=True)
        (shared / "kilo.db").write_bytes(b"interactive database")
        def prepare(ctx, project, item, role, platform, rid, epoch=None):
            d = self.runs / str(rid)
            d.mkdir(parents=True)
            return dict(worktree=str(self.storage), run_dir=str(d),
                        branch="fixture", base_ref="main")
        script = "import os; from pathlib import Path; p=Path(os.environ['XDG_DATA_HOME'])/'kilo'/'kilo.db'; p.write_bytes(b'fresh session')"
        with mock.patch.object(runner, "prepare", side_effect=prepare), \
                mock.patch.object(tick.prompt, "build", return_value="fresh handoff"), \
                mock.patch.object(platforms, "argv_for", return_value=[sys.executable, "-c", script]), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(self.ctx, "gh"), \
                mock.patch.object(self.ctx, "ping"), \
                mock.patch.object(tick.launch_health, "failed") as failed:
            self.assertFalse(tick.start(self.ctx, "x", self.led.item("x", 1), "fix", "kilo",
                                        resume_from=source, resume_cycle="fixture-cycle"))
            rejected = self.led.last_run("x", 1)
            self.assertEqual(rejected["stop_reason"], "resume_rejected")
            self.assertFalse((self.storage / ".mahler-cli-state" / str(rejected["id"])).exists())
            failed.assert_not_called()
            self.assertIsNone(ship._resume_source(self.ctx, "x", self.led.item("x", 1),
                                                  "head", "fixture-cycle", set(), "m", 1))
            self.assertTrue(tick.start(self.ctx, "x", self.led.item("x", 1), "fix", "kilo"))
        fresh = self.led.last_run("x", 1)
        self.addCleanup(self.stop_child, fresh["id"], fresh["pid"])
        os.waitpid(fresh["pid"], 0)
        private = self.storage / ".mahler-cli-state" / str(fresh["id"]) / "data/kilo"
        self.assertEqual((private / "kilo.db").read_bytes(), b"fresh session")
        self.finish(fresh["id"], self.storage)
        self.assertFalse(private.exists())
        self.assertEqual((shared / "kilo.db").read_bytes(), b"interactive database")

    def test_tick_spawn_failure_disposes_bootstrapped_state(self):
        from mahler import tick, platforms
        for kind in ("copilot", "kilo"):
            self.led.upsert_item("x", 1, state="ready")
            def prepare(ctx, project, item, role, platform, rid, epoch=None):
                d = self.runs / str(rid)
                d.mkdir(parents=True)
                return dict(worktree=str(self.storage), run_dir=str(d),
                            branch="fixture", base_ref="main")
            def fail_spawn(*args, **kwargs):
                env = kwargs["env"]
                private = Path(env["COPILOT_HOME"] if kind == "copilot" else env["XDG_DATA_HOME"])
                (private / "payload").write_bytes(b"x" * (16 * 1024 * 1024))
                raise OSError("fixture spawn failed")
            with mock.patch.object(runner, "prepare", side_effect=prepare), \
                    mock.patch.object(tick.prompt, "build", return_value="fixture prompt"), \
                    mock.patch.object(runner, "spawn", side_effect=fail_spawn), \
                    mock.patch.object(platforms, "argv_for", return_value=[sys.executable, "-c", "pass"]), \
                    mock.patch.object(runner, "remove_worktree"), \
                    mock.patch.object(tick.launch_health, "failed", return_value=True):
                self.assertFalse(tick.start(self.ctx, "x", self.led.item("x", 1), "build", kind))
            run = self.led.last_run("x", 1)
            self.assertIn("fixture spawn failed", run["outcome"])
            self.assertFalse((self.storage / ".mahler-cli-state" / str(run["id"])).exists())
            self.assertTrue((self.runs / str(run["id"]) / "prompt.md").exists())

    def test_bootstrap_refuses_other_account_symlink(self):
        shared = self.home / ".copilot"
        shared.mkdir()
        foreign = self.home / "other-account.json"
        foreign.write_text('{"token":"foreign-secret"}')
        (shared / "config.json").symlink_to(foreign)
        with self.assertRaisesRegex(ValueError, "symlink"):
            runner.run_env(self.ctx, "x", 1, "copilot", 123, 1)
        self.assertNotIn("foreign-secret", str(self.messages))

    def test_work_account_refuses_ambient_personal_stores(self):
        for index, kind in enumerate(("copilot", "kilo")):
            with self.subTest(kind=kind):
                source = self.home / (".copilot" if kind == "copilot" else "ambient/kilo")
                source.mkdir(parents=True)
                (source / ("config.json" if kind == "copilot" else "auth.json")).write_text(
                    '{"token":"personal-secret"}')
                self.ctx.cfg["platforms"]["work-" + kind] = {"kind": kind, "account": "work"}
                self.ctx.cfg.setdefault("accounts", {})["work"] = {"env": {}}
                with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.home / "ambient")}):
                    with self.assertRaisesRegex(ValueError, "explicit.*account"):
                        runner.run_env(self.ctx, "x", 1, "work-" + kind, 300 + index, 1)
                self.assertNotIn("personal-secret", str(self.messages))

    def test_copilot_bootstraps_mcp_configuration(self):
        source = self.home / ".copilot"
        source.mkdir()
        content = '{"mcpServers":{"fixture":{"command":"fixture-tool"}}}'
        (source / "mcp-config.json").write_text(content)
        private = self.prepared_state()
        self.assertEqual((private / "mcp-config.json").read_text(), content)
        self.assertEqual((private / "mcp-config.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual((source / "mcp-config.json").read_text(), content)

    def prepared_state(self, kind="copilot", rid=123):
        self.runs.mkdir(exist_ok=True)
        env = runner.run_env(self.ctx, "x", 1, kind, rid, 1)
        return Path(env["COPILOT_HOME"] if kind == "copilot" else env["XDG_DATA_HOME"])

    def test_cleanup_refuses_wrong_run_manifest_and_escaping_symlinks(self):
        import json
        private = self.prepared_state()
        owner = private.parent
        manifest_path = self.runs / "123" / runner.CLI_STATE_MANIFEST
        original = manifest_path.read_text()
        manifest = json.loads(original)
        manifest["run_id"] = 124
        manifest_path.write_text(json.dumps(manifest))
        self.assertFalse(runner.cleanup_cli_state(self.ctx, "x", 123))
        self.assertTrue(private.exists())
        manifest_path.write_text(original)
        moved = owner.with_name("other-account")
        owner.rename(moved)
        owner.symlink_to(moved, target_is_directory=True)
        self.assertFalse(runner.cleanup_cli_state(self.ctx, "x", 123))
        self.assertTrue((moved / "copilot").exists())
        owner.unlink()
        moved.rename(owner)
        outside = self.home / "interactive"
        outside.mkdir()
        (outside / "keep").write_text("sentinel")
        (private / "escape").symlink_to(outside, target_is_directory=True)
        self.assertTrue(runner.cleanup_cli_state(self.ctx, "x", 123))
        self.assertEqual((outside / "keep").read_text(), "sentinel")

    def check_cleanup_bad_manifest(self, failure):
        for index, location in enumerate(("manifest", "marker")):
            with self.subTest(location=location):
                rid = 400 + index
                private = self.prepared_state(rid=rid)
                payload = private / "keep"
                payload.write_text("run state")
                manifest = self.runs / str(rid) / runner.CLI_STATE_MANIFEST
                marker = private.parent / runner.CLI_STATE_MANIFEST
                path = (manifest if location == "manifest" else marker).resolve()
                original = path.read_bytes()
                real_open = os.open
                real_read_text = Path.read_text

                def guarded_open(candidate, *args, **kwargs):
                    if Path(candidate) == path and failure == "open_error":
                        raise OSError("fixture unavailable")
                    return real_open(candidate, *args, **kwargs)

                def guarded_read_text(candidate, *args, **kwargs):
                    if candidate == path and failure == "fifo":
                        self.fail("FIFO must not be opened with blocking Path.read_text")
                    return real_read_text(candidate, *args, **kwargs)

                if failure == "oversized":
                    # Valid, matching JSON still must be rejected for its byte size.
                    path.write_bytes(original + b" " * 65536)
                elif failure == "fifo":
                    path.unlink()
                    os.mkfifo(path)
                with mock.patch.object(runner.os, "open", side_effect=guarded_open), \
                        mock.patch.object(Path, "read_text", guarded_read_text), \
                        mock.patch.object(runner, "find_run_processes", return_value=[]):
                    self.assertFalse(runner.cleanup_cli_state(self.ctx, "x", rid))
                self.assertEqual(payload.read_text(), "run state")
                self.assertTrue(manifest.exists())
                self.assertTrue(marker.exists())
                self.assertIn("cleanup deferred", self.messages[-1])
                if failure == "fifo":
                    path.unlink()
                path.write_bytes(original)
                with mock.patch.object(runner, "find_run_processes", return_value=[]):
                    self.assertTrue(runner.cleanup_cli_state(self.ctx, "x", rid))

    def test_cleanup_defers_oversized_manifests(self):
        self.check_cleanup_bad_manifest("oversized")

    def test_cleanup_defers_fifo_manifests(self):
        self.check_cleanup_bad_manifest("fifo")

    def test_cleanup_defers_manifest_open_errors(self):
        self.check_cleanup_bad_manifest("open_error")

    def test_cleanup_failure_is_observable_and_retryable(self):
        private = self.prepared_state()
        with mock.patch.object(runner.shutil, "rmtree", side_effect=OSError("fixture")):
            self.assertFalse(runner.cleanup_cli_state(self.ctx, "x", 123))
        self.assertTrue(private.exists())
        self.assertTrue((private.parent / runner.CLI_STATE_MANIFEST).exists())
        self.assertIn("cleanup deferred", self.messages[-1])
        self.assertTrue(runner.cleanup_cli_state(self.ctx, "x", 123))
        self.assertTrue(runner.cleanup_cli_state(self.ctx, "x", 123))
        self.assertFalse(private.exists())

    def test_cleanup_dry_run_and_live_writer_preserve_payload(self):
        private = self.prepared_state()
        self.ctx.dry_run = True
        self.assertFalse(runner.cleanup_cli_state(self.ctx, "x", 123))
        self.assertTrue(private.exists())
        self.ctx.dry_run = False
        with mock.patch.object(runner, "find_run_processes", return_value=[{"pid": 999}]):
            self.assertFalse(runner.cleanup_cli_state(self.ctx, "x", 123))
        self.assertTrue(private.exists())
        self.assertTrue(runner.cleanup_cli_state(self.ctx, "x", 123))

    def test_missing_root_fails_closed(self):
        self.storage.rmdir()
        with self.assertRaises(FileNotFoundError):
            self.prepared_state()
        self.assertFalse((self.home / ".copilot").exists())

    def test_kilo_resume_rejects_even_when_shared_database_exists(self):
        shared = self.home / ".local/share/kilo"
        shared.mkdir(parents=True)
        (shared / "kilo.db").write_bytes(b"interactive")
        rid = self.led.create_run(project="x", number=1, role="build",
                                  platform="kilo", epoch=1, status="ended",
                                  session_id="session123")
        with self.assertRaisesRegex(runner.ResumeUnsupported, "disposable"):
            runner.resume_session(self.ctx, "x", {"number": 1}, "fix", "kilo",
                                  rid, {"HOME": str(self.home)})
        self.assertEqual((shared / "kilo.db").read_bytes(), b"interactive")

    def test_kilo_nudge_reuses_only_its_existing_run_state(self):
        private = self.prepared_state("kilo")
        database = private / "kilo" / "kilo.db"
        database.write_bytes(b"same-run session")
        env = runner.run_env(self.ctx, "x", 1, "kilo", 123, 1, reuse_cli_state=True)
        self.assertEqual(Path(env["XDG_DATA_HOME"]), private)
        self.assertEqual(database.read_bytes(), b"same-run session")
        with self.assertRaises((ValueError, FileExistsError)):
            runner.run_env(self.ctx, "x", 1, "copilot", 123, 1, reuse_cli_state=True)

    def test_watchdog_retains_state_when_finalization_restarts_same_run(self):
        from mahler import watchdog
        rid, wt, private = self.launch("kilo")
        pid = self.led.run(rid)["pid"]
        os.waitpid(pid, 0)

        def resume(ctx, run):
            self.assertTrue((private / "kilo.db").exists())
            ctx.led.update_run(rid, status="running", pid=os.getpid())

        with mock.patch.object(watchdog, "finalize", side_effect=resume):
            watchdog.watchdog(self.ctx)
        self.assertTrue((private / "kilo.db").exists())
        self.led.update_run(rid, status="ended", pid=None)
        self.assertTrue(runner.cleanup_cli_state(self.ctx, "x", rid))

    def test_two_accounts_bootstrap_only_selected_login(self):
        import json
        for kind in ("copilot", "kilo"):
            for index, account in enumerate(("personal", "work")):
                source = self.home / account
                source.mkdir(exist_ok=True)
                if kind == "copilot":
                    data = source / "copilot"
                    data.mkdir()
                    login = data / "config.json"
                    login.write_text(json.dumps({"logged_in_users": [account], "token": account + "-fake"}))
                    variable, path = "COPILOT_HOME", data
                else:
                    data = source / "data/kilo"
                    data.mkdir(parents=True)
                    login = data / "auth.json"
                    login.write_text(json.dumps({"kilo": {"type": "api", "key": account + "-fake"}}))
                    variable, path = "XDG_DATA_HOME", data.parent
                (data / "session-state").mkdir()
                (data / "kilo.db").write_text("shared-database")
                original = login.read_bytes()
                platform = account + "-" + kind
                self.ctx.cfg["platforms"][platform] = {"kind": kind, "account": account}
                self.ctx.cfg.setdefault("accounts", {})[account] = {"env": {variable: str(path)}}
                rid = 200 + index + (10 if kind == "kilo" else 0)
                env = runner.run_env(self.ctx, "x", 1, platform, rid, 1)
                dest = Path(env[variable]) / ("kilo" if kind == "kilo" else "")
                self.assertEqual((dest / login.name).read_bytes(), original)
                self.assertEqual((dest / login.name).stat().st_mode & 0o777, 0o600)
                self.assertEqual(dest.stat().st_mode & 0o777, 0o700)
                self.assertFalse((dest / "kilo.db").exists())
                self.assertFalse((dest / "session-state").exists())
                (dest / login.name).write_text("run update")
                self.assertEqual(login.read_bytes(), original)
                self.assertNotIn(account + "-fake", str(self.messages))
            self.assertTrue(runner.cleanup_cli_state(self.ctx, "x", 200 + (10 if kind == "kilo" else 0)))
            self.assertTrue(dest.exists())
            self.assertTrue(runner.cleanup_cli_state(self.ctx, "x", 201 + (10 if kind == "kilo" else 0)))


class WorktreeProcessTests(unittest.TestCase):
    """Strays launched from a worktree without MAHLER_RUN_ID (mahler#2100)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.wt = os.path.join(self.tmp, "wt", "p", "1-run9")
        os.makedirs(self.wt)
        self.exe = os.path.join(self.wt, "sleep")
        tests.copy_sleeper(self.exe)
        self.procs = []
        self.addCleanup(lambda: [(p.kill(), p.wait()) for p in self.procs])

    def spawn(self, shell=""):
        env = {k: v for k, v in os.environ.items() if k != "MAHLER_RUN_ID"}
        p = subprocess.Popen([self.exe, "60"], start_new_session=True, env=env)
        self.procs.append(p)
        time.sleep(.3)
        return p

    def test_fixture_preserves_coreutils_dispatch_name(self):
        # Linux coreutils multicall binaries select the utility by argv[0].
        # A renamed copy exits before any process-cleanup assertion can run.
        self.assertEqual(os.path.basename(self.exe), "sleep")

    def test_find_matches_path_only(self):
        p = self.spawn()
        self.assertEqual([x["pid"] for x in runner.find_worktree_processes(self.wt)], [p.pid])
        self.assertEqual(runner.find_worktree_processes(self.wt + "-other"), [])
        self.assertEqual(runner.find_worktree_processes(os.path.dirname(self.exe) + "/sleep"), [])

    def test_reap_terms_stray(self):
        p = self.spawn()
        got = runner.reap_worktree_processes(self.wt, grace_seconds=3)
        self.assertEqual([(r["pid"], r["signal"]) for r in got], [(p.pid, "SIGTERM")])
        self.assertIsNotNone(p.wait(5))
        self.assertEqual(runner.find_worktree_processes(self.wt), [])

    def test_reap_kills_term_survivor(self):
        # a process that ignores SIGTERM: sleep with SIGTERM set to ignore before exec
        env = {k: v for k, v in os.environ.items() if k != "MAHLER_RUN_ID"}
        p = subprocess.Popen([self.exe, "60"], start_new_session=True, env=env,
                             preexec_fn=lambda: signal.signal(signal.SIGTERM, signal.SIG_IGN))
        self.procs.append(p)
        time.sleep(.3)
        got = runner.reap_worktree_processes(self.wt, grace_seconds=.3)
        self.assertEqual([r["signal"] for r in got], ["SIGTERM", "SIGKILL"])
        self.assertEqual(p.wait(5), -signal.SIGKILL)

    def test_remove_worktree_reaps_first(self):
        p = self.spawn()
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        ctx = SimpleNamespace(led=led, say=mock.Mock())
        run = {"id": 9, "project": "p", "number": 1}
        reaped = runner.remove_worktree(
            self.tmp, self.wt, root=os.path.join(self.tmp, "wt"))
        runner.log_reaped_worktree_processes(ctx, run, reaped)
        self.assertIsNotNone(p.wait(5))
        self.assertEqual([(r["pid"], r["signal"]) for r in reaped],
                         [(p.pid, "SIGTERM")])
        event = led.q1("SELECT * FROM events WHERE kind='reaped_worktree_process'")
        self.assertEqual(__import__("json").loads(event["detail"])["run_id"], 9)
