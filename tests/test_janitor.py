"""The janitor prunes only what Mahler created, and only when the ledger says
it is safe (mahler#7, DESIGN D12). Like tests/test_runner.py, this runs
against a temporary bare remote and an in-memory ledger — never prod state."""

import copy
import json
import os
import shlex
import shutil
import sys
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

import tests
from mahler import config, history, janitor, runner
from mahler.ledger import Ledger, iso
from mahler.scheduler import Ctx

OLD = "2020-01-01T00:00:00+00:00"


def _no_git_config_overrides(env):
    # Strip any inherited GIT_CONFIG_* overrides (e.g. a runner-imposed
    # safe.bareRepository=explicit) so commands run in a *bare* remote here
    # — like remote_heads() below — aren't refused; this test's own trust
    # boundary is the temp dir it creates, not the ambient environment.
    return {k: v for k, v in env.items()
           if not (k == "GIT_CONFIG_COUNT" or k.startswith("GIT_CONFIG_KEY_")
                   or k.startswith("GIT_CONFIG_VALUE_"))}


def sh(cwd, *args, env=None):
    full = _no_git_config_overrides({**os.environ, **(env or {})})
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True,
                          text=True, env=full).stdout.strip()


def write(path, text):
    with open(path, "w") as fh:
        fh.write(text)


class Base(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(runner, "find_run_processes", return_value=[]))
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
        self.wtroot = os.path.join(t, "worktrees")
        self.led = Ledger(":memory:")
        self.addCleanup(self.led.close)
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["t"] = {
            "enabled": True, "repo": "mkny13/t", "path": self.repo,
            "worktree_root": self.wtroot,
        }
        self.ctx = Ctx(self.cfg, self.led)

    def tearDown(self):
        self.tmp.cleanup()

    # ---------- helpers ----------

    def make_run(self, number, *, status="ended", ended_hours_ago=48,
                 branch=None, with_wt=True):
        """A run row plus, optionally, its real registered worktree."""
        led, now = self.led, self.led.now()
        run_id = led.create_run(project="t", number=number, role="build",
                                platform="claude", epoch=1, status="running",
                                started_at=iso(now))
        branch = branch or f"mahler/{number}-slug"
        wt = None
        if with_wt:
            wt = os.path.join(self.wtroot, "t", f"{number}-run{run_id}")
            os.makedirs(os.path.dirname(wt), exist_ok=True)
            sh(self.repo, "git", "worktree", "add", "--quiet", "-b", branch, wt, "main")
        led.update_run(run_id, worktree=wt, branch=branch if with_wt else None,
                       status=status,
                       ended_at=iso(now - timedelta(hours=ended_hours_ago))
                       if status == "ended" and ended_hours_ago is not None else None)
        return run_id

    def push_branch(self, name, when=OLD):
        env = dict(os.environ, GIT_COMMITTER_DATE=when, GIT_AUTHOR_DATE=when)
        sha = sh(self.repo, "git", "commit-tree", "main^{tree}", "-m", "old", env=env)
        sh(self.repo, "git", "push", "-q", "origin", f"{sha}:refs/heads/{name}")
        return sha

    def remote_heads(self):
        return sh(self.remote, "git", "for-each-ref", "refs/heads",
                  "--format=%(refname)").splitlines()

    def worktrees(self):
        out = sh(self.repo, "git", "worktree", "list", "--porcelain")
        return [l.split()[1] for l in out.splitlines() if l.startswith("worktree ")]

    def advance_remote(self):
        """Create a descendant of the current remote tip without another clone."""
        tip = sh(self.repo, "git", "rev-parse", "refs/remotes/origin/main")
        sha = sh(self.repo, "git", "commit-tree", f"{tip}^{{tree}}", "-p", tip,
                 "-m", "remote update")
        sh(self.repo, "git", "push", "-q", "origin", f"{sha}:refs/heads/main")
        return tip, sha


class PrimaryCheckoutTests(Base):
    def test_up_to_date_primary_repairs_hooks_and_dry_run_only_reports(self):
        self.assertEqual(sh(self.repo, "git", "rev-parse", "HEAD"),
                         sh(self.repo, "git", "rev-parse", "origin/main"))
        claude = os.path.join(self.repo, ".claude")
        os.makedirs(claude)
        local = os.path.join(claude, "settings.local.json")
        original = {"hooks": {"UserPromptSubmit": [{"hooks": [
            {"type": "command", "command": "python3 .claude/hooks/heartbeat.py"}]}]}}
        write(local, json.dumps(original))
        self.ctx.dry_run = True
        self.assertTrue(janitor.sweep(self.ctx, self.ctx.policy("t")))
        with open(local) as f:
            self.assertEqual(json.load(f), original)
        self.assertTrue(any("hooks migration" in line for line in self.ctx.lines))
        self.ctx.dry_run = False
        self.ctx.lines.clear()
        self.assertTrue(janitor.sweep(self.ctx, self.ctx.policy("t")))
        with open(local) as f:
            command = json.load(f)["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
        self.assertEqual(shlex.split(command),
                         ["python3", os.path.join(claude, "hooks", "heartbeat.py")])
        self.assertTrue(any("hooks migration" in line for line in self.ctx.lines))
        self.assertFalse(janitor.sweep(self.ctx, self.ctx.policy("t")))

    def test_clean_and_behind_fast_forwards_and_records_event(self):
        old, new = self.advance_remote()
        self.assertTrue(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertEqual(sh(self.repo, "git", "rev-parse", "HEAD"), new)
        events = self.led.q("SELECT * FROM events WHERE kind='primary_ff'")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["project"], "t")
        self.assertEqual(events[0]["detail"],
                         '{"from": "' + old + '", "to": "' + new + '"}')

    def test_live_project_lease_prevents_primary_update(self):
        old, _ = self.advance_remote()
        for kind in ("interactive", "agent", "conductor"):
            with self.subTest(kind=kind):
                self.led.claim("t", 1, kind, kind, 30)
                janitor.sweep(self.ctx, self.ctx.policy("t"))
                self.assertEqual(sh(self.repo, "git", "rev-parse", "HEAD"), old)
                self.led.release("t", 1)
        self.assertFalse(self.led.q("SELECT * FROM events WHERE kind='primary_ff'"))

    def test_expired_or_other_project_lease_does_not_prevent_update(self):
        _, new = self.advance_remote()
        self.led.claim("t", 1, "old", "interactive", -1)
        self.led.claim("other", 1, "busy", "interactive", 30)
        janitor.sweep(self.ctx, self.ctx.policy("t"))
        self.assertEqual(sh(self.repo, "git", "rev-parse", "HEAD"), new)

    def test_tracked_change_is_untouched(self):
        old, new = self.advance_remote()
        write(os.path.join(self.repo, "a.txt"), "local\n")
        janitor.sweep(self.ctx, self.ctx.policy("t"))
        self.assertEqual(sh(self.repo, "git", "rev-parse", "HEAD"), old)
        self.assertNotEqual(old, new)

    def test_untracked_file_is_kept_while_checkout_fast_forwards(self):
        _, new = self.advance_remote()
        extra = os.path.join(self.repo, "notes.txt")
        write(extra, "keep me\n")
        janitor.sweep(self.ctx, self.ctx.policy("t"))
        self.assertEqual(sh(self.repo, "git", "rev-parse", "HEAD"), new)
        self.assertTrue(os.path.exists(extra))

    def _push_tracked(self, files):
        for rel, text in files.items():
            path = os.path.join(self.repo, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            write(path, text)
        sh(self.repo, "git", "add", "-f", ".")
        sh(self.repo, "git", "commit", "-qm", "add")
        sh(self.repo, "git", "push", "-q", "origin", "main")
        sh(self.repo, "git", "reset", "-q", "--hard", "HEAD~1")

    def test_untracked_mahler_settings_and_hooks_are_migrated_then_ff_succeeds(self):
        self._push_tracked({".claude/settings.json": "{}\n",
                            ".claude/hooks/lint_fix.py": "tracked\n"})
        os.makedirs(os.path.join(self.repo, ".claude", "hooks"), exist_ok=True)
        cmd = 'python3 "$CLAUDE_PROJECT_DIR"/.claude/hooks/heartbeat.py'
        write(os.path.join(self.repo, ".claude", "settings.json"),
              json.dumps({"hooks": {"PostToolUse": [
                  {"hooks": [{"type": "command", "command": cmd}]}]}}))
        write(os.path.join(self.repo, ".claude", "hooks", "lint_fix.py"), "untracked\n")
        sh(self.repo, "git", "fetch", "-q")
        self.assertTrue(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertEqual(sh(self.repo, "git", "rev-parse", "HEAD"),
                         sh(self.repo, "git", "rev-parse", "origin/main"))
        local = os.path.join(self.repo, ".claude", "settings.local.json")
        with open(local) as f:
            self.assertIn("PostToolUse", f.read())
        with open(os.path.join(self.repo, ".claude", "settings.json")) as fh:
            self.assertEqual(fh.read(), "{}\n")

    def test_other_untracked_blocker_pings_once_naming_the_file(self):
        self._push_tracked({"notes.txt": "tracked\n"})
        write(os.path.join(self.repo, "notes.txt"), "mine\n")
        sh(self.repo, "git", "fetch", "-q")
        with mock.patch.object(Ctx, "ping", return_value=True) as ping:
            janitor.sweep(self.ctx, self.ctx.policy("t"))
            janitor.sweep(self.ctx, self.ctx.policy("t"))
        self.assertEqual(ping.call_count, 1)
        self.assertIn("notes.txt", ping.call_args.args[1])
        with open(os.path.join(self.repo, "notes.txt")) as fh:
            self.assertEqual(fh.read(), "mine\n")

    def test_other_branch_is_untouched(self):
        old, _ = self.advance_remote()
        sh(self.repo, "git", "switch", "-q", "-c", "human-work")
        janitor.sweep(self.ctx, self.ctx.policy("t"))
        self.assertEqual(sh(self.repo, "git", "rev-parse", "HEAD"), old)
        self.assertEqual(sh(self.repo, "git", "symbolic-ref", "--short", "HEAD"),
                         "human-work")

    def test_diverged_checkout_is_untouched(self):
        initial, remote_tip = self.advance_remote()
        # Put the local branch one commit ahead of the old remote tip, then
        # move the remote to a different child of that same tip.
        sh(self.repo, "git", "reset", "-q", "--hard", initial)
        write(os.path.join(self.repo, "local.txt"), "local\n")
        sh(self.repo, "git", "add", "local.txt")
        sh(self.repo, "git", "commit", "-qm", "local work")
        local = sh(self.repo, "git", "rev-parse", "HEAD")
        remote_other = sh(self.repo, "git", "commit-tree", f"{remote_tip}^{{tree}}",
                          "-p", remote_tip, "-m", "other remote work")
        sh(self.repo, "git", "push", "-q", "--force", "origin",
           f"{remote_other}:refs/heads/main")
        janitor.sweep(self.ctx, self.ctx.policy("t"))
        self.assertEqual(sh(self.repo, "git", "rev-parse", "HEAD"), local)

    def test_merge_in_progress_is_untouched(self):
        old, new = self.advance_remote()
        merge_head = sh(self.repo, "git", "rev-parse", "--git-path", "MERGE_HEAD")
        if not os.path.isabs(merge_head):
            merge_head = os.path.join(self.repo, merge_head)
        write(merge_head, new + "\n")
        janitor.sweep(self.ctx, self.ctx.policy("t"))
        self.assertEqual(sh(self.repo, "git", "rev-parse", "HEAD"), old)

    def test_git_failure_does_not_raise(self):
        with mock.patch.object(runner, "git", side_effect=runner.GitError("offline")):
            janitor._fast_forward_primary(self.ctx, self.ctx.policy("t"), self.repo)
        self.assertTrue(any("primary fast-forward check failed" in line
                            for line in self.ctx.lines))


class WorktreeTests(Base):
    def test_ended_run_worktree_removed_with_its_branch(self):
        run_id = self.make_run(12)
        wt = os.path.join(self.wtroot, "t", f"12-run{run_id}")
        self.assertTrue(os.path.isdir(wt))
        self.assertTrue(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertFalse(os.path.isdir(wt))
        self.assertNotIn(wt, self.worktrees())
        self.assertEqual(sh(self.repo, "git", "branch", "--list", "mahler/12-slug"), "")

    def unpushed(self, number, **item):
        run_id = self.make_run(number)
        wt = os.path.join(self.wtroot, "t", f"{number}-run{run_id}")
        self.led.upsert_item("t", number, state="ready", **item)
        self.led.set_kv(f"unpushed_worktree:t#{number}",
                        json.dumps({"run": run_id, "worktree": wt}))
        return run_id, wt

    def commit_in(self, wt):
        write(os.path.join(wt, "work.txt"), "finished\n")
        sh(wt, "git", "add", "work.txt")
        sh(wt, "git", "commit", "-qm", "finished work")

    def test_unpushed_worktree_kept_past_grace(self):
        _, wt = self.unpushed(30)
        self.commit_in(wt)
        janitor.sweep(self.ctx, self.ctx.policy("t"))
        self.assertTrue(os.path.isdir(wt))
        self.assertIsNotNone(self.led.get_kv("unpushed_worktree:t#30"))

    def test_unpushed_worktree_removed_once_head_is_on_the_remote(self):
        _, wt = self.unpushed(31)
        self.commit_in(wt)
        sh(wt, "git", "push", "-q", "origin", "HEAD:refs/heads/mahler/snapshot/31-x")
        janitor.sweep(self.ctx, self.ctx.policy("t"))
        self.assertFalse(os.path.isdir(wt))

    def test_unpushed_worktree_removed_and_record_cleared_when_item_done(self):
        _, wt = self.unpushed(32)
        self.commit_in(wt)
        self.led.set_state("t", 32, "done")
        janitor.sweep(self.ctx, self.ctx.policy("t"))
        self.assertFalse(os.path.isdir(wt))
        self.assertIsNone(self.led.get_kv("unpushed_worktree:t#32"))

    def test_worktree_with_an_unsaved_index_is_kept_until_the_item_is_done(self):
        """mahler#2444. Unlike unpushed work, a HEAD on the remote does not release it:
        what was staged isn't in any commit."""
        run_id, other = self.make_run(33), self.make_run(33, branch="mahler/33-again")
        self.led.upsert_item("t", 33, state="ready")
        key = runner.unsaved_index_key(run_id)
        self.led.set_kv(key, "1")
        wt, unrelated = (os.path.join(self.wtroot, "t", f"33-run{n}") for n in (run_id, other))
        janitor.sweep(self.ctx, self.ctx.policy("t"))
        self.assertEqual((os.path.isdir(wt), os.path.isdir(unrelated)), (True, False))
        self.led.set_state("t", 33, "done")
        janitor.sweep(Ctx(self.cfg, self.led, dry_run=True), self.ctx.policy("t"))
        self.assertEqual((os.path.isdir(wt), self.led.get_kv(key)), (True, "1"))
        janitor.sweep(self.ctx, self.ctx.policy("t"))
        self.assertEqual((os.path.isdir(wt), self.led.get_kv(key)), (False, None))

    def test_worktree_removal_backstop_reaps_and_logs_with_run_id(self):
        run_id = self.make_run(20)
        wt = os.path.join(self.wtroot, "t", f"20-run{run_id}")
        exe = os.path.join(wt, "sleep")
        tests.copy_sleeper(exe)
        proc = subprocess.Popen([exe, "60"], start_new_session=True,
                                env={k: v for k, v in os.environ.items()
                                     if k != "MAHLER_RUN_ID"})
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        time.sleep(.3)

        janitor.sweep(self.ctx, self.ctx.policy("t"))

        self.assertIsNotNone(proc.wait(10))
        event = self.led.q1(
            "SELECT * FROM events WHERE kind='reaped_worktree_process'")
        self.assertEqual(json.loads(event["detail"])["run_id"], run_id)

    def leaked_verify_checkout(self, number, **run):
        """A run whose fallback-verify checkout outlived it. -> (run worktree, checkout)"""
        run_id = self.make_run(number, **run)
        wt = os.path.join(self.wtroot, "t", f"{number}-run{run_id}")
        checkout = runner.verify_checkout_path(wt)
        sh(self.repo, "git", "worktree", "add", "-q", "--detach", checkout, "main")
        return wt, checkout

    def test_leaked_verify_checkout_is_removed(self):
        """Even while the run's own worktree is kept for its unpushed work."""
        wt, checkout = self.leaked_verify_checkout(33)
        self.led.upsert_item("t", 33, state="ready")
        self.led.set_kv("unpushed_worktree:t#33", json.dumps(
            {"run": self.led.last_run("t", 33)["id"], "worktree": wt}))
        self.commit_in(wt)
        self.assertTrue(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertFalse(os.path.exists(checkout))
        self.assertNotIn("-verify", " ".join(self.worktrees()))
        self.assertTrue(os.path.isdir(wt))
        self.assertIn("mahler/33-slug", sh(self.repo, "git", "branch", "--list", "mahler/33-slug"))

    def test_verify_checkout_of_a_live_or_recent_run_is_kept(self):
        for number, run in ((34, {"status": "running"}), (35, {"ended_hours_ago": 1})):
            with self.subTest(run=run):
                _, checkout = self.leaked_verify_checkout(number, **run)
                self.assertFalse(janitor.sweep(self.ctx, self.ctx.policy("t")))
                self.assertTrue(os.path.isdir(checkout))

    def test_recently_ended_run_kept(self):          # grace: kept worktrees (needs-you)
        self.make_run(13, ended_hours_ago=1)
        self.assertFalse(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertTrue(self.worktrees())

    def test_active_run_worktree_never_touched(self):
        self.make_run(14, status="running")
        self.assertFalse(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertTrue(self.worktrees())

    def test_dirs_without_an_ended_run_row_are_kept(self):
        os.makedirs(os.path.join(self.wtroot, "t", "9-run99999"))
        os.makedirs(os.path.join(self.wtroot, "t", "scratch"))
        self.assertFalse(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertTrue(os.path.isdir(os.path.join(self.wtroot, "t", "scratch")))

    def test_stale_admin_entry_is_pruned(self):
        run_id = self.make_run(15)
        wt = os.path.join(self.wtroot, "t", f"15-run{run_id}")
        shutil.rmtree(wt)                       # dir gone by hand, admin entry stale
        janitor.sweep(self.ctx, self.ctx.policy("t"))
        self.assertNotIn(wt, self.worktrees())

    def test_worktree_whose_ledger_path_does_not_match_is_kept(self):
        run_id = self.make_run(17)
        wt = os.path.join(self.wtroot, "t", f"17-run{run_id}")
        self.led.update_run(run_id, worktree=wt + "-elsewhere")
        self.assertFalse(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertTrue(os.path.isdir(wt))

    def test_launch_failed_run_without_ledger_worktree_is_removed_with_only_own_branch(self):
        run_id = self.make_run(18, with_wt=False)
        wt = os.path.join(self.wtroot, "t", f"18-run{run_id}")
        os.makedirs(wt)
        own = f"mahler/18-slug-r{run_id}"
        self.led.update_run(run_id, branch=own, outcome="launch failed: boom")
        sh(self.repo, "git", "branch", own, "main")

        self.assertTrue(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertFalse(os.path.exists(wt))
        self.assertEqual(sh(self.repo, "git", "branch", "--list", own), "")

    def test_launch_failed_run_never_deletes_canonical_branch(self):
        run_id = self.make_run(19, with_wt=False)
        wt = os.path.join(self.wtroot, "t", f"19-run{run_id}")
        os.makedirs(wt)
        canonical = "mahler/19-slug"
        self.led.update_run(run_id, branch=canonical, outcome="launch failed: boom")
        sh(self.repo, "git", "branch", canonical, "main")

        self.assertTrue(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertFalse(os.path.exists(wt))
        self.assertEqual(sh(self.repo, "git", "branch", "--list", canonical), canonical)

class RunFolderTests(Base):
    """Per-run folders under a temp runs dir (mahler#1386)."""

    def folder(self, run_id, age_days=None):
        path = os.path.join(self.tmp.name, "runs", str(run_id))
        os.makedirs(path, exist_ok=True)
        write(os.path.join(path, "agent.log"), "x" * 100)
        if age_days is not None:
            t = (datetime.now() - timedelta(days=age_days)).timestamp()
            for p in (os.path.join(path, "agent.log"), path):
                os.utime(p, (t, t))
        return path

    def prune(self):
        return janitor.prune_run_dirs(self.ctx, dirs=[os.path.join(self.tmp.name, "runs")])

    def test_old_ended_run_of_a_done_item_goes(self):
        self.led.upsert_item("t", 1, state="done")
        run_id = self.make_run(1, ended_hours_ago=24 * 20, with_wt=False)
        path = self.folder(run_id)
        self.assertEqual(self.prune(), (1, 100))
        self.assertFalse(os.path.exists(path))

    def test_recent_active_or_open_item_runs_are_kept(self):
        self.led.upsert_item("t", 1, state="done")
        self.led.upsert_item("t", 2, state="ready")
        keep = [self.make_run(1, ended_hours_ago=24 * 3, with_wt=False),
                self.make_run(1, status="running", with_wt=False),
                self.make_run(2, ended_hours_ago=24 * 20, with_wt=False)]
        for run_id in keep:
            self.folder(run_id)
        self.assertEqual(self.prune(), (0, 0))

    def test_orphans_go_only_once_untouched_past_retention(self):
        old, fresh = self.folder(9001, age_days=20), self.folder(9002)
        other = os.path.join(self.tmp.name, "runs", "notes")
        os.makedirs(other)
        self.assertEqual(self.prune()[0], 1)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh) and os.path.exists(other))

    def test_dry_run_deletes_nothing(self):
        path = self.folder(9001, age_days=20)
        self.ctx.dry_run = True
        self.assertEqual(self.prune()[0], 1)
        self.assertTrue(os.path.exists(path))

    def test_default_dirs_are_left_alone_for_a_scratch_ledger(self):
        with mock.patch.object(janitor, "shutil") as sh_mod:
            self.assertEqual(janitor.prune_run_dirs(self.ctx), (0, 0))
        sh_mod.rmtree.assert_not_called()

    def test_batch_preserves_history_and_retained_worktrees(self):
        self.led.upsert_item("t", 1, state="done")
        for _ in range(205):
            run_id = self.make_run(1, ended_hours_ago=24 * 20, with_wt=False)
            path = self.folder(run_id)
            self.led.update_run(run_id, log_path=os.path.join(path, "agent.log"))
        first = os.path.join(self.tmp.name, "runs", "1", "agent.log")
        write(first, "distinctive evidence survives")
        kept = self.make_run(1, ended_hours_ago=24 * 20, with_wt=False)
        worktree = os.path.join(self.tmp.name, "retained")
        os.mkdir(worktree)
        self.led.update_run(kept, worktree=worktree)
        kept_path = self.folder(kept)
        stopping = self.make_run(1, status="stopping", with_wt=False)
        stopping_path = self.folder(stopping)

        self.assertEqual(self.prune()[0], 200)
        self.assertFalse(os.path.exists(os.path.dirname(first)))
        self.assertTrue(history.search(self.led, "t", "distinctive evidence"))
        self.assertEqual(self.prune()[0], 5)
        self.assertTrue(os.path.isdir(kept_path))
        self.assertTrue(os.path.isdir(stopping_path))

    def test_failed_history_index_keeps_folder(self):
        self.led.upsert_item("t", 1, state="done")
        run_id = self.make_run(1, ended_hours_ago=24 * 20, with_wt=False)
        path = self.folder(run_id)
        with mock.patch.object(history, "index_run", return_value=0):
            self.assertEqual(self.prune()[0], 0)
        self.assertTrue(os.path.isdir(path))


class BoundedStateTests(Base):
    def test_recover_only_ended_manifests_without_scanning_runs(self):
        root = os.path.join(self.tmp.name, "runs")
        os.mkdir(root)
        ended = self.make_run(1, with_wt=False)
        active = self.make_run(2, status="running", with_wt=False)
        for run_id in (ended, active):
            os.mkdir(os.path.join(root, str(run_id)))
            write(os.path.join(root, str(run_id), runner.CLI_STATE_MANIFEST), "{}")
        for _ in range(300):
            self.make_run(3, with_wt=False)
        statements = []
        self.led.con.set_trace_callback(statements.append)
        self.addCleanup(self.led.con.set_trace_callback, None)
        with mock.patch.object(config, "RUNS_DIR", root), \
                mock.patch.object(runner, "cleanup_cli_state") as cleanup:
            janitor.recover_cli_state(self.ctx)
        cleanup.assert_called_once_with(self.ctx, "t", ended)
        self.assertFalse(any("WHERE status='ended'" in s for s in statements))

    def test_stale_kv_and_dry_run(self):
        old = iso(self.led.now() - timedelta(days=20))
        recent = iso(self.led.now() - timedelta(days=1))
        ended = self.make_run(1, ended_hours_ago=24 * 20, with_wt=False)
        active = self.make_run(2, status="running", with_wt=False)
        self.led.upsert_item("t", 1, state="done")
        self.led.upsert_item("t", 2, state="ready")
        stale = ["tombstone", "workflow-watch:t:1:old",
                 f"fallback_verify:{ended}", f"verify_failed:{ended}",
                 f"ci-fix:{ended}", "ci-fix:99999",
                 "launch_fails:t#1", "launch_fails:t#999"]
        keep = ["workflow-watch:t:2:new", f"fallback_verify:{active}",
                "launch_fails:t#2", "unrelated"]
        for key in stale + keep:
            value = "1"
            if key == "tombstone":
                value = None
            elif key.startswith("workflow-watch:"):
                value = json.dumps({"since": old if key in stale else recent})
            self.led.set_kv(key, value)
        original_keys = {r["key"] for r in self.led.q("SELECT key FROM kv")}
        self.ctx.dry_run = True
        self.assertEqual(janitor.prune_stale_kv(self.ctx, limit=3), 3)
        self.assertEqual({r["key"] for r in self.led.q("SELECT key FROM kv")}, original_keys)
        self.ctx.dry_run = False
        self.assertEqual(janitor.prune_stale_kv(self.ctx, limit=3), 3)
        self.assertEqual(janitor.prune_stale_kv(self.ctx), len(stale) - 3)
        self.assertEqual({r["key"] for r in self.led.q("SELECT key FROM kv")},
                         original_keys - set(stale))

    def test_recovery_bounds_directory_scans_when_no_manifests_exist(self):
        root = os.path.join(self.tmp.name, "runs")
        os.mkdir(root)
        for _ in range(600):
            run_id = self.make_run(1, with_wt=False)
            os.mkdir(os.path.join(root, str(run_id)))
        manifest = os.path.join(root, str(run_id), runner.CLI_STATE_MANIFEST)
        write(manifest, "{}")
        with mock.patch.object(config, "RUNS_DIR", root), \
                mock.patch("os.lstat", wraps=os.lstat) as stats, \
                mock.patch.object(runner, "cleanup_cli_state") as cleanup:
            janitor.recover_cli_state(self.ctx)
            self.assertLessEqual(stats.call_count, 200)
            cleanup.assert_not_called()
            janitor.recover_cli_state(self.ctx)
            janitor.recover_cli_state(self.ctx)
            cleanup.assert_called_once_with(self.ctx, "t", run_id)

    def test_pruning_eventually_passes_many_retained_folders(self):
        root = os.path.join(self.tmp.name, "runs")
        os.mkdir(root)
        for _ in range(600):
            run_id = self.make_run(1, status="running", with_wt=False)
            os.mkdir(os.path.join(root, str(run_id)))
        run_id = self.make_run(2, ended_hours_ago=24 * 20, with_wt=False)
        target = os.path.join(root, str(run_id))
        os.mkdir(target)
        with mock.patch("os.path.isdir", wraps=os.path.isdir) as isdir:
            janitor.prune_run_dirs(self.ctx, dirs=[root])
        self.assertLessEqual(isdir.call_count, 401)
        for _ in range(4):
            janitor.prune_run_dirs(self.ctx, dirs=[root])
        self.assertFalse(os.path.exists(target))


class BranchTests(Base):
    def test_old_snapshot_branch_of_closed_item_deleted(self):
        self.push_branch("mahler/snapshot/12-run5")
        self.led.upsert_item("t", 12, state="done")
        self.assertTrue(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertNotIn("refs/heads/mahler/snapshot/12-run5", self.remote_heads())

    def test_old_snapshot_branch_of_open_item_kept(self):
        self.push_branch("mahler/snapshot/12-run5")
        self.led.upsert_item("t", 12, state="ready")
        self.assertFalse(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertIn("refs/heads/mahler/snapshot/12-run5", self.remote_heads())

    def test_recent_snapshot_branch_kept(self):
        when = iso(self.led.now() - timedelta(days=1))
        self.push_branch("mahler/snapshot/12-run5", when=when)
        self.led.upsert_item("t", 12, state="done")
        self.assertFalse(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertIn("refs/heads/mahler/snapshot/12-run5", self.remote_heads())

    def test_snapshot_branch_without_a_ledger_item_kept(self):
        self.push_branch("mahler/snapshot/99-run5")
        self.assertFalse(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertIn("refs/heads/mahler/snapshot/99-run5", self.remote_heads())

    def test_old_abandoned_branch_of_closed_item_deleted(self):
        self.push_branch("mahler/abandoned/12-run7")
        self.led.upsert_item("t", 12, state="done")
        janitor.sweep(self.ctx, self.ctx.policy("t"))
        self.assertNotIn("refs/heads/mahler/abandoned/12-run7", self.remote_heads())

    def test_non_mahler_branches_are_strictly_untouched(self):
        self.push_branch("feature/keep-forever")
        self.push_branch("mahlerx/snapshot/12-run5")
        self.push_branch("mahler/not-a-snapshot-branch")
        janitor.sweep(self.ctx, self.ctx.policy("t"))
        heads = self.remote_heads()
        for ref in ("refs/heads/feature/keep-forever",
                    "refs/heads/mahlerx/snapshot/12-run5",
                    "refs/heads/mahler/not-a-snapshot-branch"):
            self.assertIn(ref, heads)


class FixBranchTests(Base):
    def fix_branch(self, *, status="ended", tip="main", number=12):
        run_id = self.make_run(number, status=status, with_wt=False)
        name = f"mahler/{number}-slug-r{run_id}"
        sh(self.repo, "git", "push", "-q", "origin", f"{tip}:refs/heads/{name}")
        return name, run_id

    def test_ended_contained_in_main_deleted(self):
        name, _ = self.fix_branch()
        self.assertTrue(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertNotIn(f"refs/heads/{name}", self.remote_heads())

    def test_ended_contained_in_item_branch_deleted(self):
        tip = self.push_branch("mahler/12-current")
        self.led.upsert_item("t", 12, state="verifying", branch="mahler/12-current")
        name, _ = self.fix_branch(tip=tip)
        janitor.sweep(self.ctx, self.ctx.policy("t"))
        self.assertNotIn(f"refs/heads/{name}", self.remote_heads())
        self.assertIn("refs/heads/mahler/12-current", self.remote_heads())

    def test_pr_head_contains_ancestor_and_equal_tips(self):
        tip = self.push_branch("mahler/12-current")
        head = sh(self.repo, "git", "commit-tree", "main^{tree}", "-p", tip,
                  "-m", "PR head")
        sh(self.repo, "git", "push", "-q", "origin", f"{head}:refs/pull/325/head")
        self.led.upsert_item("t", 12, state="verifying", pr=325,
                             branch="mahler/12-current")
        names = [self.fix_branch(tip=sha)[0] for sha in (tip, head)]
        with mock.patch.object(runner, "git", wraps=runner.git) as git:
            janitor.sweep(self.ctx, self.ctx.policy("t"))
        for name in names:
            self.assertNotIn(f"refs/heads/{name}", self.remote_heads())
        self.assertEqual(sum("refs/pull/325/head" in c.args
                             for c in git.call_args_list), 1)

    def test_unique_commits_kept_and_reported(self):
        tip = self.push_branch("keep")
        name, _ = self.fix_branch(tip=tip)
        self.assertFalse(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertIn(f"refs/heads/{name}", self.remote_heads())
        self.assertTrue(any(name in line and "unique commits" in line
                            for line in self.ctx.lines))

    def test_unended_unknown_and_mismatched_runs_kept(self):
        names = []
        for status in ("running", "starting"):
            names.append(self.fix_branch(status=status)[0])
        name, run_id = self.fix_branch()
        self.led.update_run(run_id, project="other")
        names.append(name)
        name, run_id = self.fix_branch()
        self.led.update_run(run_id, number=99)
        names.append(name)
        unknown = "mahler/12-slug-r99999"
        sh(self.repo, "git", "push", "-q", "origin", f"main:refs/heads/{unknown}")
        names.append(unknown)
        self.assertFalse(janitor.sweep(self.ctx, self.ctx.policy("t")))
        for name in names:
            self.assertIn(f"refs/heads/{name}", self.remote_heads())

    def test_current_item_branch_kept(self):
        name, _ = self.fix_branch()
        self.led.upsert_item("t", 12, branch=name, pr=325)
        self.assertFalse(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertIn(f"refs/heads/{name}", self.remote_heads())

    def test_deletion_cap_and_subsequent_sweep(self):
        # Seed the temporary bare remote directly to keep the fixture cheap.
        tip = sh(self.repo, "git", "rev-parse", "main")
        with mock.patch.object(janitor, "MAX_FIX_BRANCH_DELETIONS", 3):
            for _ in range(4):
                run_id = self.make_run(12, with_wt=False)
                sh(self.remote, "git", "update-ref",
                   f"refs/heads/mahler/12-slug-r{run_id}", tip)
            janitor.sweep(self.ctx, self.ctx.policy("t"))
            self.assertEqual(len(self.remote_heads()), 2)  # main + one deferred fix
            self.assertTrue(any("cap reached (3)" in line for line in self.ctx.lines))
            janitor.sweep(self.ctx, self.ctx.policy("t"))
            self.assertEqual(self.remote_heads(), ["refs/heads/main"])

    def test_dry_run_keeps_fix_branch(self):
        name, _ = self.fix_branch()
        self.ctx.dry_run = True
        self.assertTrue(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertIn(f"refs/heads/{name}", self.remote_heads())
        self.assertTrue(any(f"would delete remote branch {name}" in line
                            for line in self.ctx.lines))

    def test_failed_fetch_does_not_use_stale_refs(self):
        name, _ = self.fix_branch()
        real_git = runner.git

        def fail_fetch(repo, *args, **kwargs):
            if args[0] == "fetch":
                raise runner.GitError("offline")
            return real_git(repo, *args, **kwargs)

        with mock.patch.object(runner, "git", side_effect=fail_fetch):
            self.assertFalse(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertIn(f"refs/heads/{name}", self.remote_heads())

    def test_failed_pr_fetch_does_not_fall_back_to_old_branch(self):
        tip = self.push_branch("mahler/12-old-head")
        name, _ = self.fix_branch(tip=tip)
        self.led.upsert_item("t", 12, branch="mahler/12-old-head", pr=325)
        self.assertFalse(janitor.sweep(self.ctx, self.ctx.policy("t")))
        self.assertIn(f"refs/heads/{name}", self.remote_heads())

    def test_remote_tip_race_is_rejected(self):
        name, _ = self.fix_branch()
        tip = sh(self.repo, "git", "rev-parse", "main")
        new = sh(self.repo, "git", "commit-tree", "main^{tree}", "-p", tip,
                 "-m", "new work")
        sh(self.repo, "git", "push", "-q", "origin", f"{new}:refs/heads/{name}")
        with self.assertRaises(runner.GitError):
            janitor._delete_remote_branch(self.repo, name, tip=tip, target="main")
        self.assertIn(f"refs/heads/{name}", self.remote_heads())

    def test_delete_guard_rejects_unproven_and_unrelated_refs(self):
        name, _ = self.fix_branch()
        for branch in (name, "mahler/revert-12-r1", "feature/12-slug-r1"):
            with self.subTest(branch=branch), self.assertRaises(RuntimeError):
                janitor._delete_remote_branch(self.repo, branch)
        tip = self.push_branch("unique")
        with self.assertRaises(RuntimeError):
            janitor._delete_remote_branch(self.repo, name, tip=tip, target="main")


class AccountEnvTests(Base):
    """A work project's own repo is fetched/pruned with its own git-hosting
    identity (D25/D26), not this machine's default — the sweep's counterpart
    to test_accounts.py's GH-client coverage (mahler#296)."""

    def setUp(self):
        super().setUp()
        self.cfg["accounts"] = {"work": {"env": {"GH_CONFIG_DIR": "~/.config/gh-work"}}}
        self.cfg["projects"]["t"]["account"] = "work"
        self.ctx = Ctx(self.cfg, self.led)

    def test_sweep_fetches_and_deletes_with_the_project_s_account_env(self):
        self.push_branch("mahler/snapshot/12-run5")
        self.led.upsert_item("t", 12, state="done")
        run_id = self.make_run(13, with_wt=False)
        name = f"mahler/13-slug-r{run_id}"
        sh(self.repo, "git", "push", "-q", "origin", f"main:refs/heads/{name}")
        sh(self.repo, "git", "push", "-q", "origin", "main:refs/pull/325/head")
        self.led.upsert_item("t", 13, pr=325, branch="mahler/13-current")
        with mock.patch.object(runner, "git", wraps=runner.git) as git:
            self.assertTrue(janitor.sweep(self.ctx, self.ctx.policy("t")))
        network_calls = [c for c in git.call_args_list if c.args[1] in ("fetch", "push")]
        self.assertTrue(network_calls)
        for call in network_calls:
            self.assertEqual(call.kwargs.get("env", {}).get("GH_CONFIG_DIR"),
                             os.path.expanduser("~/.config/gh-work"))


class ServeLogRotationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "serve.err.log")
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.now = datetime(2026, 9, 27, 12, 0)

    def rotations(self):
        return sorted(name for name in os.listdir(self.tmp.name)
                      if name.startswith("serve.err.log."))

    def test_defaults_set_a_five_megabyte_cap_and_keep_five(self):
        self.assertEqual(self.cfg["serve"]["log_max_bytes"], 5 * 1024 * 1024)
        self.assertEqual(self.cfg["serve"]["log_keep"], 5)

    def test_at_or_below_cap_is_unchanged(self):
        self.cfg["serve"].update(log_max_bytes=5, log_keep=2)
        for content in (b"1234", b"12345"):
            with self.subTest(size=len(content)):
                with open(self.path, "wb") as fh:
                    fh.write(content)
                inode = os.stat(self.path).st_ino
                self.assertIsNone(janitor.rotate_serve_log(
                    self.cfg, log_path=self.path, now=self.now))
                with open(self.path, "rb") as fh:
                    self.assertEqual(fh.read(), content)
                self.assertEqual(os.stat(self.path).st_ino, inode)
                self.assertEqual(self.rotations(), [])

    def test_over_cap_is_copied_and_live_inode_truncated(self):
        self.cfg["serve"].update(log_max_bytes=5, log_keep=2)
        content = b"123456"
        with open(self.path, "wb") as fh:
            fh.write(content)
        inode = os.stat(self.path).st_ino

        rotated = janitor.rotate_serve_log(
            self.cfg, log_path=self.path, now=self.now)

        self.assertEqual(rotated, self.path + ".2026-09-27")
        self.assertEqual(os.stat(self.path).st_ino, inode)
        self.assertEqual(os.path.getsize(self.path), 0)
        with open(rotated, "rb") as fh:
            self.assertEqual(fh.read(), content)

    def test_same_day_rotation_uses_first_available_numeric_suffix(self):
        self.cfg["serve"].update(log_max_bytes=1, log_keep=5)
        write(self.path + ".2026-09-27", "first")
        write(self.path + ".2026-09-27.1", "second")
        write(self.path, "new")

        rotated = janitor.rotate_serve_log(
            self.cfg, log_path=self.path, now=self.now)

        self.assertEqual(rotated, self.path + ".2026-09-27.2")
        with open(self.path + ".2026-09-27") as fh:
            self.assertEqual(fh.read(), "first")
        with open(self.path + ".2026-09-27.1") as fh:
            self.assertEqual(fh.read(), "second")

    def test_retention_deletes_only_oldest_matching_rotations(self):
        self.cfg["serve"].update(log_max_bytes=1, log_keep=2)
        for name in ("serve.err.log.2026-09-24", "serve.err.log.2026-09-25",
                     "serve.err.log.2026-09-26", "serve.err.log.not-a-date",
                     "other.log.2026-09-20"):
            write(os.path.join(self.tmp.name, name), name)
        write(self.path, "new")

        janitor.rotate_serve_log(self.cfg, log_path=self.path, now=self.now)

        self.assertEqual(self.rotations(), [
            "serve.err.log.2026-09-26",
            "serve.err.log.2026-09-27",
            "serve.err.log.not-a-date",
        ])
        self.assertTrue(os.path.exists(os.path.join(
            self.tmp.name, "other.log.2026-09-20")))

    def test_retention_is_enforced_when_live_log_is_below_cap(self):
        self.cfg["serve"].update(log_max_bytes=10, log_keep=2)
        for date in ("2026-09-24", "2026-09-25", "2026-09-26"):
            write(f"{self.path}.{date}", date)
        write(self.path, "small")

        self.assertIsNone(janitor.rotate_serve_log(
            self.cfg, log_path=self.path, now=self.now))

        self.assertEqual(self.rotations(), [
            "serve.err.log.2026-09-25", "serve.err.log.2026-09-26"
        ])
        with open(self.path) as fh:
            self.assertEqual(fh.read(), "small")

    def test_invalid_limits_fail_before_touching_the_log(self):
        write(self.path, "content")
        for key, value in (("log_max_bytes", 0), ("log_keep", "five")):
            with self.subTest(key=key, value=value):
                cfg = copy.deepcopy(self.cfg)
                cfg["serve"][key] = value
                with self.assertRaisesRegex(ValueError, f"serve.{key}"):
                    janitor.rotate_serve_log(cfg, log_path=self.path, now=self.now)
                with open(self.path) as fh:
                    self.assertEqual(fh.read(), "content")


class BehaviorTests(Base):
    def setUp(self):
        super().setUp()
        self.state_patch = mock.patch.object(
            config, "STATE", os.path.join(self.tmp.name, "state"))
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)

    def test_dry_run_reports_without_deleting(self):
        run_id = self.make_run(12)
        self.push_branch("mahler/snapshot/13-run6")
        self.led.upsert_item("t", 13, state="done")
        self.ctx.dry_run = True
        janitor.maybe_run(self.ctx)
        self.assertTrue(any("would remove worktree" in l for l in self.ctx.lines))
        self.assertTrue(any("would delete remote branch mahler/snapshot/13-run6"
                            in l for l in self.ctx.lines))
        self.assertTrue(os.path.isdir(os.path.join(self.wtroot, "t", f"12-run{run_id}")))
        self.assertIn("refs/heads/mahler/snapshot/13-run6", self.remote_heads())
        self.assertIsNone(self.led.get_kv(janitor.KV_KEY))

    def test_runs_once_a_day(self):
        self.make_run(12)
        today = datetime.now().astimezone().date().isoformat()
        janitor.maybe_run(self.ctx)                 # sweeps, marks the day
        self.assertEqual(self.led.get_kv(janitor.KV_KEY), today)
        self.assertFalse(os.path.exists(os.path.join(self.wtroot, "t", "12-run1")))
        self.make_run(14)                           # another stale one, same day
        self.ctx.lines.clear()
        janitor.maybe_run(self.ctx)
        self.assertEqual(self.ctx.lines, [])        # gated: nothing swept again today
        self.assertTrue(os.path.isdir(os.path.join(self.wtroot, "t", "14-run2")))

    def test_missing_log_is_reported_without_preventing_sweep(self):
        run_id = self.make_run(12)
        wt = os.path.join(self.wtroot, "t", f"12-run{run_id}")

        janitor.maybe_run(self.ctx)

        self.assertFalse(os.path.isdir(wt))
        self.assertTrue(any("serve log rotation failed" in line
                            and "serve.err.log" in line for line in self.ctx.lines))

    def test_never_raises_over_an_unreachable_project(self):
        # "t2" is skipped outright (unreachable path); "t3" is reachable but
        # its sweep blows up mid-tick — that one must be caught and logged
        # without stopping "t"'s own sweep or the daily gate from being set.
        run_id = self.make_run(12)
        wt = os.path.join(self.wtroot, "t", f"12-run{run_id}")
        self.cfg["projects"]["t2"] = {"enabled": True, "repo": "x/y",
                                      "path": os.path.join(self.tmp.name, "gone")}
        self.cfg["projects"]["t3"] = {"enabled": True, "repo": "x/y",
                                      "path": os.path.join(self.tmp.name, "plain")}
        os.makedirs(os.path.join(self.tmp.name, "plain"))
        real_sweep = janitor.sweep

        def flaky(ctx, pol):
            if pol["name"] == "t3":
                raise RuntimeError("boom")
            return real_sweep(ctx, pol)

        with mock.patch.object(janitor, "sweep", side_effect=flaky):
            janitor.maybe_run(self.ctx)      # a broken project must not stop the tick

        self.assertTrue(any("t3" in l and "boom" in l for l in self.ctx.lines))
        self.assertFalse(os.path.isdir(wt))                      # t's own sweep still ran
        today = datetime.now().astimezone().date().isoformat()
        self.assertEqual(self.led.get_kv(janitor.KV_KEY), today)  # day still marked swept

    def test_log_rotation_failure_is_reported_without_preventing_sweep(self):
        run_id = self.make_run(12)
        wt = os.path.join(self.wtroot, "t", f"12-run{run_id}")

        with mock.patch.object(janitor, "rotate_serve_log",
                               side_effect=PermissionError("read-only")):
            janitor.maybe_run(self.ctx)

        self.assertFalse(os.path.isdir(wt))
        self.assertTrue(any("serve log rotation failed" in line and "read-only" in line
                            for line in self.ctx.lines))

    def test_orphans_are_reaped_before_run_directories_are_pruned(self):
        order = []
        with mock.patch.object(janitor, "rotate_serve_log", return_value=None), \
                mock.patch.object(janitor, "reap_orphan_processes",
                                  side_effect=lambda _ctx: order.append("reap")), \
                mock.patch.object(janitor, "prune_run_dirs",
                                  side_effect=lambda _ctx: (order.append("prune") or (0, 0))), \
                mock.patch.object(janitor, "sweep"):
            janitor.maybe_run(self.ctx)
        self.assertEqual(order, ["reap", "prune"])


class OrphanProcessTests(unittest.TestCase):
    def test_recorded_native_orphans_preserve_active_reused_and_unrecorded_processes(self):
        from types import SimpleNamespace
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        active = led.create_run(project="t", number=1, role="build", platform="x", epoch=1)
        ended = led.create_run(project="t", number=2, role="build", platform="x", epoch=1)
        led.update_run(ended, status="ended")
        with tempfile.TemporaryDirectory() as tmp:
            for marker, records in {
                str(active): {910001: dict(pid=910001, uid=os.getuid(), identity="active")},
                str(ended): {
                    910002: dict(pid=910002, uid=os.getuid(), identity="ended"),
                    910003: dict(pid=910003, uid=os.getuid(), identity="old-pid"),
                },
            }.items():
                run_dir = os.path.join(tmp, marker)
                os.makedirs(run_dir)
                runner._write_ownership(os.path.join(run_dir, runner.OWNERSHIP_FILE),
                                        marker, records)
            rows = {
                910001: dict(pid=910001, ppid=1, uid=os.getuid(), identity="active",
                             command="/usr/bin/tail", run_id=None),
                910002: dict(pid=910002, ppid=1, uid=os.getuid(), identity="ended",
                             command="/usr/bin/tail", run_id=None),
                910003: dict(pid=910003, ppid=1, uid=os.getuid(), identity="new-pid",
                             command="/usr/bin/tail", run_id=None),
                910004: dict(pid=910004, ppid=1, uid=os.getuid(), identity="unrecorded",
                             command="/usr/bin/tail", run_id=None),
            }
            ctx = SimpleNamespace(led=led, dry_run=False, say=mock.Mock())
            with mock.patch.object(config, "RUNS_DIR", tmp), \
                    mock.patch.object(runner.sys, "platform", "darwin"), \
                    mock.patch.object(runner, "_process_snapshot", return_value=rows), \
                    mock.patch.object(runner, "reap_run") as reap:
                self.assertEqual(
                    [p["pid"] for p in runner.find_run_processes(ppid=1)],
                    [910001, 910002])
                janitor.reap_orphan_processes(ctx)
                reap.assert_called_once_with(str(ended), ppid=1)
                reap.reset_mock()
                ctx.dry_run = True
                janitor.reap_orphan_processes(ctx)
                reap.assert_not_called()
                self.assertTrue(any("would reap" in call.args[0]
                                    for call in ctx.say.call_args_list))

    def test_only_finished_or_unknown_runs_are_reaped_and_dry_run_reports(self):
        from types import SimpleNamespace
        led = Ledger(":memory:")
        self.addCleanup(led.close)
        active = led.create_run(project="t", number=1, role="build", platform="x", epoch=1)
        ended = led.create_run(project="t", number=2, role="build", platform="x", epoch=1)
        led.update_run(ended, status="ended")
        ctx = SimpleNamespace(led=led, dry_run=False, say=mock.Mock())
        processes = [dict(pid=10000+i, run_id=str(rid), ppid=1)
                     for i, rid in enumerate((active, ended, 999999))]
        with mock.patch.object(runner, "find_run_processes", create=True,
                               return_value=processes) as find, \
                mock.patch.object(runner, "reap_run", create=True) as reap:
            janitor.reap_orphan_processes(ctx)
            find.assert_called_once_with(ppid=1)
            self.assertEqual(reap.call_args_list,
                             [mock.call(str(ended), ppid=1), mock.call("999999", ppid=1)])
            reap.reset_mock()
            ctx.dry_run = True
            janitor.reap_orphan_processes(ctx)
            reap.assert_not_called()
            self.assertTrue(ctx.say.called)


class StrayWorktreeProcessTests(Base):
    def stray(self, run_id, number, suffix=""):
        wt = os.path.join(self.wtroot, "t", f"{number}-run{run_id}{suffix}")
        os.makedirs(wt)
        exe = os.path.join(wt, "sleep")
        tests.copy_sleeper(exe)
        env = {k: v for k, v in os.environ.items() if k != "MAHLER_RUN_ID"}
        proc = subprocess.Popen([exe, "60"], start_new_session=True, env=env)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        time.sleep(.3)
        return wt, proc

    def test_ended_run_stray_reaped_with_run_id_event(self):
        run_id = self.make_run(31, with_wt=False)
        wt, proc = self.stray(run_id, 31)
        janitor.reap_orphan_processes(self.ctx)
        self.assertIsNotNone(proc.wait(10))
        ev = [e for e in self.led.q("SELECT * FROM events WHERE kind='reaped_worktree_process'")]
        self.assertEqual(len(ev), 1)
        self.assertEqual(json.loads(ev[0]["detail"])["run_id"], run_id)

    def test_deleted_worktree_stray_reaped(self):
        run_id = self.make_run(32, status="running", with_wt=False)
        wt, proc = self.stray(run_id, 32)
        shutil.rmtree(wt)
        janitor.reap_orphan_processes(self.ctx)
        self.assertIsNotNone(proc.wait(10))

    def test_running_run_stray_left_alone(self):
        run_id = self.make_run(33, status="running", with_wt=False)
        for suffix in ("", "-verify"):
            with self.subTest(suffix=suffix):
                wt, proc = self.stray(run_id, 33, suffix)
                janitor.reap_orphan_processes(self.ctx)
                self.assertIsNone(proc.poll())

    def test_stray_from_an_ended_runs_verify_checkout_is_reaped(self):
        run_id = self.make_run(34, with_wt=False)
        wt, proc = self.stray(run_id, 34, "-verify")
        janitor.reap_orphan_processes(self.ctx)
        self.assertIsNotNone(proc.wait(10))


if __name__ == "__main__":
    unittest.main()
