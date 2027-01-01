"""finalize: a build run that ends STATUS: DONE is a completed build (mahler#15).

DESIGN D18: the agent's job ends at commit+push+DONE; the conductor (code)
opens the PR and ships. Everything here runs against an in-memory Ledger with
gh, snapshot and worktree removal mocked: no GitHub, no subprocesses. The exception
is StagedHandoffTests, which uses real Git on repositories in a temp directory.
"""

import copy
import io
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
import unittest
from datetime import datetime, time as dtime, timedelta, timezone
from unittest import mock

import tests
from mahler import platforms, model_availability, config, desktop, failures, finalize, issue_drafts, janitor, no_change, prompt, router, runner, scheduler, ship, sync, tick, waits
from mahler import gh as gh_module
from mahler.ledger import Ledger, RoutedLedger, iso, remote_lease_operation
from tests.test_platforms import provider_error_events
from tests.test_runner import sh
from tests.test_verify_fallback import init_repo

NOW = datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)


def _clean_git(head):
    """Fake runner.git: HEAD is `head` and `status --porcelain` is clean."""
    return lambda wt, *args, **kw: "" if args[:1] == ("status",) else head


def setUpModule():
    # Hermetic: cline-free's free-list fetch must never reach the network (mahler#1507).
    from mahler import cline_free
    patcher = mock.patch.object(cline_free, "fetch_free_models", return_value=None)
    probe = mock.patch("mahler.platforms.probe_cline_model", return_value=True)
    for patcher_ in (patcher, probe):
        patcher_.start()
        unittest.addModuleCleanup(patcher_.stop)


class FakeGH:
    def __init__(self, state="OPEN"):
        self.state, self.comments = state, []
        self.head = "a" * 40
        self.pr_state = "OPEN"
        self.body = "## Done when\n- [ ] all checks pass\n"
        self.close_reason = "completed"
        self.linked_prs = []

    def issue_state(self, number):
        return self.state

    def issue_close_reason(self, number):
        return self.close_reason

    def closing_prs(self, number, *, local_only=False, include_cross_repo=False):
        return self.linked_prs

    def issue_comments(self, number):
        return [{"body": body} for body in self.comments]

    def comment(self, number, body):
        self.comments.append(body)

    def pr_view(self, number):
        return {"state": self.pr_state, "headRefOid": self.head, "baseRefOid": "base"}

    def issue_body(self, number):
        return self.body

    def push_branch(self, path, branch, ref):
        return self.head

    def pr_for_head(self, head):
        return None

    def pr_create(self, branch, base, title, body):
        return 12


class RunTests(unittest.TestCase):
    def setUp(self):
        from types import SimpleNamespace
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        # No real wait between snapshot tries. The number of tries is unchanged, and
        # test_snapshot_failure_keeps_the_worktree_and_still_ends_the_run asserts it.
        self.enterContext(mock.patch.object(finalize, "SNAPSHOT_RETRY_DELAY", 0))
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"]["x"] = {"path": self.tmp, "repo": "x/y"}
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.led.upsert_item("x", 5, state="working", priority=2, sorted_at=iso(NOW))
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh = FakeGH()
        self.run_id = self.led.create_run(project="x", number=5, role="build",
                                          platform="cline-free", epoch=1, status="running")
        self.led.claim("x", 5, f"run:{self.run_id}", "auto",
                       self.cfg["defaults"]["auto_lease_minutes"],
                       platform="cline-free", run_id=self.run_id)
        self.log = os.path.join(self.tmp, "agent.log")
        self.run = {"id": self.run_id, "project": "x", "number": 5, "role": "build",
                    "platform": "cline-free", "epoch": 1, "pid": None,
                    "worktree": os.path.join(self.tmp, "wt"), "branch": "mahler/5-x",
                    "log_path": self.log, "status_path": os.path.join(self.tmp, "exit"),
                    "started_at": iso(NOW), "stop_reason": None}

    def test_run_end_reaps_unmarked_worktree_process_and_logs_run_id(self):
        from types import SimpleNamespace
        import subprocess, time
        wt = self.run["worktree"]
        os.makedirs(wt)
        exe = os.path.join(wt, "sleep")
        tests.copy_sleeper(exe)
        env = {k: v for k, v in os.environ.items() if k != "MAHLER_RUN_ID"}
        proc = subprocess.Popen([exe, "60"], start_new_session=True, env=env)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        time.sleep(.3)
        ending = SimpleNamespace(
            ctx=self.ctx, led=self.led, run=self.run, keep_worktree=True,
            project="x", number=5, outcome="blocked", reason=None, stale=True,
            pol={"path": self.tmp}, log={}, verb=None, saved=None)
        with mock.patch.object(finalize, "cancel_fallback_verify"), \
                mock.patch.object(finalize, "_check_estimate_calibration"), \
                mock.patch("mahler.history.index_run"), \
                mock.patch("mahler.history.record_run_note"):
            finalize._close_the_books(ending, 0)
        self.assertIsNotNone(proc.wait(10))
        ev = self.led.q("SELECT * FROM events WHERE kind='reaped_worktree_process'")
        self.assertEqual([json.loads(e["detail"])["run_id"] for e in ev], [self.run_id])

    def test_close_the_books_reaps_even_when_worktree_kept(self):
        from types import SimpleNamespace
        e = SimpleNamespace(ctx=self.ctx, led=self.led, run=self.run, keep_worktree=True,
                            project="x", number=5, outcome="blocked", reason=None, stale=True,
                            pol={"path": self.tmp}, log={}, verb=None, saved=None)
        with mock.patch.object(runner, "reap_run_worktree") as reap, \
                mock.patch.object(finalize, "cancel_fallback_verify"), \
                mock.patch.object(finalize, "_check_estimate_calibration"), \
                mock.patch("mahler.history.index_run"), \
                mock.patch("mahler.history.record_run_note"):
            finalize._close_the_books(e, 0)
        reap.assert_called_once_with(self.ctx, self.run)

    def test_parent_evidence_recovers_earlier_result(self):
        from types import SimpleNamespace
        self.led.upsert_item("x", 5, issue_body="<!-- mahler:parent-verify:9:abc -->")
        evidence = ("PARENT-EVIDENCE:\n- met | Docs | verified\nEND-PARENT-EVIDENCE\n"
                    "STATUS: DONE")
        final = "STATUS: DONE"
        ending = SimpleNamespace(run=self.run, item=self.led.item("x", 5),
                                 log={"final": final, "results": [evidence, final]},
                                 led=self.led, project="x", number=5, outcome="")
        self.assertTrue(finalize._parent_evidence_recorded(ending))
        record = json.loads(self.led.get_kv(sync.evidence_key("x", 5, self.run_id)))
        self.assertEqual(record["entries"], [{"met": True, "criterion": "Docs", "evidence": "verified"}])

    def test_parent_evidence_rejects_retraction_missing_or_malformed_final(self):
        from types import SimpleNamespace
        self.led.upsert_item("x", 5, issue_body="<!-- mahler:parent-verify:9:abc -->")
        evidence = ("PARENT-EVIDENCE:\n- met | Docs | verified\nEND-PARENT-EVIDENCE\n"
                    "STATUS: DONE")
        cases = [
            ("STATUS: NEEDS-YOU", [evidence, "STATUS: NEEDS-YOU"], "evidence block missing"),
            ("STATUS: DONE", [evidence, "STATUS: BLOCKED\nSTATUS: DONE"], "evidence block missing"),
            ("STATUS: DONE", ["no evidence", "STATUS: DONE"], "evidence block missing"),
            ("PARENT-EVIDENCE:\n- invalid\nEND-PARENT-EVIDENCE\nSTATUS: DONE",
             [evidence], "malformed evidence line"),
        ]
        for final, results, error in cases:
            with self.subTest(final=final, results=results):
                ending = SimpleNamespace(run=self.run, item=self.led.item("x", 5),
                                         log={"final": final, "results": results},
                                         led=self.led, project="x", number=5, outcome="")
                self.assertFalse(finalize._parent_evidence_recorded(ending))
                self.assertIn(error, ending.outcome)
                self.assertIsNone(self.led.get_kv(sync.evidence_key("x", 5, self.run_id)))

    def test_parent_verify_two_result_log_finalizes_with_evidence(self):
        self.run["platform"] = "claude"
        self.cfg["platforms"]["claude"] = {"kind": "claude"}
        self.led.upsert_item("x", 5, issue_body="<!-- mahler:parent-verify:9:abc -->")
        evidence = "PARENT-EVIDENCE:\n- met | Docs | verified\nEND-PARENT-EVIDENCE\nSTATUS: DONE"
        final = "## Manual steps for the owner\nNone\nSTATUS: DONE"
        Path(self.log).write_text("".join(json.dumps({"type": "result", "subtype": "success",
                                                     "result": text}) + "\n"
                                          for text in (evidence, final)))
        self.finalize()
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        record = json.loads(self.led.get_kv(sync.evidence_key("x", 5, self.run_id)))
        self.assertEqual(record["entries"][0]["evidence"], "verified")

    def test_parent_verify_missing_or_retracted_evidence_retries(self):
        evidence = "PARENT-EVIDENCE:\n- met | Docs | verified\nEND-PARENT-EVIDENCE\nSTATUS: DONE"
        for earlier in ((evidence, "STATUS: NEEDS-YOU"), ("no evidence",)):
            with self.subTest(earlier=earlier):
                case = RunTests(methodName="runTest")
                case.setUp()
                try:
                    case.run["platform"] = "claude"
                    case.cfg["platforms"]["claude"] = {"kind": "claude"}
                    case.led.upsert_item("x", 5, issue_body="<!-- mahler:parent-verify:9:abc -->")
                    final = "## Manual steps for the owner\nNone\nSTATUS: DONE"
                    Path(case.log).write_text("".join(
                        json.dumps({"type": "result", "subtype": "success", "result": text}) + "\n"
                        for text in (*earlier, final)))
                    case.finalize()
                    self.assertEqual(case.led.item("x", 5)["attempts"], 1)
                    self.assertIsNone(case.led.get_kv(sync.evidence_key("x", 5, case.run_id)))
                    self.assertIn("evidence block missing", case.led.run(case.run_id)["outcome"])
                finally:
                    case.doCleanups()

    def test_sort_ready_checks_fresh_body_before_build(self):
        self.led.upsert_item("x", 5, state="working", sorted_at=None)
        self.run["role"] = "sort"
        self.led.update_run(self.run_id, role="sort")
        self.gh.body = "## Plan\n- Fetch raw issue comments.\n## Done when\n- [ ] Done\n"
        with open(self.log, "w") as fh:
            fh.write("STATUS: READY\n")
        self.finalize()
        self.assertEqual(self.led.item("x", 5)["state"], "inbox")
        self.assertIn("rewrite", self.led.get_kv("plan-note:x#5").lower())

    def test_sort_repairs_prerequisites_before_ready(self):
        self.led.upsert_item("x", 5, state="working", sorted_at=None, depends="[77]")
        self.run["role"] = "sort"
        self.led.update_run(self.run_id, role="sort")
        self.gh.body = "## Plan\nImplement.\n## Done when\n- [ ] #9 closed with merged PR\n"
        self.gh.edit_issue_body = mock.Mock()
        with open(self.log, "w") as fh:
            fh.write("STATUS: READY\n")
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(json.loads(item["depends"]), [9, 77])
        self.assertEqual(gh_module.depends_of(self.gh.edit_issue_body.call_args.args[1]), [9])

    def test_manual_steps_stream_terminal_messages_exclude_tools_and_earlier_text(self):
        report = "## Manual steps for the owner\nNone\nSTATUS: DONE done"
        for kind, event in (
            ("kilo", lambda text: {"type": "text", "part": {"type": "text", "text": text}}),
            ("vibe", lambda text: {"type": "message", "role": "assistant", "content": text}),
        ):
            with self.subTest(kind=kind):
                Path(self.log).write_text(json.dumps(event("earlier commentary")) + "\n"
                    + json.dumps(event(report)) + "\n"
                    + json.dumps({"type": "tool_result", "text": "untrusted tool text"}) + "\n")
                log = finalize.platforms.read_log(self.log, kind)
                self.assertEqual(log["terminal_report"], report)
                Path(self.log).write_text(json.dumps(event(report)) + "\n"
                    + json.dumps(event("STATUS: DONE missing handoff")) + "\n")
                log = finalize.platforms.read_log(self.log, kind)
                with self.assertRaises(ValueError):
                    finalize.parse_manual_steps(log["terminal_report"])

    def test_manual_steps_ignores_nonterminal_structured_text(self):
        self.run["platform"] = "claude"
        self.cfg["platforms"]["claude"] = {"kind": "claude"}
        Path(self.log).write_text(json.dumps({"type": "assistant", "message": {
            "content": [{"type": "text", "text": "## Manual steps for the owner\nNone"}]}})
            + "\n" + json.dumps({"type": "result", "result": "STATUS: DONE done"}) + "\n")
        self.finalize()
        # Non-terminal text is never read as the handoff; the unreadable
        # sentinel is recorded instead of "None" (mahler#1920).
        self.assertEqual(self.led.item("x", 5)["manual_steps"],
                         finalize.MANUAL_STEPS_UNREADABLE)

    def test_manual_steps_plaintext_is_not_truncated(self):
        steps = "1. Open https://example.com and tap Save. " + "Details " * 250
        Path(self.log).write_text("## Manual steps for the owner\n" + steps
                                 + "\nSTATUS: DONE done\n")
        self.finalize()
        self.assertEqual(self.led.item("x", 5)["manual_steps"], steps.strip())

    def test_manual_steps_parser(self):
        heading = "## Manual steps for the owner\n"
        for content, expected in (
            ("None", "None"),
            ("1. Open https://example.com/settings.\n   Tap Save.\n2. Tap Done.",
             "1. Open https://example.com/settings. Tap Save.\n2. Tap Done."),
        ):
            self.assertEqual(finalize.parse_manual_steps(heading + content + "\nSTATUS: DONE done"), expected)
        for content in ("", "- Tap Save", "None\n1. Tap Save", "1. ",
                        "1. Tap Save (5 minutes)", "1. Wait two hours",
                        "1. Tap Save (~10 min)", "1. Tap Save\nprose",
                        "1. Tap Save\n" + heading + "None"):
            with self.subTest(content=content), self.assertRaises(ValueError):
                finalize.parse_manual_steps(heading + content)
        with self.assertRaises(ValueError):
            finalize.parse_manual_steps("No section")

    def _done_ending(self, report, body="", role="build", reason=None):
        self.run["role"] = role
        ending = finalize.Ending(self.ctx, self.run, self.led.item("x", 5),
            self.ctx.policy("x"), {"final": report + "\nSTATUS: DONE done"},
            "cline", "DONE", "done", reason, "DONE")
        ending.pr_body = body
        ending.saved = {"ref": "saved"}
        return ending

    def test_manual_steps_parser_real_world_variants(self):
        H = "## Manual steps for the owner"
        ok = {
            "None.": H + "\nNone.",
            "none": H + "\nnone",
            "- None": H + "\n- None",
            "N/A": H + "\nN/A",
            "###": "### Manual steps for the owner\nNone",
            "######": "###### Manual steps for the owner\n\nNone.",
            "bold": "**Manual steps for the owner**\nNone",
            "unheaded inline": "Manual steps for the owner: None",
            "unheaded inline period": "Manual steps for the owner: None.",
            "unheaded following": "Manual steps for the owner:\nNone",
            "bold inline": "**Manual steps for the owner:** N/A",
            "parent evidence": H + "\nNone\nPARENT-EVIDENCE:\n- foo: bar\nEND-PARENT-EVIDENCE\nSTATUS: DONE x",
            "parent evidence blank": H + "\nNone\n\nPARENT-EVIDENCE:\nfoo\nEND-PARENT-EVIDENCE",
        }
        for name, text in ok.items():
            with self.subTest(name=name):
                self.assertEqual(finalize.parse_manual_steps(text), "None")
        steps = H + "\n1. Open the app and note the 15-minute timer.\n2. Tap Done.\n\nPARENT-EVIDENCE:\nx\nEND-PARENT-EVIDENCE\nSTATUS: DONE"
        self.assertEqual(finalize.parse_manual_steps(steps),
                         "1. Open the app and note the 15-minute timer.\n2. Tap Done.")
        self.assertEqual(finalize.parse_manual_steps(
            "Manual steps for the owner:\n1. Tap the 30-day trial banner."),
            "1. Tap the 30-day trial banner.")
        self.assertEqual(finalize.parse_manual_steps(H + "\n1. Watch a 5-minute video."),
                         "1. Watch a 5-minute video.")
        for step in ("Tap Save, takes 5 minutes.", "Tap Save ~10 min", "Tap Save (5 minutes)",
                     "Wait two hours."):
            with self.subTest(step=step), self.assertRaises(ValueError):
                finalize.parse_manual_steps(H + "\n1. " + step)
        for bad in (H + "\nNone\n" + H + "\nNone",
                    "```\n" + H + "\nNone\n```\n",
                    "### Manual steps for the owner\n1. a\n\n## Manual steps for the owner\nNone"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                finalize.parse_manual_steps(bad)

    def test_manual_steps_unparseable_done_ships_with_sentinel(self):
        heading = "## Manual steps for the owner\n"
        for role in ("build", "fix"):
            for report, body in (
                ("", ""),
                (heading + "None", heading + "None"),
                (heading + "- Tap Save", ""),
                ("", heading + "1. Tap Save (5 minutes)"),
                (heading + "1. Tap Save\n2.", ""),
            ):
                with self.subTest(role=role, report=report, body=body):
                    self.led.upsert_item("x", 5, attempts=0, manual_steps="1. Prior step.")
                    finalize._ended_done(self._done_ending(report, body, role))
                    item = self.led.item("x", 5)
                    self.assertEqual(item["state"], "verifying")
                    self.assertEqual(item["attempts"], 0)
                    self.assertEqual(item["manual_steps"], finalize.MANUAL_STEPS_UNREADABLE)

    OWNER = "## Manual steps for the owner\n"
    AGENT = "## Post-merge steps for an agent\n"

    def _agent_steps(self):
        return finalize.stored_agent_steps(self.led, "x", 5)

    def test_agent_steps_are_stored_apart_from_owner_steps(self):
        report = (self.OWNER + "1. Set the API_KEY secret\n\n"
                  + self.AGENT + "1. Copy `a.js` to the themes folder.\n"
                  "   Then run `spicetify apply`.\n2. Load the LaunchAgent (10 minutes)\n")
        for text in (report, self.AGENT + "1. Restart it\n" + self.OWNER + "None"):
            finalize._ended_done(self._done_ending(text))
            if text is report:
                self.assertEqual(self.led.item("x", 5)["manual_steps"],
                                 "1. Set the API_KEY secret")
                self.assertEqual(self._agent_steps(), [
                    "Copy `a.js` to the themes folder. Then run `spicetify apply`.",
                    "Load the LaunchAgent (10 minutes)"])
        self.assertEqual(self.led.item("x", 5)["manual_steps"], "None")
        self.assertEqual(self._agent_steps(), ["Restart it"])

    def test_agent_step_closing_keywords_are_neutralized_only_in_pr_body(self):
        steps = [
            "After loading the job, close #123",
            "closes #124",
            "fix #125",
            "Fixes: #234",
            "fixed owner/repo#346",
            "resolve #126",
            "resolves owner/repo#345",
            "resolved #127",
            "ClOsEd https://github.com/owner/repo/issues/456",
            "Already `close #567`",
            "> close #678",
            "<!-- close #789 -->",
            "Example ```close #890```",
        ]
        report = self.OWNER + "None\n" + self.AGENT + "\n".join(
            f"{i}. {step}" for i, step in enumerate(steps, 1))

        finalize._ended_done(self._done_ending(report))

        self.assertEqual(self._agent_steps(), steps)
        body = self.led.get_kv("pr-body:x#5")
        expected = [
            "After loading the job, `close #123`",
            "`closes #124`",
            "`fix #125`",
            "`Fixes: #234`",
            "`fixed owner/repo#346`",
            "`resolve #126`",
            "`resolves owner/repo#345`",
            "`resolved #127`",
            "`ClOsEd https://github.com/owner/repo/issues/456`",
            "Already `close #567`",
            "> close #678",
            "<!-- close #789 -->",
            "Example ```close #890```",
        ]
        self.assertIn(self.AGENT + "\n".join(
            f"{i}. {step}" for i, step in enumerate(expected, 1)), body)
        fenced = "```text\nclose #890\n```"
        self.assertEqual(finalize._neutralize_closing_phrases(fenced), fenced)

    def test_unusable_agent_section_stores_nothing_and_costs_nothing(self):
        cases = {"missing": ("", False), "none": (self.AGENT + "None", False),
                 "bullets": (self.AGENT + "- Restart it", True),
                 "misnumbered": (self.AGENT + "1. Restart it\n3. Check it", True),
                 "empty": (self.AGENT, True),
                 "fenced": ("```\n" + self.AGENT + "1. Restart it\n```", True),
                 "duplicate": (self.AGENT + "1. Restart it\n\n" + self.AGENT + "1. Copy it", True)}
        for name, (section, logged) in cases.items():
            with self.subTest(case=name):
                self.led.upsert_item("x", 5, attempts=0)
                self.ctx.lines.clear()
                finalize._ended_done(self._done_ending(self.OWNER + "None\n\n" + section))
                item = self.led.item("x", 5)
                self.assertEqual((item["state"], item["attempts"], item["manual_steps"]),
                                 ("verifying", 0, "None"))
                self.assertIsNone(self.led.get_kv("agent_steps:x#5"))
                self.assertIsNone(self.led.get_kv("pr-body:x#5"))
                self.assertEqual(any("agent steps ignored" in line for line in self.ctx.lines),
                                 logged)
                self.assertEqual(finalize.parse_agent_steps(section), [])

    def test_fix_run_keeps_or_replaces_the_builds_agent_steps(self):
        finalize._ended_done(self._done_ending(self.OWNER + "None\n" + self.AGENT + "1. Restart it"))
        for section, want in (("", ["Restart it"]), (self.AGENT + "- broken", ["Restart it"]),
                              (self.AGENT + "1. Copy it", ["Copy it"]),
                              (self.AGENT + "None", [])):
            with self.subTest(section=section):
                # a later run's own PR text replaces the stored text before this point
                self.led.set_kv("pr-body:x#5", "## Evidence\nran it")
                finalize._ended_done(self._done_ending(
                    self.OWNER + "None\n" + section, role="fix"))
                self.assertEqual(self._agent_steps(), want)
                body = self.led.get_kv("pr-body:x#5")
                self.assertIn("## Evidence\nran it", body)
                self.assertIn(self.AGENT + (f"1. {want[0]}" if want else "None"), body)

    def test_build_with_no_usable_agent_steps_clears_earlier_steps(self):
        for section in ("", self.AGENT + "- broken"):
            with self.subTest(section=section):
                finalize._ended_done(self._done_ending(
                    self.OWNER + "None\n" + self.AGENT + "1. Load old job"))
                finalize._ended_done(self._done_ending(self.OWNER + "None\n" + section))
                self.assertIsNone(self.led.get_kv("agent_steps:x#5"))
                self.assertNotIn("Load old job", self.led.get_kv("pr-body:x#5") or "")

    def test_verify_green_fallback_records_agent_steps(self):
        ending = self._done_ending(self.AGENT + "1. Restart it", reason="timeout")
        ending.verify_green = True
        finalize._ended_unconfirmed(ending)
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        self.assertEqual(self._agent_steps(), ["Restart it"])

    def test_agent_steps_are_redacted_before_storage(self):
        from mahler import redact
        ghp = "ghp_" + "a" * 36
        finalize._ended_done(self._done_ending(
            self.OWNER + "None\n" + self.AGENT + f"1. Run it with {ghp}"))
        for key in ("agent_steps:x#5", "pr-body:x#5"):
            self.assertNotIn(ghp, self.led.get_kv(key))
            self.assertIn(redact.MARK, self.led.get_kv(key))

    def test_item_with_only_agent_steps_gets_no_your_move_card(self):
        from mahler import handoff
        finalize._ended_done(self._done_ending(self.OWNER + "None\n" + self.AGENT + "1. Restart it"))
        self.led.upsert_item("x", 5, state="shipped")
        item = self.led.item("x", 5)
        self.assertEqual(handoff.desired(self.led, item, []), ("Done", None, []))
        self.assertEqual(handoff.combined_optional(item, []), [])

    def test_manual_steps_timeout_done_ships_with_sentinel(self):
        ending = self._done_ending("", reason="timeout")
        ending.verify_green = True
        finalize._ended_unconfirmed(ending)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "verifying")
        self.assertEqual(item["manual_steps"], finalize.MANUAL_STEPS_UNREADABLE)

    def test_manual_steps_valid_report_or_pr_body_replaces_prior(self):
        for role in ("build", "fix"):
            for source in ("final", "pr_body"):
                self.run["role"] = role
                self.led.upsert_item("x", 5, manual_steps="1. Old action.", branch="saved")
                ending = finalize.Ending(self.ctx, self.run, self.led.item("x", 5),
                    self.ctx.policy("x"), {"final": "STATUS: DONE done"}, "cline",
                    "DONE", "done", None, "DONE")
                report = "## Manual steps for the owner\nNone\n"
                if source == "final":
                    ending.log["final"] = report + "STATUS: DONE done"
                else:
                    ending.pr_body = report
                finalize._ended_done(ending)
                self.assertEqual(self.led.item("x", 5)["manual_steps"], "None")
                self.assertEqual(self.led.item("x", 5)["state"], "verifying")

    def test_review_fail_with_incomplete_convergence_keeps_blocker(self):
        finding = dict(severity="blocking", category="spec", location="app.py:50",
                       scenario="Query is not cleared", consequence="Search returns no results",
                       done_when="- [ ] all checks pass")
        self.run["role"] = "review"
        self.led.update_run(self.run_id, role="review")
        self.led.upsert_item("x", 5, pr=88)
        self.led.set_kv("review:x#5", json.dumps({
            "run_id": self.run_id, "pr": 88, "sha": self.gh.head}))
        payload = {"findings": [{**finding, "convergence": {"relation": "unresolved"}}]}
        Path(self.log).write_text("STATUS: REVIEW-FAIL " + json.dumps(payload) + "\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)
        result = json.loads(self.led.get_kv("review:x#5"))
        self.assertEqual(result["verdict"], "fail")
        self.assertEqual(result["classified"], [finding])
        self.assertIn("Query is not cleared", result["findings"])
        self.assertIsNone(self.led.get_kv("reviewinconclusive:x#5:" + self.gh.head))
        history = json.loads(self.led.get_kv("reviewfindings:x#5"))
        self.assertEqual(history[0]["classified"], [finding])

    def test_review_fail_rejected_by_validation_records_reason_and_payload(self):
        self.run["role"] = "review"
        self.led.update_run(self.run_id, role="review")
        self.led.upsert_item("x", 5, pr=88)
        self.led.set_kv("review:x#5", json.dumps({
            "run_id": self.run_id, "pr": 88, "sha": self.gh.head}))
        text = json.dumps({"findings": [dict(
            severity="blocking", category="scope", location="a.py:1", scenario="s",
            consequence="c", done_when="not in the issue")]})
        Path(self.log).write_text("STATUS: REVIEW-FAIL " + text + "\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)
        events = [e["detail"] for e in self.led.q(
            "SELECT detail FROM events WHERE kind='review_rejected'")]
        self.assertEqual(len(events), 1)
        self.assertIn("review verdict rejected by validation", events[0])
        self.assertIn("exact Done-when", events[0])
        [seen] = json.loads(self.led.get_kv("reviewinconclusive:x#5:" + self.gh.head))
        self.assertEqual((seen["run_id"], seen["sha"], seen["verb"], seen["text"]),
                         (self.run_id, self.gh.head, "REVIEW-FAIL", text))
        self.assertIn("exact Done-when", seen["error"])

    def ci_retry_fixture(self):
        self.run["role"] = "fix"
        self.led.update_run(self.run_id, role="fix")
        self.led.upsert_item("x", 5, pr=88, attempts=1, esc_fails=1)
        cycle = "red:x#5:88:" + self.gh.head
        self.led.set_kv(cycle, iso(NOW))
        self.led.set_kv(cycle + ":charged", "1")
        self.led.set_kv(f"ci-fix:{self.run_id}", json.dumps({
            "cycle": cycle, "pr": 88, "sha": self.gh.head,
            "before": {"attempts": 0, "esc_tier": 0, "esc_fails": 0},
            "after": {"attempts": 1, "esc_tier": 0, "esc_fails": 1}}))
        self.gh.ci_retry_runs = mock.Mock(return_value=[{"id": 10, "attempt": 1}])
        Path(self.log).write_text("STATUS: BLOCKED CI-RETRY verify hit unrelated fd flake\n")
        return "ci-rerun:x#5:88:" + self.gh.head

    def test_ci_retry_refunds_own_charge_once_and_returns_to_verification(self):
        key = self.ci_retry_fixture()
        with mock.patch.object(runner, "git", side_effect=[self.gh.head, ""]):
            self.finalize()
        self.assertEqual((self.led.item("x", 5)["state"], self.led.item("x", 5)["attempts"],
                          self.led.item("x", 5)["esc_fails"]), ("verifying", 0, 0))
        self.assertEqual(json.loads(self.led.get_kv(key))["fix_run"], self.run_id)
        self.finalize()
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)

    def test_unrelated_advisory_fix_returns_to_ci_before_exhaustion(self):
        self.ci_retry_fixture()
        self.led.upsert_item("x", 5, attempts=2, esc_fails=1)
        Path(self.log).write_text(
            "STATUS: BLOCKED unrelated critical advisory on unchanged lockfile\n")
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"], item["esc_fails"]),
                         ("verifying", 2, 1))

    def test_ci_retry_real_selector_with_sibling_workflow_hands_off_to_rerun(self):
        key = self.ci_retry_fixture()
        client = gh_module.GH("x/y")
        failed = {"id": 10, "head_sha": self.gh.head, "workflow_id": 8,
                  "run_attempt": 1, "status": "completed", "conclusion": "failure"}
        view = {"state": "OPEN", "headRefOid": self.gh.head, "baseRefName": "main",
                "statusCheckRollup": [{"name": "checks", "conclusion": "FAILURE"}]}
        self.gh.pr_view = mock.Mock(return_value=view)
        self.gh.ci_retry_runs = client.ci_retry_runs
        self.gh.rerun_failed_jobs = mock.Mock()
        self.gh.actions_run = mock.Mock(return_value=failed)
        def reply(method, path, payload=None):
            if path.startswith("actions/runs?"):
                return {"total_count": 2, "workflow_runs": [
                    failed, {**failed, "id": 11, "conclusion": "success"}]}
            return {"total_count": 1, "jobs": [{"name": "checks", "conclusion": "failure"}]}
        with mock.patch.object(client, "_api_json", side_effect=reply), \
                mock.patch.object(runner, "git", side_effect=_clean_git(self.gh.head)):
            self.finalize()
        self.assertEqual((self.led.item("x", 5)["state"],
                          self.led.item("x", 5)["attempts"]), ("verifying", 0))
        self.assertEqual(json.loads(self.led.get_kv(key))["fix_run"], self.run_id)
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "_ship_lease", return_value=True), \
                mock.patch.object(ship, "_ci_pending"):
            for _ in range(2):
                self.assertTrue(ship._ci_rerun(self.ctx, "x", self.led.item("x", 5),
                                               88, view, {"checks"}))
        self.gh.rerun_failed_jobs.assert_called_once_with(10)
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)

    def test_ci_retry_rejects_changed_dirty_generic_interrupted_or_spent(self):
        for case in ("head", "dirty", "generic", "interrupted", "spent", "cycle"):
            with self.subTest(case=case):
                key = self.ci_retry_fixture()
                self.run["stop_reason"] = None
                git = [self.gh.head, ""]
                if case == "head":
                    git[0] = "changed"
                elif case == "dirty":
                    git[1] = " M file"
                elif case == "generic":
                    Path(self.log).write_text("STATUS: BLOCKED flaky CI\n")
                elif case == "interrupted":
                    self.run["stop_reason"] = "timeout"
                elif case == "spent":
                    self.led.set_kv(key, '{"done": true}')
                else:
                    self.led.set_kv("red:x#5:88:" + self.gh.head + ":charged", None)
                item = self.led.item("x", 5)
                e = finalize.Ending(self.ctx, self.run, item, self.ctx.policy("x"), {}, "cline",
                    "BLOCKED", "flaky CI" if case == "generic" else "CI-RETRY fd flake",
                    self.run["stop_reason"], "BLOCKED")
                with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                        mock.patch.object(runner, "git", side_effect=git):
                    self.assertIsNone(finalize._prepare_ci_retry(e))
                self.led.set_kv(key, None)

    def test_ci_retry_rejection_records_event_naming_guard(self):
        for case, guard in (("head", "head_mismatch"), ("dirty", "dirty_worktree"),
                            ("spent", "spent"), ("cycle", "cycle_missing"),
                            ("noruns", "no_retry_runs"),
                            ("stale", "stale"), ("interrupted", "interrupted")):
            with self.subTest(case=case):
                key = self.ci_retry_fixture()
                git = [self.gh.head, ""]
                if case == "head":
                    git[0] = "changed"
                elif case == "dirty":
                    git[1] = " M file"
                elif case == "spent":
                    self.led.set_kv(key, '{"done": true}')
                elif case == "cycle":
                    self.led.set_kv("red:x#5:88:" + self.gh.head + ":charged", None)
                elif case in ("stale", "interrupted"):
                    pass
                else:
                    self.gh.ci_retry_runs = mock.Mock(return_value=[])
                e = finalize.Ending(self.ctx, self.run, self.led.item("x", 5), self.ctx.policy("x"),
                    {}, "cline", "BLOCKED", "CI-RETRY HTTP 429 from Maven Central", None, "BLOCKED")
                if case == "stale":
                    e.stale = True
                elif case == "interrupted":
                    e.reason = "timeout"
                with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                        mock.patch.object(runner, "git", side_effect=git):
                    self.assertIsNone(finalize._prepare_ci_retry(e))
                row = self.led.con.execute(
                    "SELECT detail FROM events WHERE kind='ci_retry_rejected' ORDER BY id DESC LIMIT 1"
                ).fetchone()
                self.assertEqual(json.loads(row[0]), {"run": self.run_id, "guard": guard})
                self.led.con.execute("DELETE FROM events WHERE kind='ci_retry_rejected'")
                self.led.set_kv(key, None)

    def test_non_ci_retry_blocked_records_no_ci_retry_rejected_event(self):
        self.ci_retry_fixture()
        e = finalize.Ending(self.ctx, self.run, self.led.item("x", 5), self.ctx.policy("x"),
            {}, "cline", "BLOCKED", "needs credentials", None, "BLOCKED")
        e.stale = True
        self.assertIsNone(finalize._prepare_ci_retry(e))
        self.assertIsNone(self.led.con.execute(
            "SELECT 1 FROM events WHERE kind='ci_retry_rejected'").fetchone())

    def test_registry_429_ci_retry_reruns_without_charging_attempt(self):
        key = self.ci_retry_fixture()
        Path(self.log).write_text(
            "STATUS: BLOCKED CI-RETRY run 1 failed at dependency resolution with Maven Central HTTP 429\n")
        with mock.patch.object(runner, "git", side_effect=[self.gh.head, ""]):
            self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"], item["esc_tier"], item["esc_fails"]),
                         ("verifying", 0, 0, 0))
        self.assertIsNotNone(self.led.get_kv(key))

    def test_ci_retry_accepts_pr_only_required_check_missing_on_base(self):
        key = self.ci_retry_fixture()
        self.gh.required_status_checks = mock.Mock(return_value={"test"})
        self.gh.base_checks = mock.Mock(return_value=[
            {"name": name, "conclusion": "SUCCESS"}
            for name in ("check-and-repair", "guard", "deploy")
        ])
        self.gh.rerun_failed_jobs = mock.Mock()
        view = {"state": "OPEN", "headRefOid": self.gh.head, "baseRefName": "main",
                "statusCheckRollup": [{"name": "test", "conclusion": "FAILURE"}]}
        self.gh.pr_view = mock.Mock(return_value=view)
        with mock.patch.object(runner, "git", side_effect=_clean_git(self.gh.head)):
            self.finalize()
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        self.assertIsNotNone(self.led.get_kv(key))
        self.assertIsNone(self.led.con.execute(
            "SELECT 1 FROM events WHERE kind='ci_retry_rejected'").fetchone())
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(ship, "_ship_lease", return_value=True), \
                mock.patch.object(ship, "_ci_pending"):
            self.assertTrue(ship._ci_rerun(
                self.ctx, "x", self.led.item("x", 5), 88, view, {"test"}))
        self.gh.rerun_failed_jobs.assert_called_once_with(10)

    def test_ci_retry_base_reported_failures_still_rejected(self):
        for check in ({"name": "guard", "conclusion": "FAILURE"},
                      {"context": "test", "state": "FAILURE"},
                      {"name": "guard", "status": "IN_PROGRESS"}):
            with self.subTest(check=check):
                self.ci_retry_fixture()
                self.gh.required_status_checks = mock.Mock(return_value={"test"})
                self.gh.base_checks = mock.Mock(return_value=[check])
                e = finalize.Ending(self.ctx, self.run, self.led.item("x", 5),
                    self.ctx.policy("x"), {}, "cline", "BLOCKED", "CI-RETRY 429",
                    None, "BLOCKED")
                with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                        mock.patch.object(runner, "git", side_effect=_clean_git(self.gh.head)):
                    self.assertIsNone(finalize._prepare_ci_retry(e))
                row = self.led.con.execute(
                    "SELECT detail FROM events WHERE kind='ci_retry_rejected' ORDER BY id DESC LIMIT 1"
                ).fetchone()
                self.assertEqual(json.loads(row[0])["guard"], "base_not_green")

    def test_ci_retry_accepts_empty_base_rollup(self):
        self.ci_retry_fixture()
        self.gh.required_status_checks = mock.Mock(return_value={"test"})
        self.gh.base_checks = mock.Mock(return_value=[])
        with mock.patch.object(runner, "git", side_effect=_clean_git(self.gh.head)):
            self.finalize()
        self.assertEqual((self.led.item("x", 5)["state"],
                          self.led.item("x", 5)["attempts"]), ("verifying", 0))

    def test_ci_retry_accepts_and_refunds_when_prefix_ci_rerun_record_completed(self):
        key = self.ci_retry_fixture()
        self.led.set_kv(key, json.dumps({
            "runs": [{"id": 10, "attempt": 1}],
            "since": iso(NOW),
            "done": True,
        }))
        self.gh.base_checks = mock.Mock(return_value=[{"name": "checks", "conclusion": "SUCCESS"}])
        with mock.patch.object(runner, "git", side_effect=[self.gh.head, ""]):
            self.finalize()
        self.assertEqual((self.led.item("x", 5)["state"], self.led.item("x", 5)["attempts"],
                          self.led.item("x", 5)["esc_fails"]), ("verifying", 0, 0))
        record = json.loads(self.led.get_kv(key))
        self.assertEqual(record["fix_run"], self.run_id)
        self.assertFalse(record.get("done"))

    def test_ci_retry_rejects_when_base_branch_not_green_or_second_fix_run(self):
        for case in ("base_red", "base_pending", "second_fix_run"):
            with self.subTest(case=case):
                key = self.ci_retry_fixture()
                if case == "base_red":
                    self.gh.base_checks = mock.Mock(return_value=[{"name": "checks", "conclusion": "FAILURE"}])
                elif case == "base_pending":
                    self.gh.base_checks = mock.Mock(return_value=[{"name": "checks", "status": "IN_PROGRESS"}])
                elif case == "second_fix_run":
                    self.led.set_kv(key, json.dumps({
                        "runs": [{"id": 10, "attempt": 1}],
                        "since": iso(NOW),
                        "done": True,
                        "fix_run": 999,
                    }))
                    self.gh.base_checks = mock.Mock(return_value=[{"name": "checks", "conclusion": "SUCCESS"}])
                item = self.led.item("x", 5)
                e = finalize.Ending(self.ctx, self.run, item, self.ctx.policy("x"), {}, "cline",
                    "BLOCKED", "CI-RETRY fd flake", self.run["stop_reason"], "BLOCKED")
                with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                        mock.patch.object(runner, "git", side_effect=[self.gh.head, ""]):
                    self.assertIsNone(finalize._prepare_ci_retry(e))
                self.led.set_kv(key, None)

    def test_ci_retry_fence_after_evidence_prevents_refund(self):
        key = self.ci_retry_fixture()
        def snapshot(*args, **kwargs):
            self.led.claim("x", 5, "session:human", "interactive", 30)
            return None
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "git", side_effect=[self.gh.head, ""]), \
                mock.patch.object(runner, "snapshot", side_effect=snapshot), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)
        self.assertIsNone(self.led.get_kv(key))
        self.assertEqual(self.led.item("x", 5)["attempts"], 1)

    def test_missing_resume_is_uncharged_fenced_and_replay_safe(self):
        self.run.update(role="fix", platform="claude")
        self.led.update_run(self.run_id, role="fix", platform="claude")
        self.led.upsert_item("x", 5, pr=88, attempts=2, esc_fails=1)
        self.led.set_kv(f"resume-run:{self.run_id}", json.dumps({"source": 99, "cycle": "cycle"}))
        self.led.set_kv("cycle:resume", "reserved")
        usage = {"type": "rate_limit_event", "rate_limit_info": {
            "unifiedWindows": {"five_hour": {"utilization": 0.45, "resetsAt": 1789200000}}}}
        Path(self.log).write_text(json.dumps(usage) + "\n" + json.dumps(
            {"type": "error", "message": "Session saved-123 not found"}))
        Path(self.run["status_path"]).write_text("1")
        with mock.patch.object(self.ctx, "ping"):
            snap, _ = self.finalize()
            snap.assert_not_called()
            self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"], item["esc_fails"]), ("verifying", 2, 1))
        self.assertEqual(self.led.run(self.run_id)["stop_reason"], "resume_rejected")
        self.assertEqual(self.led.lease("x", 5)["holder"], "conductor")
        usage = self.led.q1("SELECT used_pct FROM usage WHERE platform='claude' AND window='5h'")
        self.assertEqual(usage["used_pct"], 45.0)

    def test_rejected_build_resume_is_uncharged_and_returns_to_ready(self):
        self.run.update(role="build", platform="claude")
        self.led.update_run(self.run_id, role="build", platform="claude")
        self.led.upsert_item("x", 5, attempts=2, esc_fails=1)
        self.led.set_kv(f"resume-run:{self.run_id}", json.dumps(
            {"source": 99, "cycle": "quota-resume:x#5:99"}))
        Path(self.log).write_text(json.dumps(
            {"type": "error", "message": "Session saved-123 not found"}))
        Path(self.run["status_path"]).write_text("1")
        with mock.patch.object(self.ctx, "ping"):
            snap, _ = self.finalize()
            snap.assert_not_called()
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"], item["esc_fails"]), ("ready", 2, 1))
        self.assertEqual(self.led.run(self.run_id)["stop_reason"], "resume_rejected")

    def test_generic_resumed_agent_failure_retains_normal_attempt_charge(self):
        self.run.update(role="fix", platform="claude")
        self.led.update_run(self.run_id, role="fix", platform="claude")
        self.led.set_kv(f"resume-run:{self.run_id}", '{"cycle":"cycle"}')
        Path(self.log).write_text("Error: test assertion failed\n")
        Path(self.run["status_path"]).write_text("1")
        with mock.patch.object(self.ctx, "ping"), \
                mock.patch.object(finalize, "_try_verify_fallback", return_value=False):
            snap, _ = self.finalize()
        snap.assert_called_once()
        self.assertEqual(self.led.item("x", 5)["attempts"], 1)
        self.assertNotEqual(self.led.run(self.run_id)["stop_reason"], "resume_rejected")

    def test_stale_missing_resume_preserves_owner(self):
        self.run.update(role="fix", platform="claude")
        self.led.update_run(self.run_id, role="fix", platform="claude")
        self.led.set_kv(f"resume-run:{self.run_id}", '{"cycle":"cycle"}')
        Path(self.log).write_text("Error: session expired\n")
        Path(self.run["status_path"]).write_text("1")
        self.led.claim("x", 5, "owner", "interactive", 60)
        self.led.set_state("x", 5, "parked")
        self.finalize()
        self.assertEqual(self.led.item("x", 5)["state"], "parked")
        self.assertEqual(self.led.lease("x", 5)["holder"], "owner")

    def test_completed_build_keeps_session_identity(self):
        self.check_completed_session_identity('build')

    def test_completed_fix_keeps_session_identity(self):
        self.check_completed_session_identity('fix')

    def test_meaningful_fix_records_facts_and_finalize_replay_preserves_them(self):
        self.run.update(role="fix", platform="claude", model="claude-sonnet-5",
                        started_at=iso(NOW - timedelta(minutes=2)))
        self.led.update_run(self.run_id, role="fix", platform="claude", model="claude-sonnet-5",
                            started_at=self.run["started_at"])
        self.led.con.execute("UPDATE leases SET platform='claude' WHERE project='x' AND number=5")
        self.led.upsert_item("x", 5, attempts=2)
        self.led.set_kv(f"ci-fix:{self.run_id}", '{"pr":88}')
        events = (
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "id": "one"},
                {"type": "tool_use", "name": "Bash", "id": "two"}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "one", "is_error": True}]}},
            {"type": "result", "subtype": "success",
             "result": "## Manual steps for the owner\nNone\nSTATUS: DONE changed arbitrary text"},
        )
        Path(self.log).write_text("".join(json.dumps(event) + "\n" for event in events))
        self.finalize()
        rows = self.led.run_notes("x", 5)
        self.assertEqual(len(rows), 1)
        note = rows[0]["note"]
        for text in ("role=fix", "platform=claude", "model=claude-sonnet-5",
                     "duration=2.00 min", "outcome=DONE", "STATUS: DONE",
                     "attempt=2/3", "commits pushed=1", "fix trigger=red CI",
                     "Claude tools: Bash x2 (1 failed)"):
            self.assertIn(text, note)
        self.assertNotIn("changed arbitrary text", note)
        self.finalize()
        self.assertEqual(self.led.run_notes("x", 5)[0]["note"], note)

    def test_review_pass_records_note_without_snapshot(self):
        self.run.update(role="review", started_at=iso(NOW - timedelta(minutes=2)))
        self.led.update_run(self.run_id, role="review",
                            started_at=self.run["started_at"])
        self.led.upsert_item("x", 5, pr=88, attempts=1)
        Path(self.log).write_text("STATUS: REVIEW-PASS {}\n")
        with mock.patch.object(finalize, "_prepare_review", return_value=(True, [])), \
                mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)
        note = self.led.run_notes("x", 5)[0]["note"]
        self.assertIn("role=review", note)
        self.assertIn("outcome=REVIEW-PASS", note)
        self.assertIn("attempt=1/3", note)
        self.assertNotIn("commits pushed", note)

    def test_fix_note_records_review_findings_trigger_without_ci_attribution(self):
        self.run.update(role="fix", started_at=iso(NOW - timedelta(minutes=2)))
        self.led.update_run(self.run_id, role="fix", started_at=self.run["started_at"])
        Path(self.log).write_text("## Manual steps for the owner\nNone\nSTATUS: DONE fixed review finding\n")
        self.finalize()
        self.assertIn("fix trigger=review findings", self.led.run_notes("x", 5)[0]["note"])

    def test_run_note_requires_minimum_duration_status_and_pushed_snapshot(self):
        self.led.update_run(self.run_id, started_at=iso(NOW - timedelta(seconds=59)))
        self.run["started_at"] = iso(NOW - timedelta(seconds=59))
        Path(self.log).write_text("## Manual steps for the owner\nNone\nSTATUS: DONE finished\n")
        self.finalize()
        self.assertEqual(self.led.run_notes("x", 5), [])

        self.run.update(id=self.run_id, started_at=iso(NOW - timedelta(minutes=2)))
        self.led.update_run(self.run_id, started_at=self.run["started_at"])
        Path(self.log).write_text("no status line\n")
        self.finalize()
        self.assertEqual(self.led.run_notes("x", 5), [])

    def test_run_note_requires_a_pushed_snapshot(self):
        self.run["started_at"] = iso(NOW - timedelta(minutes=2))
        self.led.update_run(self.run_id, started_at=self.run["started_at"])
        Path(self.log).write_text("## Manual steps for the owner\nNone\nSTATUS: DONE finished\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)
        self.assertEqual(self.led.run_notes("x", 5), [])

    def check_completed_session_identity(self, role):
        self.run.update(role=role, platform='claude')
        self.led.update_run(self.run_id, role=role, platform='claude', status='running')
        Path(self.log).write_text(json.dumps({
            'type': 'result', 'subtype': 'success',
            'session_id': 'session-123', 'result': '## Manual steps for the owner\nNone\nSTATUS: DONE implemented'}) + '\n')
        with mock.patch.object(self.ctx, 'ping'):
            self.finalize()
        row = self.led.run(self.run_id)
        self.assertEqual((row['status'], row['session_id']), ('ended', 'session-123'))
        Path(self.log).write_text('## Manual steps for the owner\nNone\nSTATUS: DONE implemented\n')
        with mock.patch.object(self.ctx, 'ping'):
            self.finalize()
        self.assertEqual(self.led.run(self.run_id)['session_id'], 'session-123')


    def test_session_identity_dry_run_does_not_write(self):
        self.run['platform'] = 'codex'
        self.ctx.dry_run = True
        Path(self.log).write_text(json.dumps({'type': 'thread.started', 'thread_id': 'new'}))
        for existing in (None, 'saved'):
            self.led.update_run(self.run_id, session_id=existing)
            before = list(self.led.con.iterdump())
            self.finalize()
            self.assertEqual(list(self.led.con.iterdump()), before)

    def test_terminal_run_failure_comments_and_backfill_are_idempotent(self):
        for role, reason, code, kind in (
                ("sort", None, 1, "crashed"),
                ("build", "hung", 1, "hung"),
                ("build", "timeout", 1, "timeout"),
                ("build", None, 0, "silent")):
            with self.subTest(role=role, kind=kind):
                self.gh.comments.clear()
                self.led.upsert_item("x", 5, state="working", attempts=2)
                run_id = self.led.create_run(project="x", number=5, role=role,
                                            platform="cline-free", epoch=1,
                                            log_path=self.log, model="test-model")
                self.run.update(id=run_id, role=role, stop_reason=reason, model="test-model")
                with open(self.log, "w") as stream:
                    stream.write("\n".join(f"error line {i}" for i in range(40)))
                    stream.write("\nGH_TOKEN=hidden-value\n")
                with mock.patch.object(runner, "exit_code", return_value=code), \
                        mock.patch.object(finalize, "_try_verify_fallback", return_value=False), \
                        mock.patch.object(finalize, "_try_cline_nudge", return_value=False):
                    self.finalize()
                diagnostic = [c for c in self.gh.comments if "mahler:failed" in c]
                self.assertEqual(len(diagnostic), 1)
                body = diagnostic[0]
                for text in (f"class={kind}", "cline-free / test-model", "attempt 3 of 3",
                             "error line 39", "<redacted>"):
                    self.assertIn(text, body)
                self.assertNotIn("hidden-value", body)
                self.assertNotIn("> error line 0\n", body)
                self.assertIn("mahler/5-x" if role == "sort" else "mahler/snapshot/5-run7", body)
                with mock.patch.object(self.ctx, "gh", return_value=self.gh):
                    failures.backfill(self.ctx, [{"name": "x"}])
                    failures.backfill(self.ctx, [{"name": "x"}])
                self.assertEqual(len([c for c in self.gh.comments if "mahler:failed" in c]), 1)

    def test_verify_failure_records_actual_output(self):
        self.led.upsert_item("x", 5, attempts=2)
        repo = os.path.join(self.tmp, "repo")
        head = init_repo(repo)
        self.cfg["projects"]["x"].update(
            path=repo, worktree_root=self.tmp,
            verify="printf 'verification assertion failed'; exit 1")
        with open(self.log, "w") as stream:
            stream.write("agent stopped")
        with mock.patch.object(runner, "commits_ahead", return_value=1), \
                mock.patch.object(runner, "exit_code", return_value=1):
            self.addCleanup(finalize.cancel_fallback_verify, self.ctx, self.run)
            self.finalize(head_sha=head)
            deadline = time.monotonic() + 20
            while self.led.get_kv(f"fallback_verify:{self.run['id']}") and time.monotonic() < deadline:
                time.sleep(.02)
                self.finalize(head_sha=head)
        body = self.gh.comments[-1]
        self.assertIn("class=verify_failed", body)
        self.assertIn("verification assertion failed", body)

    def test_backfill_missing_history_and_delivery_retry(self):
        self.led.upsert_item("other", 9, state="failed", attempts=3)
        self.cfg["projects"]["other"] = {"path": self.tmp, "repo": "x/other"}
        projects = [{"name": "x"}, {"name": "other"}]
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            with mock.patch.object(self.gh, "comment", side_effect=gh_module.GHError("offline")):
                failures.backfill(self.ctx, projects)
            failures.backfill(self.ctx, projects)
            failures.backfill(self.ctx, projects)
        self.assertEqual(len(self.gh.comments), 1)
        self.assertIn("reason not recorded", self.gh.comments[0])
        self.assertIn("none recorded", self.gh.comments[0])

    def test_ambiguous_delivery_reconciles_marker_before_retry(self):
        self.led.upsert_item("x", 5, state="failed", attempts=3)

        def accepted_then_errored(number, body):
            self.gh.comments.append(body)
            raise gh_module.GHError("connection dropped after response")

        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            with mock.patch.object(self.gh, "comment", side_effect=accepted_then_errored):
                failures.report(self.ctx, "x", 5, "hung", run=self.run)
            failures.report(self.ctx, "x", 5, "hung", run=self.run)

        self.assertEqual(len(self.gh.comments), 1)
        self.assertEqual(self.led.q1(
            "SELECT value FROM kv WHERE key LIKE 'failed_comment:x#5:%'")["value"], "sent")

    def test_pending_delivery_survives_owner_retry(self):
        self.led.upsert_item("x", 5, state="failed", attempts=3)
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            with mock.patch.object(self.gh, "comment", side_effect=gh_module.GHError("offline")):
                failures.report(self.ctx, "x", 5, "hung", run=self.run)
            sync.resume_item(self.led, "x", 5)
            failures.backfill(self.ctx, [{"name": "x"}])
            failures.backfill(self.ctx, [{"name": "x"}])

        self.assertEqual(self.led.item("x", 5)["state"], "ready")
        self.assertEqual(len(self.gh.comments), 1)
        self.assertIn("attempt 3 of 3", self.gh.comments[0])
        self.assertEqual(self.led.q1(
            "SELECT value FROM kv WHERE key LIKE 'failed_comment:x#5:%'")["value"], "sent")

    def test_backfill_surviving_run_and_dry_run(self):
        with open(self.log, "w") as stream:
            stream.write("CLI rejected its model")
        self.led.update_run(self.run_id, log_path=self.log, model="historical-model",
                            outcome="exit 1", stop_reason="hung")
        self.led.set_state("x", 5, "failed", "3 failed attempts — last: exit 1", attempts=3)
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            self.ctx.dry_run = True
            failures.backfill(self.ctx, [{"name": "x"}])
            self.assertEqual(self.gh.comments, [])
            self.ctx.dry_run = False
            failures.backfill(self.ctx, [{"name": "x"}])
            failures.backfill(self.ctx, [{"name": "x"}])
        self.assertEqual(len(self.gh.comments), 1)
        self.assertIn("historical-model", self.gh.comments[0])
        self.assertIn("CLI rejected its model", self.gh.comments[0])

    def test_finalization_persists_raw_accounting(self):
        self.cfg["platforms"]["cline-free"]["build_model"] = "gpt-6-sol"
        self.cfg["platforms"]["cline-free"]["cost_weight"] = 99
        with open(self.log, "w") as fh:
            json.dump({"type": "run_result", "finishReason": "completed",
                       "text": "## Manual steps for the owner\nNone\nSTATUS: DONE implemented",
                       "aggregateUsage": {"inputTokens": 100, "outputTokens": 20,
                                          "cacheReadTokens": 50}}, fh)
        self.finalize()
        row = self.led.run(self.run_id)
        self.assertEqual(row["status"], "ended")
        self.assertEqual(row["model"], "gpt-6-sol")
        self.assertEqual(row["tokens_in"], 100)
        self.assertEqual(row["tokens_cached"], 50)
        self.assertEqual(row["tokens_out"], 20)
        self.assertEqual(row["tokens_reasoning"], 0)
        self.assertAlmostEqual(row["cost_usd"], .0005)
        self.assertEqual(row["cost_source"], "priced")

    def test_finalization_persists_requests_idempotently(self):
        import shutil
        shutil.copy(Path(__file__).parent / "fixtures" / "cline.log", self.log)
        with open(self.log, "a") as fh:
            fh.write('\n{"type":"error","error":{"statusCode":429,"message":"Too many requests"}}\n')
        self.finalize()
        row = self.led.run(self.run_id)
        self.assertEqual((row["requests"], row["request_coverage"]), (2, "complete"))
        self.assertEqual((row["rate_limited"], row["limit_hit"]), (1, 1))
        self.assertEqual(json.loads(row["request_buckets"]), {"unknown": {"unknown": 2}})
        self.led.update_run(self.run_id, status="running")
        self.finalize()
        self.assertEqual(self.led.run(self.run_id)["requests"], 2)

    def test_lesson_report_binds_to_launch_inventory_and_is_idempotent(self):
        self.cfg["platforms"]["cline-free"]["account"] = "work"
        self.led.record_lesson_exposure("x", "work", self.run_id,
                                        [{"name": "lesson-a", "hash": "h"}])
        Path(self.log).write_text("LESSONS: lesson-a, lesson-zzz\n## Manual steps for the owner\nNone\nSTATUS: DONE ok\n")
        self.finalize()
        self.finalize()
        self.assertEqual(self.led.lesson_usage_stats("x", "work"),
                         {"lesson-a": {"count": 1, "last_used": iso(NOW)}})
        self.assertEqual(self.led.lesson_usage_stats("y", "work"), {})
        self.assertEqual(self.led.lesson_usage_stats("x", "personal"), {})
        self.assertEqual(self.led.lesson_usage_stats("x", "cline-free"), {})

    def test_launch_records_lessons_under_platform_account(self):
        for account in ("work", None):
            with self.subTest(account=account):
                self.cfg["platforms"]["cline-free"]["account"] = account
                number = 6 if account else 7
                self.led.upsert_item("x", number, state="ready")
                prep = {"lessons": {"safe": [{"name": "lesson-a", "hash": "h"}]}}
                with mock.patch.object(runner, "prepare", return_value=prep), \
                        mock.patch.object(prompt, "build", return_value="prompt"), \
                        mock.patch.object(runner, "launch", return_value={"branch": "test"}), \
                        mock.patch.object(self.ctx, "gh", return_value=self.gh):
                    self.assertTrue(tick.start(self.ctx, "x", self.led.item("x", number),
                                               "build", "cline-free"))
                self.assertEqual(
                    self.led.lesson_usage_stats("x", account or "personal", kind="exposed"),
                    {"lesson-a": {"count": 1, "last_used": iso(NOW)}})
                self.assertEqual(self.led.lesson_usage_stats("y", account or "personal",
                                                            kind="exposed"), {})
        self.assertEqual(self.led.lesson_usage_stats("x", "cline-free", kind="exposed"), {})

    def finalize(self, **snapshot):
        saved = {"ref": "mahler/snapshot/5-run7", "sha": "abc123", "ahead": 1, "stat": None,
                 **snapshot}
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=saved) as snap, \
                mock.patch.object(runner, "remove_worktree") as rm:
            finalize.finalize(self.ctx, self.run)
        return snap, rm

    def finalize_closed(self, reason, status="STATUS: MERGED\n", **fields):
        """End the live run on an issue closed for `reason`; #6 depends on it."""
        self.gh.state, self.gh.close_reason = "CLOSED", reason
        self.cfg["projects"]["x"]["enabled"] = True
        self.led.upsert_item("x", 5, title="The work", **fields)
        self.led.upsert_item("x", 6, state="ready", depends="[5]",
                             sorted_at=iso(NOW - timedelta(days=1)))
        Path(self.log).write_text(status)
        with mock.patch.object(self.ctx, "ping") as ping:
            snap, _ = self.finalize()
        self.ctx.holds = []
        free = [it["number"] for _p, _role, it in tick._candidates(
            self.ctx, config.enabled_projects(self.cfg))]
        return snap, free, [c.args[0] for c in ping.call_args_list]

    def test_live_run_on_an_unbuilt_close_keeps_dependents_held(self):
        for reason, words in (("not_planned", "not planned"), ("duplicate", "duplicate")):
            with self.subTest(reason=reason):
                self.setUp()
                snap, free, pings = self.finalize_closed(reason)
                self.assertEqual(self.led.item("x", 5)["state"], "done")
                self.assertEqual(self.led.get_kv("closed_reason:x:5"), reason)
                self.assertEqual(free, [])
                self.assertIn({"kind": "deps", "project": "x", "number": 6, "on": [5]},
                              self.ctx.holds)
                self.assertEqual(pings, [])                    # never "Shipped"
                event = self.led.q("SELECT detail FROM events WHERE kind='state' AND number=5 "
                                   "ORDER BY id DESC LIMIT 1")[0]["detail"]
                self.assertIn(f"closed on GitHub as {words}", event)
                snap.assert_not_called()

    def test_live_run_on_a_completed_close_releases_dependents(self):
        _, free, pings = self.finalize_closed("completed")
        self.assertEqual(self.led.item("x", 5)["state"], "done")
        self.assertFalse(self.led.get_kv("closed_reason:x:5"))
        self.assertEqual(free, [6])
        self.assertEqual(pings, ["Shipped — x #5"])

    def test_live_run_on_an_unbuilt_close_reports_its_open_pr_once(self):
        self.gh.linked_prs = [{"number": 13, "state": "OPEN"}]
        _, free, pings = self.finalize_closed("not_planned", pr=12)
        self.assertEqual(free, [])
        self.assertEqual(pings, ["x #5 closed, but PR #12, PR #13 still open"])
        event, = self.led.q("SELECT detail FROM events WHERE kind='closed_open_pr'")
        self.assertEqual(json.loads(event["detail"]), {"reason": "not_planned", "prs": [12, 13]})

    def test_live_run_treats_an_unread_close_reason_as_an_unread_close(self):
        self.led.set_kv("etag:x", "current")
        with mock.patch.object(self.gh, "issue_close_reason", side_effect=gh_module.GHError("offline")):
            snap, free, _ = self.finalize_closed("not_planned", "STATUS: DONE built\n")
        self.assertNotEqual(self.led.item("x", 5)["state"], "done")
        self.assertNotIn(6, free)
        self.assertEqual(self.led.get_kv("etag:x"), "")        # sync polls in full and settles it
        snap.assert_called_once()                              # the work is kept meanwhile

    def test_zero_turn_template_output_retries_without_charging_attempts(self):
        self.run["platform"] = "claude"
        self.led.update_run(self.run_id, platform="claude")
        self.led.upsert_item("x", 5, attempts=2)
        text = ("STATUS: NEEDS-YOU [<category>] <the question, on one line> "
                "[OPTIONS: <choice> | <choice>]\nSTATUS: YIELDED <handoff summary>")
        Path(self.log).write_text(json.dumps({
            "type": "result", "subtype": "success", "num_turns": 0, "result": text}) + "\n")
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"]), ("ready", 2))
        self.assertEqual(self.led.run(self.run_id)["stop_reason"], "zero_turns")
        ping.assert_not_called()

    def test_zero_turn_review_does_not_count_as_inconclusive(self):
        self.run.update(platform="claude", role="review")
        self.led.update_run(self.run_id, platform="claude", role="review")
        self.led.upsert_item("x", 5, pr=88, attempts=2)
        key = "reviewinconclusive:x#5:" + self.gh.head
        previous = [{"run_id": i, "platform": "kilo"} for i in range(10, 13)]
        self.led.set_kv(key, json.dumps(previous))
        self.led.set_kv("review:x#5", json.dumps({
            "run_id": self.run_id, "pr": 88, "sha": self.gh.head}))
        Path(self.log).write_text(json.dumps({
            "type": "result", "subtype": "success", "num_turns": 0,
            "result": "STATUS: NEEDS-YOU [<category>] <the question>"}))
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"]), ("verifying", 2))
        self.assertEqual(self.led.run(self.run_id)["stop_reason"], "zero_turns")
        self.assertEqual(json.loads(self.led.get_kv(key)), previous)
        ping.assert_not_called()

    def test_run_gh_auth_retries_without_owner_or_attempt_charge(self):
        incident = ("STATUS: NEEDS-YOU [credentials] gh CLI has invalid GH_TOKEN; "
                    "cannot push issue edit or labels. Run: "
                    "`gh auth login -h github.com` then `gh issue edit 178 …`")
        for role, sorted_, pr, text in (
            ("sort", False, None, incident),
            ("sort", True, None, incident),
            ("build", True, None, incident),
            ("fix", True, 88, incident),
            ("build", True, None, "gh auth status failed: token expired"),
            ("fix", True, 88, "The token in GH_TOKEN is invalid."),
            ("sort", False, None, "gh CLI has invalid credentials"),
        ):
            with self.subTest(role=role, sorted=sorted_, text=text):
                self.setUp()
                self.run["role"] = role
                self.led.update_run(self.run_id, role=role)
                self.led.upsert_item("x", 5, sorted_at=iso(NOW) if sorted_ else None,
                                     pr=pr, attempts=1)
                self.led.set_kv("decide-yourself:x#5", "old question")
                Path(self.log).write_text(text + "\n")
                Path(self.run["status_path"]).write_text("1")
                with mock.patch.object(self.ctx, "ping") as ping:
                    self.finalize()
                item = self.led.item("x", 5)
                self.assertEqual(item["state"], "verifying" if pr else
                                 "ready" if sorted_ else "inbox")
                self.assertEqual(item["attempts"], 1)
                self.assertIsNone(self.led.get_kv("decide-yourself:x#5"))
                ping.assert_not_called()

    def test_sort_owner_credentials_and_other_repository_access_still_park(self):
        for question in ("Which production API credentials should I use?",
                         "Provide GitHub read access to another user's private repository"):
            with self.subTest(question=question):
                self.setUp()
                self.run["role"] = "sort"
                Path(self.log).write_text("STATUS: NEEDS-YOU [credentials] " + question)
                with mock.patch.object(self.ctx, "ping") as ping:
                    self.finalize()
                self.assertEqual(self.led.item("x", 5)["state"], "needs_you")
                self.assertEqual(self.led.item("x", 5)["question"], question)
                ping.assert_called_once()

    def test_needs_you_backfill_is_idempotent_and_contains_options(self):
        self.led.set_state("x", 5, "needs_you", "owner decision",
                           question="Which production API credentials should I use?",
                           options=json.dumps(["staging", "production"]))
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            finalize.ensure_needs_you_comments(self.ctx, [{"name": "x"}])
            finalize.ensure_needs_you_comments(self.ctx, [{"name": "x"}])
        self.assertEqual(len(self.gh.comments), 1)
        body = self.gh.comments[0]
        self.assertTrue(body.startswith("<!-- mahler:agent -->"))
        self.assertIn(f"<!-- mahler:needs-you run={self.run_id} -->", body)
        for text in ("Which production API credentials should I use?", "staging", "production"):
            self.assertIn(text, body)

    def test_needs_you_backfill_isolates_project_errors(self):
        self.led.upsert_item("y", 6, state="needs_you", question="Retry now or park?")
        self.led.set_state("x", 5, "needs_you", "question", question="Choose?")
        def gh(project):
            if project == "x":
                raise gh_module.GHError("unavailable")
            return self.gh
        with mock.patch.object(self.ctx, "gh", side_effect=gh):
            finalize.ensure_needs_you_comments(self.ctx, [{"name": "x"}, {"name": "y"}])
        self.assertEqual(len(self.gh.comments), 1)
        self.assertIn("Retry now or park?", self.gh.comments[0])

    def test_github_write_only_question_ships_saved_work_without_ping(self):
        for question in (
            "Please grant the run's GitHub identity write access",
            "[credentials] Please provide GitHub push access",
            "[credentials] Restore authorized GitHub CLI access for this run so I can record parent evidence and create the linked P1 follow-up",
            "[credentials] Provide a push path",
            "[credentials] Grant GitHub issue-edit access so I can edit the parent issue",
            "[credentials] Please enable GitHub comment access so I can post parent evidence",
            "[credentials] Grant GitHub write access so I can push the branch",
        ):
            with self.subTest(question=question):
                self.setUp()
                Path(self.log).write_text("STATUS: NEEDS-YOU " + question + "\n")
                with mock.patch.object(self.ctx, "ping") as ping:
                    self.finalize()
                self.assertEqual(self.led.item("x", 5)["state"], "verifying")
                ping.assert_not_called()
                self.assertIsNone(self.led.get_kv("decide-yourself:x#5"))

    def test_github_write_question_without_saved_work_retries(self):
        Path(self.log).write_text("STATUS: NEEDS-YOU [credentials] Grant GitHub write access\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(self.ctx, "ping") as ping:
            finalize.finalize(self.ctx, self.run)
        self.assertEqual(self.led.item("x", 5)["state"], "ready")
        ping.assert_not_called()

    def test_pr_body_write_questions_retry_with_guidance(self):
        for role, question, saved, branch, expected in (
            ("build", "[credentials] gh pr edit returned HTTP 403: the repo owner must add it via GitHub", None, None, "ready"),
            ("build", "[credentials] the repo owner must add it via GitHub", None, None, "ready"),
            ("fix", "[credentials] the repo owner must add it via GitHub", None, None, "verifying"),
            ("build", "[product] Accept PR #228 as-is or update its body?", None, "saved", "verifying"),
            ("fix", "[product] Accept PR #228 as-is or update its body?", None, None, "verifying"),
            ("fix", "gh pr edit returned 403 Resource not accessible by integration", None, None, "verifying"),
            ("fix", "[credentials] PR body edit failed with HTTP 403", None, None, "verifying"),
            ("build", "[product] The repo owner must add the PR body section via GitHub", None, None, "ready"),
        ):
            with self.subTest(role=role, question=question):
                self.setUp()
                self.run["role"] = role
                self.led.update_run(self.run_id, role=role)
                self.led.upsert_item("x", 5, branch=branch, pr=88 if role == "fix" else None)
                Path(self.log).write_text("STATUS: NEEDS-YOU " + question + "\n")
                with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                        mock.patch.object(runner, "snapshot", return_value=saved), \
                        mock.patch.object(runner, "remove_worktree"), \
                        mock.patch.object(self.ctx, "ping") as ping:
                    finalize.finalize(self.ctx, self.run)
                self.assertEqual(self.led.item("x", 5)["state"], expected)
                guidance = json.loads(self.led.get_kv("decide-yourself:x#5"))
                self.assertIn("PR", guidance["question"])
                ping.assert_not_called()

    def test_pr_body_options_retry_with_guidance(self):
        saved = {"ref": "mahler/snapshot/5-run7", "sha": "abc123", "ahead": 1, "stat": None}
        for suffix in ("[OPTIONS: Accept as-is | Update body]",
                       "OPTIONS: Accept as-is | Update body",
                       "[options: Accept as-is | Update body]",
                       "options: Accept as-is | Update body"):
            for role, snapshot, branch in (("build", saved, None),
                                           ("build", None, "saved"),
                                           ("fix", saved, None),
                                           ("fix", None, None)):
                with self.subTest(suffix=suffix, role=role, saved=bool(snapshot), branch=branch):
                    self.setUp()
                    self.run["role"] = role
                    self.led.update_run(self.run_id, role=role)
                    self.led.upsert_item("x", 5, branch=branch, pr=88 if role == "fix" else None)
                    Path(self.log).write_text(
                        "STATUS: NEEDS-YOU [product] Accept PR #228 as-is or update its body? "
                        + suffix + "\n")
                    with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                            mock.patch.object(runner, "snapshot", return_value=snapshot), \
                            mock.patch.object(runner, "remove_worktree"), \
                            mock.patch.object(self.ctx, "ping") as ping:
                        finalize.finalize(self.ctx, self.run)
                    self.assertEqual(self.led.item("x", 5)["state"], "verifying")
                    guidance = json.loads(self.led.get_kv("decide-yourself:x#5"))
                    self.assertIn("MAHLER_PR_BODY_FILE", guidance["question"])
                    self.assertIn("evidence", guidance["question"])
                    ping.assert_not_called()

    def test_pr_body_question_with_real_owner_decision_still_parks(self):
        for suffix in ("", " [OPTIONS: Accept as-is | Update body]"):
            with self.subTest(suffix=suffix):
                self.setUp()
                question = ("[product] Accept PR #228 as-is or update its body "
                            "and delete production data?" + suffix)
                Path(self.log).write_text("STATUS: NEEDS-YOU " + question + "\n")
                with mock.patch.object(self.ctx, "ping") as ping:
                    self.finalize()
                self.assertEqual(self.led.item("x", 5)["state"], "needs_you")
                ping.assert_called_once()

    def test_mixed_github_access_owner_decision_is_not_absorbed(self):
        for question in (
            "Grant GitHub write access and approve deleting production data",
            "Grant GitHub write access; should we buy the enterprise plan?",
            "Provide GitHub read access to another user's private repository",
            "Grant GitHub write access OPTIONS: grant access | delete customer data",
            "Which production API credentials should I use?",
        ):
            with self.subTest(question=question):
                self.setUp()
                Path(self.log).write_text("STATUS: NEEDS-YOU [credentials] " + question + "\n")
                with mock.patch.object(self.ctx, "ping") as ping:
                    self.finalize()
                self.assertEqual(self.led.item("x", 5)["state"], "needs_you")
                self.assertTrue(any(c.kwargs.get("priority") == "high" for c in ping.call_args_list))

    def test_history_captures_files_before_worktree_cleanup(self):
        from mahler import history
        Path(self.log).write_text("## Manual steps for the owner\nNone\nSTATUS: DONE implemented\n")
        saved = {"ref": "snapshot", "sha": "abc123", "ahead": 1, "stat": None}
        def removed(*args):
            row = self.led.q1("SELECT body FROM run_history WHERE run_id=?",
                              (self.run["id"],))
            self.assertIsNotNone(row)
            self.assertIn("actual.py", row["body"])
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=saved), \
                mock.patch.object(history, "_changed_files", return_value="actual.py") as files, \
                mock.patch.object(runner, "remove_worktree", side_effect=removed) as cleanup:
            finalize.finalize(self.ctx, self.run)
        cleanup.assert_called_once()
        self.assertEqual(files.call_args.args[1], "origin/main")

    def no_work_done(self, base="base-sha", explanation="already implemented",
                     saved=None, snapshot_error=None, probe_error=None, ping_error=None):
        with open(self.log, "w") as stream:
            stream.write("## Manual steps for the owner\nNone\nSTATUS: DONE " + explanation + "\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping", side_effect=ping_error) as ping, \
                mock.patch.object(runner, "snapshot", return_value=saved,
                                  side_effect=snapshot_error), \
                mock.patch.object(runner, "no_work_base", return_value=base,
                                  side_effect=probe_error) as probe, \
                mock.patch.object(runner, "remove_worktree") as remove:
            finalize.finalize(self.ctx, self.run)
        return ping, probe, remove

    def next_no_work_run(self, role="build"):
        # A new build follows rejection (or an explicit operator retry), not a
        # pending independent review. Release that conductor lease in this fixture.
        self.led.release("x", 5, holder="conductor")
        run_id = self.led.create_run(project="x", number=5, role=role,
                                     platform="cline-free", epoch=1, status="running")
        epoch, _ = self.led.claim("x", 5, f"run:{run_id}", "auto", 10,
                                  platform="cline-free", run_id=run_id)
        self.assertIsNotNone(epoch)
        epoch = epoch["epoch"]
        self.led.update_run(run_id, epoch=epoch)
        self.run.update(id=run_id, epoch=epoch, role=role)
        self.led.set_state("x", 5, "working", "test run")

    def wrong_status(self, text="STATUS: READY\n", saved=None, base="base-sha"):
        Path(self.log).write_text(text)
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=saved), \
                mock.patch.object(runner, "no_work_base", return_value=base), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)

    def test_wrong_status_parent_evidence_requires_independent_review(self):
        self.led.upsert_item("x", 5, issue_body="<!-- mahler:parent-verify:9:abc -->")
        self.wrong_status(
            "PARENT-EVIDENCE:\n- met | First | PR #10 merged\n"
            "- met | Second | commit abc\n- met | Third | test passed\n"
            "END-PARENT-EVIDENCE\n## Manual steps for the owner\nNone\nSTATUS: READY\n")
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "verifying")
        self.assertEqual((item["attempts"], item["esc_fails"], item["esc_tier"]), (0, 0, 0))
        record = no_change.read(self.led, "x", 5)
        self.assertEqual((record["phase"], record["base_sha"]), ("waiting", "base-sha"))
        evidence = json.loads(self.led.get_kv(sync.evidence_key("x", 5, self.run_id)))
        self.assertEqual(len(evidence["entries"]), 3)
        self.assertTrue(evidence["claim_review_required"])

    def test_wrong_status_with_commits_uses_verify_fallback(self):
        saved = {"ref": "mahler/snapshot/5-run7", "head_sha": "a" * 40, "sha": "aaaaaaa",
                 "ahead": 1, "stat": None}
        with mock.patch.object(finalize, "_try_verify_fallback", return_value=True) as verify, \
                mock.patch.object(runner, "commits_ahead", return_value=1):
            self.wrong_status("## Manual steps for the owner\nNone\nSTATUS: READY\n", saved)
        item = self.led.item("x", 5)
        verify.assert_called_once()
        self.assertEqual(item["state"], "verifying")
        self.assertEqual((item["attempts"], item["esc_fails"], item["esc_tier"]), (0, 0, 0))
        self.assertEqual(self.led.get_kv("unconfirmed:x#5"), "1")

    def test_wrong_status_retries_are_free_bounded_and_prompted(self):
        for role in ("build", "fix"):
            with self.subTest(role=role):
                case = RunTests(methodName="runTest")
                case.setUp()
                try:
                    case.run["role"] = role
                    case.led.update_run(case.run_id, role=role)
                    if role == "fix":
                        case.led.upsert_item("x", 5, pr=88)
                        case.gh.pr_ci_toolchain_files = mock.Mock(return_value=[])
                    for verb in ("READY", "REVIEW-FAIL", "SPLIT"):
                        case.wrong_status(f"STATUS: {verb}\n")
                        item = case.led.item("x", 5)
                        self.assertEqual((item["attempts"], item["esc_fails"], item["esc_tier"]),
                                         (0, 0, 0))
                        if verb != "SPLIT":
                            self.assertEqual(item["state"], "verifying" if role == "fix" else "ready")
                            prep = {"worktree": case.run["worktree"], "branch": case.run["branch"],
                                    "replayed": False, "kept": False}
                            with mock.patch.object(case.ctx, "gh", return_value=case.gh):
                                text = prompt.build(case.ctx, "x", item, role, "cline-free", prep,
                                                    context="retry")
                            for word in (verb, "DONE", "NEEDS-YOU", "BLOCKED", "YIELDED"):
                                self.assertIn(word, text)
                            case.next_no_work_run(role)
                        else:
                            self.assertEqual(item["state"], "parked")
                finally:
                    case.doCleanups()

    def test_wrong_status_retry_counter_clears_after_clean_run(self):
        self.wrong_status()
        self.assertIsNotNone(self.led.get_kv("wrong-status:x#5"))
        self.next_no_work_run()
        self.no_work_done()
        self.assertIsNone(self.led.get_kv("wrong-status:x#5"))

    def test_incomplete_parent_evidence_retries_without_claim(self):
        self.led.upsert_item("x", 5, issue_body="<!-- mahler:parent-verify:9:abc -->")
        self.wrong_status("PARENT-EVIDENCE:\n- met | Docs | verified\nSTATUS: READY\n")
        self.assertEqual(self.led.item("x", 5)["state"], "ready")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        self.assertEqual(no_change.read(self.led, "x", 5), {})
        self.assertIsNone(self.led.get_kv(sync.evidence_key("x", 5, self.run_id)))

    def test_wrong_status_fix_refunds_launch_charge(self):
        self.run["role"] = "fix"
        self.led.update_run(self.run_id, role="fix")
        self.led.upsert_item("x", 5, pr=88, attempts=2, esc_fails=2, esc_tier=1)
        self.led.set_kv(f"fix-charge:{self.run_id}", json.dumps({
            "cycle": "red:x#5:88:abc", "before": {"attempts": 1, "esc_fails": 1, "esc_tier": 0},
            "after": {"attempts": 2, "esc_fails": 2, "esc_tier": 1}}))
        self.wrong_status()
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"], item["esc_fails"], item["esc_tier"]),
                         ("verifying", 1, 1, 0))

    def test_other_wrong_role_statuses_and_timeout_are_uncharged(self):
        for verb in ("SPLIT", "REVIEW-PASS", "REVIEW-FAIL", "DESIGNED", "PASS", "REVISE"):
            with self.subTest(verb=verb):
                case = RunTests(methodName="runTest")
                case.setUp()
                try:
                    case.run["stop_reason"] = "timeout"
                    case.wrong_status(f"STATUS: {verb}\n")
                    item = case.led.item("x", 5)
                    self.assertEqual((item["state"], item["attempts"], item["esc_fails"]),
                                     ("ready", 0, 0))
                finally:
                    case.doCleanups()

    def blocked_done(self, reason, check=None):
        with open(self.log, "w") as stream:
            stream.write("STATUS: BLOCKED " + reason + "\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping") as ping, \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)
        return ping

    def test_external_service_outage_carries_across_different_reports(self):
        now = [NOW]
        self.led.clock = lambda: now[0]
        first = ("query.wikidata.org/sparql returned HTTP 429 (retry-after: 1000, "
                 "active wdqs outage 797a132) while recording ...")
        second = ("Wikidata Query Service (query.wikidata.org/sparql) is returning "
                  "429 during an active outage (797a132) ...")
        self.blocked_done(first)
        item = self.led.item("x", 5)
        record = waits.load(self.led, "x", 5)
        self.assertEqual((item["state"], item["attempts"], item["esc_tier"]),
                         ("waiting", 0, 0))
        self.assertEqual((record["cause"], record["next_at"]),
                         ("external_service", iso(NOW + timedelta(seconds=1000))))
        now[0] += timedelta(seconds=999)
        waits.recheck(self.ctx, "x")
        self.assertEqual(self.led.item("x", 5)["state"], "waiting")
        now[0] += timedelta(seconds=1)
        waits.recheck(self.ctx, "x")
        self.assertEqual(self.led.item("x", 5)["state"], "ready")
        self.next_no_work_run()
        self.blocked_done(second)
        record = waits.load(self.led, "x", 5)
        self.assertEqual((record["since"], record["checks"], record["next_at"]),
                         (iso(NOW), 1, iso(now[0] + timedelta(minutes=30))))
        self.assertEqual((self.led.item("x", 5)["attempts"],
                          self.led.item("x", 5)["esc_tier"]), (0, 0))
        now[0] = NOW + timedelta(hours=self.ctx.policy("x")["wait_escalate_hours"])
        with mock.patch.object(self.ctx, "ping") as ping:
            waits.recheck(self.ctx, "x")
        self.assertEqual(self.led.item("x", 5)["state"], "needs_you")
        ping.assert_called_once()

    def test_external_service_fix_refunds_launch_charge(self):
        self.run["role"] = "fix"
        self.led.update_run(self.run_id, role="fix")
        self.led.upsert_item("x", 5, pr=88, attempts=2, esc_tier=1, esc_fails=1)
        self.led.set_kv("red:charged", "1")
        self.led.set_kv(f"fix-charge:{self.run_id}", json.dumps({
            "cycle": "red", "before": {"attempts": 1, "esc_tier": 1, "esc_fails": 0},
            "after": {"attempts": 2, "esc_tier": 1, "esc_fails": 1}}))
        self.blocked_done("api.example.com returned HTTP 503; retry-after: 2m")
        item = self.led.item("x", 5)
        record = waits.load(self.led, "x", 5)
        self.assertEqual((item["state"], item["attempts"], item["esc_tier"], item["esc_fails"]),
                         ("waiting", 1, 1, 0))
        self.assertEqual((record["resume"], record["next_at"]),
                         ("verifying", iso(NOW + timedelta(minutes=2))))
        self.assertIsNone(self.led.get_kv("red:charged"))

    def test_code_blocked_still_costs_attempt(self):
        self.blocked_done("the database is missing a column in our code")
        self.assertEqual((self.led.item("x", 5)["state"], self.led.item("x", 5)["attempts"]),
                         ("ready", 1))

    def test_outage_host_and_retry_after_parsing(self):
        for reason, expected in (
                ("HTTP 503 from API.Example.COM.", ("api.example.com", None)),
                ("api.example.com rate limited; retry-after: 3h", ("api.example.com", 10800)),
                ("api.example.com is down in an outage; retry-after: 999999h",
                 ("api.example.com", 21600)),
                ("api.example.com outage; retry-after: 0s", ("api.example.com", 1)),
                ("localhost returned HTTP 503", None),
                ("127.0.0.1 returned HTTP 503", None),
                ("dev.localhost returned HTTP 503", None),
                ("api.example.com test assertion failed", None)):
            with self.subTest(reason=reason):
                self.assertEqual(finalize._external_service_outage(reason), expected)

    def test_outage_carry_resets_for_new_host_and_other_outcome(self):
        self.blocked_done("api.example.com returned HTTP 503")
        self.next_no_work_run()
        self.blocked_done("other.example.com returned HTTP 503")
        self.assertEqual(waits.load(self.led, "x", 5)["checks"], 0)
        self.next_no_work_run()
        self.blocked_done("our code has a missing column")
        self.assertIsNone(self.led.get_kv("external-outage:x#5"))
        self.assertEqual(self.led.item("x", 5)["attempts"], 1)

    def test_named_ci_blocker_refunds_fix_and_records_dependency(self):
        self.run["role"] = "fix"
        self.led.update_run(self.run_id, role="fix")
        self.led.upsert_item("x", 289, state="ready")
        self.led.upsert_item("x", 5, pr=88, attempts=2, esc_tier=1, esc_fails=1)
        self.led.set_kv("red:charged", "1")
        self.led.set_kv(f"fix-charge:{self.run_id}", json.dumps({
            "cycle": "red", "before": {"attempts": 1, "esc_tier": 1, "esc_fails": 0},
            "after": {"attempts": 2, "esc_tier": 1, "esc_fails": 1}}))
        self.blocked_done("vite blocks pnpm audit across all PRs; waiting for #289")
        item = self.led.item("x", 5)
        self.assertEqual(json.loads(item["depends"]), [289])
        self.assertEqual(item["state"], "verifying")
        self.assertEqual((item["attempts"], item["esc_tier"], item["esc_fails"]), (1, 1, 0))
        self.assertIsNone(self.led.get_kv("red:charged"))
        self.assertEqual(json.loads(self.led.get_kv("ci_blocker:x"))["number"], 289)

    def test_blocker_reference_scope_and_phrases(self):
        from mahler import ci_blockers
        self.led.upsert_item("x", 289, state="ready")
        for phrase in ("waiting for", "blocked by", "blocked on", "depends on"):
            for ref in ("#289", "x#289", "x/y#289"):
                self.assertEqual(ci_blockers.references(self.led, "x", 5,
                    f"{phrase} {ref}", "x/y"), [289])
        for text in ("waiting for other#289", "waiting for #5", "waiting for #999",
                     "PR #289 failed", "waiting for other/repo#289"):
            self.assertEqual(ci_blockers.references(self.led, "x", 5, text, "x/y"), [])

    def test_named_build_dependency_without_project_hold(self):
        self.led.upsert_item("x", 289, state="ready")
        self.blocked_done("blocked on x#289")
        self.assertEqual(json.loads(self.led.item("x", 5)["depends"]), [289])
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        self.assertEqual(self.led.item("x", 5)["state"], "ready")
        self.assertIsNone(self.led.get_kv("ci_blocker:x"))

    def test_tracked_open_issue_build_waits_without_spending_attempt(self):
        self.led.upsert_item("x", 1224, state="ready")
        self.led.upsert_item("x", 5, attempts=2, depends="[42]")
        self.blocked_done("CouchTourBeta-v0.109.zip is missing (tracked in open #1224)")
        item = self.led.item("x", 5)
        self.assertEqual(json.loads(item["depends"]), [42, 1224])
        self.assertEqual(json.loads(self.led.get_kv("blocked-deps:x#5")), [1224])
        self.assertEqual((item["state"], item["attempts"]), ("ready", 2))

    def test_tracked_open_issue_fix_refunds_charge_and_waits(self):
        self.run["role"] = "fix"
        self.led.update_run(self.run_id, role="fix")
        self.led.upsert_item("x", 1224, state="ready")
        self.led.upsert_item("x", 5, pr=88, attempts=2, esc_tier=1, esc_fails=1)
        self.led.set_kv("red:charged", "1")
        self.led.set_kv(f"fix-charge:{self.run_id}", json.dumps({
            "cycle": "red", "before": {"attempts": 1, "esc_tier": 1, "esc_fails": 0},
            "after": {"attempts": 2, "esc_tier": 1, "esc_fails": 1}}))
        self.blocked_done("CouchTourBeta-v0.109.zip is missing (tracked in open #1224)")
        item = self.led.item("x", 5)
        self.assertEqual(json.loads(item["depends"]), [1224])
        self.assertEqual(json.loads(self.led.get_kv("blocked-deps:x#5")), [1224])
        self.assertEqual((item["state"], item["attempts"], item["esc_tier"], item["esc_fails"]),
                         ("verifying", 1, 1, 0))
        self.assertIsNone(self.led.get_kv("red:charged"))

    def test_closed_issue_and_pr_do_not_become_dependencies(self):
        for reason in ("tracked in open #1224", "tracked in open PR #1224"):
            with self.subTest(reason=reason):
                case = RunTests(methodName="runTest")
                case.setUp()
                try:
                    case.led.upsert_item("x", 1224, state="done" if "PR" not in reason else "ready")
                    case.blocked_done(reason)
                    item = case.led.item("x", 5)
                    self.assertEqual(json.loads(item["depends"] or "[]"), [])
                    self.assertEqual((item["state"], item["attempts"]), ("ready", 1))
                finally:
                    case.doCleanups()

    def test_blocked_stop_gate_text_parks_without_attempt_or_escalation(self):
        reason = "a beta must be cut after #609 merges"
        self.led.upsert_item("x", 5, issue_body=f"stop with `STATUS: BLOCKED {reason}`")
        self.gh.pr_view = lambda n: {"state": "OPEN", "baseRefOid": "base"}
        ping = self.blocked_done(reason)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "parked")
        self.assertEqual((item["attempts"], item["esc_tier"]), (0, 0))
        ping.assert_called_once()
        self.assertTrue(json.loads(self.led.get_kv("blocked:x#5"))["checkable"])

    def test_external_block_incident_waits_until_stated_time(self):
        self.led.release("x", 5)
        self.led.clock = lambda: datetime(2026, 12, 25, 21, 44, tzinfo=timezone.utc)
        self.next_no_work_run()
        reason = ("hono 4.13.26 is not 14 days old until "
                  "2026-12-26T13:21:24Z; rerun after that")
        self.led.upsert_item("x", 5, issue_body=reason)
        ping = self.blocked_done(reason)
        item = self.led.item("x", 5)
        record = waits.load(self.led, "x", 5)
        until = "2026-12-26T13:21:24+00:00"
        self.assertEqual((item["state"], item["attempts"], item["esc_tier"], item["esc_fails"]),
                         ("waiting", 0, 0, 0))
        self.assertEqual((record["cause"], record["resume"], record["wake"], record["next_at"]),
                         ("stated_time", "ready", {"until": until}, until))
        ping.assert_not_called()

    def test_external_block_fix_wait_refunds_charge_and_resumes_verifying(self):
        self.run["role"] = "fix"
        self.led.update_run(self.run_id, role="fix")
        reason = "wait until 2026-09-13T14:30+01:00"
        self.led.upsert_item("x", 5, issue_body=reason, pr=88,
                             attempts=2, esc_tier=1, esc_fails=1)
        self.led.set_kv("red:charged", "1")
        self.led.set_kv(f"fix-charge:{self.run_id}", json.dumps({
            "cycle": "red", "before": {"attempts": 1, "esc_tier": 1, "esc_fails": 0},
            "after": {"attempts": 2, "esc_tier": 1, "esc_fails": 1}}))
        ping = self.blocked_done(reason)
        item = self.led.item("x", 5)
        record = waits.load(self.led, "x", 5)
        self.assertEqual((item["state"], item["attempts"], item["esc_tier"], item["esc_fails"]),
                         ("waiting", 1, 1, 0))
        self.assertEqual((record["resume"], record["wake"]["until"], record["next_at"]),
                         ("verifying", "2026-09-13T13:30:00+00:00",
                          "2026-09-13T13:30:00+00:00"))
        self.assertIsNone(self.led.get_kv("red:charged"))
        ping.assert_not_called()

    def test_external_block_uses_latest_valid_zoned_time(self):
        reason = ("wait until 2026-09-13 12:00Z or 2026-09-14T13:30:12.5+0100 "
                  "and invalid 2026-99-99T12:00Z")
        self.led.upsert_item("x", 5, issue_body=reason)
        ping = self.blocked_done(reason)
        self.assertEqual(waits.load(self.led, "x", 5)["wake"]["until"],
                         "2026-09-14T12:30:12.500000+00:00")
        ping.assert_not_called()

    def test_external_block_at_thirty_day_limit_waits(self):
        reason = "wait until 2026-10-12T12:00Z"
        self.led.upsert_item("x", 5, issue_body=reason)
        ping = self.blocked_done(reason)
        self.assertEqual(self.led.item("x", 5)["state"], "waiting")
        self.assertEqual(waits.load(self.led, "x", 5)["next_at"],
                         "2026-10-12T12:00:00+00:00")
        ping.assert_not_called()

    def test_external_block_past_time_retries_once_then_parks_and_pings(self):
        reason = "wait until 2026-09-11T12:00Z"
        self.led.upsert_item("x", 5, issue_body=reason)
        ping = self.blocked_done(reason)
        self.assertEqual(self.led.item("x", 5)["state"], "ready")
        self.assertTrue(json.loads(self.led.get_kv("blocked:x#5"))["stale_resumed"])
        ping.assert_not_called()
        self.next_no_work_run()
        ping = self.blocked_done(reason.upper())
        self.assertEqual((self.led.item("x", 5)["state"], self.led.item("x", 5)["attempts"]),
                         ("parked", 0))
        ping.assert_called_once()
        self.assertTrue(ping.call_args.kwargs["card"])

    def test_external_block_past_time_never_resumes_again_after_parking(self):
        reason = "wait until 2026-09-11T12:00Z"
        self.led.upsert_item("x", 5, issue_body=reason)
        self.blocked_done(reason)
        for pings in (1, 0):
            self.next_no_work_run()
            ping = self.blocked_done(reason)
            self.assertEqual(self.led.item("x", 5)["state"], "parked")
            self.assertEqual(ping.call_count, pings)
        self.assertTrue(json.loads(self.led.get_kv("blocked:x#5"))["stale_resumed"])

    def test_external_block_distant_or_unzoned_time_parks_and_pings(self):
        for reason in ("wait until 2026-10-22T12:00Z", "wait for upstream",
                       "wait until 2026-09-13", "wait until 13:21",
                       "wait until 2026-09-13T13:21"):
            with self.subTest(reason=reason):
                case = RunTests(methodName="runTest")
                case.setUp()
                try:
                    case.led.upsert_item("x", 5, issue_body=reason)
                    ping = case.blocked_done(reason)
                    self.assertEqual(case.led.item("x", 5)["state"], "parked")
                    self.assertEqual(case.led.item("x", 5)["attempts"], 0)
                    ping.assert_called_once()
                    self.assertEqual(ping.call_args.kwargs["priority"], "low")
                    self.assertTrue(ping.call_args.kwargs["card"])
                finally:
                    case.doCleanups()

    def test_blocked_repeat_replans_but_different_reason_retries(self):
        self.blocked_done("waiting for the upstream thing")
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["attempts"], 1)
        self.next_no_work_run()
        self.led.update_run(self.run_id, base_ref="b")
        self.blocked_done("waiting for something else")
        self.assertNotEqual(self.led.item("x", 5)["state"], "parked")
        self.next_no_work_run()
        self.blocked_done("waiting for something else")
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "inbox")
        self.assertEqual(item["attempts"], 2)   # the repeat was not charged

    def test_repeated_build_blockers_replan_and_reach_sort_prompt(self):
        for first_verb, second_verb in (("BLOCKED", "BLOCKED"),
                                        ("YIELDED", "YIELDED"),
                                        ("YIELDED", "BLOCKED")):
            with self.subTest(first=first_verb, second=second_verb):
                case = RunTests()
                case.setUp()
                try:
                    first = "Awaiting   source evidence for #123"
                    second = "awaiting source EVIDENCE for #456"
                    for verb, text in ((first_verb, first), (second_verb, second)):
                        Path(case.log).write_text(f"STATUS: {verb} {text}\n")
                        case.finalize()
                        if verb == first_verb and text == first:
                            self.assertEqual(case.led.item("x", 5)["attempts"], 1)
                            case.next_no_work_run()
                    item = case.led.item("x", 5)
                    self.assertEqual((item["state"], item["attempts"]), ("inbox", 1))
                    prep = {"worktree": case.tmp, "branch": "", "replayed": False, "kept": None}
                    with mock.patch.object(case.ctx, "gh", return_value=case.gh):
                        rendered = prompt.build(case.ctx, "x", item, "sort", "cline-free", prep)
                    self.assertIn(first, rendered)
                    self.assertIn(second, rendered)
                    self.assertIn("Depends on:", rendered)
                    self.assertIn("owner", rendered.lower())
                finally:
                    case.doCleanups()

    def test_replan_cap_persists_across_sort_and_falls_back_to_failed(self):
        reason = "Awaiting source evidence"
        for cycle in range(3):
            for attempt in range(3):
                Path(self.log).write_text(f"STATUS: YIELDED {reason}\n")
                with mock.patch.object(failures, "report"), mock.patch.object(self.ctx, "ping"):
                    self.finalize()
                item = self.led.item("x", 5)
                if item["state"] in ("inbox", "failed"):
                    break
                self.next_no_work_run()
            if cycle < 2:
                self.assertEqual((item["state"], item["attempts"]), ("inbox", 1))
                sort_id = self.led.create_run(project="x", number=5, role="sort",
                                              platform="cline-free", epoch=item["epoch"],
                                              status="ended")
                self.led.update_run(sort_id, outcome="READY")
                sort_run = {**self.run, "id": sort_id, "role": "sort"}
                ending = finalize.Ending(self.ctx, sort_run, item, self.ctx.policy("x"),
                                         {}, "cline", "READY", "", None, "READY")
                finalize._sorted_ready(ending)
                self.next_no_work_run()
            else:
                self.assertEqual((item["state"], item["attempts"]), ("failed", 3))

    def _sort_ready(self, body=None):
        self.led.upsert_item("x", 77, state="ready", parent=5)
        if body is not None:
            self.led.upsert_item("x", 5, issue_body=body)
        item = self.led.item("x", 5)
        ending = finalize.Ending(self.ctx, {**self.run, "role": "sort"}, item,
                                 self.ctx.policy("x"), {}, "cline", "READY", "", None, "READY")
        finalize._sorted_ready(ending)
        return self.led.item("x", 5)["state"]

    def test_ready_sort_with_open_children_stays_parent(self):
        self.assertEqual(self._sort_ready(), "parent")

    def test_ready_sort_parent_verify_with_open_children_becomes_ready(self):
        self.assertEqual(self._sort_ready("<!-- mahler:parent-verify:9:abc123 -->"), "ready")

    def test_sort_bounces_issue_filing_demand_then_accepts_drafts(self):
        bad = "## Done when\n- [ ] One canonical issue link per finding.\n"
        good = ("## Done when\n- [ ] Write issue drafts for each finding; "
                "the conductor files them.\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            for body, expected in ((bad, "inbox"), (good, "ready")):
                item = self.led.item("x", 5)
                ending = finalize.Ending(self.ctx, {**self.run, "role": "sort"}, item,
                                         self.ctx.policy("x"), {}, "cline", "READY", "", None, "READY")
                ending.plan_check = sync.prepare_plan(self.ctx, "x", 5, body)
                finalize._sorted_ready(ending)
                self.assertEqual(self.led.item("x", 5)["state"], expected)
                note = self.led.get_kv("plan-note:x#5")
                if expected == "inbox":
                    self.assertTrue(note.startswith(sync.POLICY_NOTE_PREFIX))
                    self.assertIn("- [ ] One canonical issue link per finding.", note)
                else:
                    self.assertFalse(note)

    def test_three_identical_plan_policy_rejections_park_needs_you(self):
        note = sync.POLICY_NOTE_PREFIX + ': x. Offending plan line(s): "- Use keychain."'
        pings = []
        states = []
        for _ in range(3):
            item = self.led.item("x", 5)
            ending = finalize.Ending(self.ctx, {**self.run, "role": "sort"}, item,
                                     self.ctx.policy("x"), {}, "cline", "READY", "", None, "READY")
            ending.plan_check = (None, [], note)
            with mock.patch.object(ending, "ping", side_effect=lambda *a, **k: pings.append(a)):
                finalize._sorted_ready(ending)
            states.append(self.led.item("x", 5)["state"])
        self.assertEqual(states, ["inbox", "inbox", "needs_you"])
        self.assertEqual(len(pings), 1)

    def test_three_identical_dependency_rewrite_bounces_park_needs_you(self):
        # mahler#2055: only policy notes were capped; dependency notes looped forever.
        note = "Rewrite the plan or declare valid dependencies for: #556"
        states = []
        for _ in range(3):
            item = self.led.item("x", 5)
            ending = finalize.Ending(self.ctx, {**self.run, "role": "sort"}, item,
                                     self.ctx.policy("x"), {}, "cline", "READY", "", None, "READY")
            ending.plan_check = (None, [], note)
            with mock.patch.object(ending, "ping"):
                finalize._sorted_ready(ending)
            states.append(self.led.item("x", 5)["state"])
        self.assertEqual(states, ["inbox", "inbox", "needs_you"])

    def test_intervening_delivered_yield_breaks_blocker_sequence(self):
        reason = "Awaiting source evidence"
        Path(self.log).write_text(f"STATUS: YIELDED {reason}\n")
        self.finalize()
        self.next_no_work_run()
        self.run["yield_at"] = iso(NOW)
        self.finalize()
        self.assertEqual((self.led.item("x", 5)["state"],
                          self.led.item("x", 5)["attempts"]), ("ready", 1))
        self.next_no_work_run()
        self.run["yield_at"] = None
        self.finalize()
        self.assertEqual((self.led.item("x", 5)["state"],
                          self.led.item("x", 5)["attempts"]), ("ready", 2))

    def test_blocked_condition_met_goes_ready_and_recheck_resumes(self):
        reason = "needs PR #609 merged"
        self.led.upsert_item("x", 5, issue_body=reason)
        self.gh.pr_view = lambda n: {"state": "OPEN", "baseRefOid": "base"}
        self.blocked_done(reason)
        self.assertEqual(self.led.item("x", 5)["state"], "parked")
        self.gh.pr_view = lambda n: {"state": "MERGED", "mergedAt": "2026-10-12T00:00:00Z", "baseRefOid": "base"}
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            finalize.recheck_blocked(self.ctx, [{"name": "x"}])
        self.assertEqual(self.led.item("x", 5)["state"], "ready")
        self.assertIsNone(self.led.get_kv("blocked:x#5"))

    def test_locked_screen_defers_gui_step_without_attempt_until_gate_opens(self):
        # mahler#1172: couch-tour#686 used all three attempts on a locked screen.
        reason = "desktop gate: GATE-DENIED locked: the screen is locked and waking it needs a password"
        ping = self.blocked_done(reason)
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "parked")
        self.assertEqual((item["attempts"], item["esc_tier"]), (0, 0))
        ping.assert_called_once()
        self.assertTrue(json.loads(self.led.get_kv("blocked:x#5"))["gui"])
        seen = []

        def closed(minutes, window, scheduled=False, **_):
            seen.append((minutes, window, scheduled))
            raise desktop.Deferred("locked: the screen is locked")
        with mock.patch.object(desktop, "run_check", side_effect=closed):
            finalize.recheck_blocked(self.ctx, [{"name": "x"}])
        self.assertEqual(self.led.item("x", 5)["state"], "parked")
        self.assertEqual(seen, [(15, ((None, dtime(0), dtime(6)),
                                       (frozenset({0, 1, 2, 3, 4}), dtime(11, 30), dtime(13, 30))), True)])
        with mock.patch.object(desktop, "run_check", return_value="free: idle 40m >= 15m"):
            finalize.recheck_blocked(self.ctx, [{"name": "x"}])
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"]), ("ready", 0))
        self.assertIsNone(self.led.get_kv("blocked:x#5"))

    def test_automation_gate_waits_for_permission_after_readiness(self):
        self.blocked_done("desktop gate: GATE-DENIED automation-system-events: "
                          "mahler-run denied Automation access to System Events")
        self.assertEqual(self.led.item("x", 5)["state"], "needs_you")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        with mock.patch.object(desktop, "run_check", return_value="free"), \
                mock.patch.object(desktop, "probe_automation", create=True,
                                  side_effect=desktop.Deferred("denied")) as auth:
            finalize.recheck_blocked(self.ctx, [{"name": "x"}])
            auth.assert_called_once()
        self.assertEqual(self.led.item("x", 5)["state"], "needs_you")
        with mock.patch.object(desktop, "run_check", return_value="free"), \
                mock.patch.object(desktop, "probe_automation", create=True, return_value=None):
            finalize.recheck_blocked(self.ctx, [{"name": "x"}])
        self.assertEqual(self.led.item("x", 5)["state"], "ready")

    def test_automation_fix_refund_and_recovery_fail_closed(self):
        self.run["role"] = "fix"
        self.led.update_run(self.run_id, role="fix")
        cycle = "red:x#5:88:abc"
        self.led.upsert_item("x", 5, pr=88, attempts=2, esc_tier=1, esc_fails=1)
        self.led.set_kv(f"{cycle}:charged", "1")
        self.led.set_kv(f"fix-charge:{self.run_id}", json.dumps({
            "cycle": cycle, "before": {"attempts": 1, "esc_tier": 1, "esc_fails": 0},
            "after": {"attempts": 2, "esc_tier": 1, "esc_fails": 1}}))
        self.blocked_done("desktop gate: GATE-DENIED automation-system-events: "
                          "mahler-run Automation access to System Events denied")
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"], item["esc_tier"], item["esc_fails"]),
                         ("needs_you", 1, 1, 0))
        self.assertIsNone(self.led.get_kv(f"{cycle}:charged"))
        with mock.patch.object(desktop, "run_check", side_effect=desktop.Deferred("locked")), \
                mock.patch.object(desktop, "probe_automation") as auth:
            finalize.recheck_blocked(self.ctx, [{"name": "x"}])
            auth.assert_not_called()
        for error in (desktop.Deferred("denied"), desktop.Deferred("timed out"),
                      desktop.Deferred("wrapper missing"), RuntimeError("unexpected")):
            with self.subTest(error=str(error)), \
                    mock.patch.object(desktop, "run_check", return_value="free"), \
                    mock.patch.object(desktop, "probe_automation", side_effect=error):
                finalize.recheck_blocked(self.ctx, [{"name": "x"}])
            item = self.led.item("x", 5)
            self.assertEqual((item["state"], item["attempts"], item["esc_tier"], item["esc_fails"]),
                             ("needs_you", 1, 1, 0))
        with mock.patch.object(desktop, "run_check", return_value="free"), \
                mock.patch.object(desktop, "probe_automation", return_value=None):
            finalize.recheck_blocked(self.ctx, [{"name": "x"}])
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")

    def test_runtime_gate_deferral_waits_15_minutes_then_for_the_gate(self):
        # mahler#2579: a mid-command lock must not burn attempts or relaunch at once.
        reason = "desktop gate: GATE-DENIED phase=running locked: the screen was shielded"
        cycle = "red:x#5:88:abc"
        for role, pr, attempts, resume in (("build", None, 0, "ready"),
                                           ("fix", 88, 1, "verifying")):
            with self.subTest(role):
                self.led.set_state("x", 5, "working", "test run")
                self.run["role"] = role
                self.led.update_run(self.run["id"], role=role)
                if role == "fix":
                    self.led.upsert_item("x", 5, pr=pr, attempts=2)
                    self.led.set_kv(f"{cycle}:charged", "1")
                    self.led.set_kv(f"fix-charge:{self.run['id']}", json.dumps({
                        "cycle": cycle,
                        "before": {"attempts": 1, "esc_tier": 0, "esc_fails": 0},
                        "after": {"attempts": 2, "esc_tier": 0, "esc_fails": 0}}))
                self.blocked_done(reason)
                self.assertEqual(self.led.item("x", 5)["attempts"], attempts)
                later = self.led.now() + timedelta(minutes=14)
                with mock.patch.object(desktop, "run_check", return_value="free") as gate:
                    finalize.recheck_blocked(self.ctx, [{"name": "x"}])
                    with mock.patch.object(self.led, "now", return_value=later):
                        finalize.recheck_blocked(self.ctx, [{"name": "x"}])
                    gate.assert_not_called()
                self.assertEqual(self.led.item("x", 5)["state"], "parked")
                later += timedelta(minutes=2)
                with mock.patch.object(self.led, "now", return_value=later):
                    with mock.patch.object(desktop, "run_check", side_effect=desktop.Deferred(
                            "outside preferred windows")):
                        finalize.recheck_blocked(self.ctx, [{"name": "x"}])
                    self.assertEqual(self.led.item("x", 5)["state"], "parked")
                    with mock.patch.object(desktop, "run_check", return_value="free"):
                        finalize.recheck_blocked(self.ctx, [{"name": "x"}])
                self.assertEqual(self.led.item("x", 5)["state"], resume)
                self.next_no_work_run()
        self.assertIsNone(self.led.get_kv(f"{cycle}:charged"))

    def test_gate_denied_busy_item_re_readied_once_stray_adb_is_reclaimed(self):
        # mahler#2057: an orphaned adb holding desktop.lock parked GUI work for days.
        reason = ("desktop gate: GATE-DENIED busy: PID 36634 (adb) holds the desktop lock "
                  "but is not a `mahler desktop run` wrapper")
        self.blocked_done(reason)
        self.assertEqual(self.led.item("x", 5)["state"], "parked")
        fds = iter([None, os.open(os.devnull, os.O_RDONLY)])
        with mock.patch.object(config, "STATE", self.tmp), \
                mock.patch.object(desktop, "_open_lock", side_effect=lambda: next(fds)), \
                mock.patch.object(desktop, "_who_holds_lock", return_value=(36634, "adb")), \
                mock.patch.object(desktop, "_proc_info", return_value=(1, "/sdk/adb")), \
                mock.patch.object(desktop.subprocess, "run") as run, \
                mock.patch.object(desktop, "check", return_value="free: idle 40m >= 15m"):
            finalize.recheck_blocked(self.ctx, [{"name": "x"}])
        run.assert_called_once()
        self.assertEqual(run.call_args[0][0], ["/sdk/adb", "kill-server"])
        self.assertEqual(self.led.item("x", 5)["state"], "ready")
        self.assertEqual(len(self.led.q("SELECT 1 FROM events "
                                        "WHERE kind='desktop_lock_reclaimed'")), 1)

    def test_gui_deferred_pr_fix_run_refunds_its_launch_charge(self):
        # Review of PR #1174: ship.py charges a PR fix run at launch, so a closed
        # gate must give that charge back and let the relaunch charge once.
        self.run["role"] = "fix"
        self.led.update_run(self.run_id, role="fix")
        cycle = "red:x#5:88:abc"
        self.led.upsert_item("x", 5, pr=88, attempts=2, esc_tier=1, esc_fails=1)
        self.led.set_kv(f"{cycle}:charged", "1")
        self.led.set_kv(f"fix-charge:{self.run_id}", json.dumps({
            "cycle": cycle, "before": {"attempts": 1, "esc_tier": 1, "esc_fails": 0},
            "after": {"attempts": 2, "esc_tier": 1, "esc_fails": 1}}))
        self.blocked_done("desktop gate: GATE-DENIED locked: the screen stayed locked after waking the display")
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "parked")
        self.assertEqual((item["attempts"], item["esc_tier"], item["esc_fails"]), (1, 1, 0))
        self.assertIsNone(self.led.get_kv(f"{cycle}:charged"))
        self.assertIsNone(self.led.get_kv(f"fix-charge:{self.run_id}"))

    def test_gui_deferred_pr_fix_run_resumes_its_verify_cycle(self):
        self.run["role"] = "fix"
        self.led.update_run(self.run_id, role="fix")
        self.led.upsert_item("x", 5, pr=88)
        self.blocked_done("desktop gate: GATE-DENIED in use: idle 2m < 15m")
        self.assertEqual(self.led.item("x", 5)["state"], "parked")
        with mock.patch.object(desktop, "run_check", return_value="free"):
            finalize.recheck_blocked(self.ctx, [{"name": "x"}])
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")

    def _verify_item(self):
        self.led.upsert_item("x", 5, issue_body="<!-- mahler:parent-verify:44:abc -->\nbody")

    def test_verify_walkthrough_blocked_waits_without_charging_attempts(self):
        self._verify_item()
        for reason in ("conductor-check: console-walkthrough — needs a browser platform",
                       "the ten-step console walkthrough needs a paid agent platform run",
                       "needs a browser-capable platform for the walkthrough"):
            self.led.set_state("x", 5, "working", "test run")
            self.blocked_done(reason)
            item = self.led.item("x", 5)
            self.assertEqual(item["state"], "waiting", reason)
            self.assertEqual(item["attempts"], 0)
            self.assertEqual(json.loads(self.led.get_kv("wait:x#5"))["cause"], "conductor_check")

    def test_non_verify_or_unrelated_walkthrough_blocked_is_ordinary(self):
        self.led.upsert_item("x", 5, issue_body="plain issue")
        self.blocked_done("console-walkthrough needs a browser")
        self.assertNotEqual(self.led.item("x", 5)["state"], "waiting")
        self._verify_item()
        self.led.set_state("x", 5, "working", "test run")
        self.blocked_done("the database is missing a column")
        self.assertNotEqual(self.led.item("x", 5)["state"], "waiting")

    def test_blocked_without_gate_marker_is_an_ordinary_blocked(self):
        # A GUI child that itself exited 75, or prose about a lock, proves
        # nothing was launched by the gate: it keeps the ordinary handling.
        for reason in ("Mac mini screen is still locked (CGSSessionScreenIsLocked=true)",
                       "desktop gate: command ran and exited 75"):
            with self.subTest(reason):
                self.led.set_state("x", 5, "working", "test run")
                before = self.led.item("x", 5)["attempts"]
                self.blocked_done(reason)
                self.assertEqual(self.led.item("x", 5)["attempts"], before + 1)
                self.assertNotEqual(self.led.item("x", 5)["state"], "parked")
                self.next_no_work_run()

    def test_gui_deferral_keeps_counters_that_moved_on(self):
        self.run["role"] = "fix"
        self.led.update_run(self.run_id, role="fix")
        self.led.upsert_item("x", 5, pr=88, attempts=3)
        self.led.set_kv(f"fix-charge:{self.run_id}", json.dumps({
            "cycle": "red:x#5:88:abc", "before": {"attempts": 1, "esc_tier": 0, "esc_fails": 0},
            "after": {"attempts": 2, "esc_tier": 0, "esc_fails": 0}}))
        self.blocked_done("desktop gate: GATE-DENIED in use: idle 2m < 15m")
        self.assertEqual(self.led.item("x", 5)["attempts"], 3)

    def test_repeat_gui_deferral_pings_once(self):
        self.blocked_done("desktop gate: GATE-DENIED locked: the screen is locked and waking it needs a password")
        self.assertEqual(self.led.item("x", 5)["state"], "parked")
        self.led.set_state("x", 5, "ready", "/mahler go")
        self.next_no_work_run()
        ping = self.blocked_done("desktop gate: GATE-DENIED in use: idle 2m < 15m")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        ping.assert_not_called()

    def test_blocked_condition_already_met_moves_straight_to_ready(self):
        reason = "needs PR #609 merged"
        self.led.upsert_item("x", 5, issue_body=reason)
        self.gh.pr_view = lambda n: {"state": "MERGED", "mergedAt": "2026-10-12T00:00:00Z", "baseRefOid": "base"}
        self.blocked_done(reason)
        self.assertEqual(self.led.item("x", 5)["state"], "ready")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)

    def test_blocked_named_tag_waits_for_exact_tag_then_resumes(self):
        reason = "tag v1.2.3 must exist"
        self.led.upsert_item("x", 5, issue_body=reason)
        self.gh.get_tag_sha = mock.Mock(return_value=None)
        self.gh.latest_release = mock.Mock(return_value={"tagName": "v1.2.2"})
        self.blocked_done(reason)
        self.assertEqual(self.led.item("x", 5)["state"], "parked")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            finalize.recheck_blocked(self.ctx, [{"name": "x"}])
            self.assertEqual(self.led.item("x", 5)["state"], "parked")
            self.gh.get_tag_sha.return_value = "a" * 40
            finalize.recheck_blocked(self.ctx, [{"name": "x"}])
        self.assertEqual(self.led.item("x", 5)["state"], "ready")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        self.assertIsNone(self.led.get_kv("blocked:x#5"))
        self.assertEqual(self.gh.get_tag_sha.call_args_list, [mock.call("v1.2.3")] * 3)
        self.gh.latest_release.assert_not_called()

    def test_blocked_existing_tag_needs_no_github_release(self):
        self.gh.get_tag_sha = mock.Mock(return_value="a" * 40)
        self.gh.latest_release = mock.Mock(return_value=None)
        for tag in ("v1.2.3", "v1.2.3-beta.1", "release/v1.2.3"):
            for quote in ("", "`", "'", '"'):
                with self.subTest(tag=tag, quote=quote), \
                        mock.patch.object(self.ctx, "gh", return_value=self.gh):
                    met, _ = finalize._check_blocked_condition(
                        self.ctx, "x", 5, f"tag {quote}{tag}{quote} must exist")
                    self.assertTrue(met)
                    self.gh.get_tag_sha.assert_called_with(tag)
        self.gh.latest_release.assert_not_called()

    def test_blocked_tag_lookup_error_stays_parked(self):
        reason = "tag v1.2.3 must exist"
        self.led.upsert_item("x", 5, issue_body=reason)
        self.gh.get_tag_sha = mock.Mock(side_effect=gh_module.GHError("unavailable"))
        self.blocked_done(reason)
        self.assertEqual(self.led.item("x", 5)["state"], "parked")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)

    def test_no_change_done_review_pass_closes_without_pr_or_attempt_charge(self):
        self.no_work_done(explanation="src.py:10 satisfies acceptance; unit tests pass")
        record = no_change.read(self.led, "x", 5)
        self.assertEqual(record["claim_run"], self.run_id)
        self.assertEqual(record["base_sha"], "base-sha")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        conductor = self.led.lease("x", 5)
        rid = self.led.create_run(project="x", number=5, role="review", platform="claude", epoch=0)
        lease, _ = self.led.claim("x", 5, f"run:{rid}", "auto", 10, run_id=rid,
                                  handoff_from=("conductor", conductor["epoch"]))
        self.led.update_run(rid, epoch=lease["epoch"])
        record.update(phase="reviewing", run_id=rid, epoch=lease["epoch"])
        no_change.save(self.led, "x", 5, record)
        self.run.update(id=rid, epoch=lease["epoch"], role="review", platform="claude")
        with open(self.log, "w") as stream:
            stream.write('STATUS: REVIEW-PASS {"mode":"claim","evidence":["src.py:10 verified"],"human_checks":[]}\n')
        self.finalize()
        self.assertEqual(no_change.read(self.led, "x", 5)["phase"], "verdict")
        from mahler import ship
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(no_change, "fetched_base", return_value="base-sha"), \
                mock.patch.object(self.gh, "close_issue", create=True,
                                  side_effect=lambda n: setattr(self.gh, "state", "CLOSED")) as close, \
                mock.patch.object(ship, "_open_pr") as pr:
            ship._ship_item(self.ctx, "x", self.led.item("x", 5))
            ship._ship_item(self.ctx, "x", self.led.item("x", 5))
        close.assert_called_once_with(5)
        pr.assert_not_called()
        self.assertEqual(self.led.item("x", 5)["state"], "done")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        self.assertEqual(len([c for c in self.gh.comments if "mahler:no-change" in c]), 1)

    def test_no_change_done_with_stale_closed_pr_enters_claim_review(self):
        self.led.upsert_item("x", 5, pr=88, branch="mahler/snapshot/5-run7")
        self.gh.pr_state = "CLOSED"
        self.no_work_done(explanation="src.py:10 satisfies acceptance")

        record = no_change.read(self.led, "x", 5)
        self.assertEqual(record["phase"], "waiting")
        self.assertEqual(record["claim_run"], self.run_id)
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        self.assertIsNone(self.led.item("x", 5)["pr"])
        self.assertIsNone(self.led.item("x", 5)["branch"])
        event = self.led.q("SELECT detail FROM events WHERE project='x' AND number=5 "
                           "AND kind='state' ORDER BY at DESC LIMIT 1")[0]["detail"]
        self.assertIn("no-change DONE awaiting independent base review", event)
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)

    def test_second_no_change_claim_after_rejection_is_refused_without_attempt(self):
        self.no_work_done(explanation="src.py:10 satisfies acceptance")
        record = no_change.read(self.led, "x", 5)
        record.update(phase="rejected", verdict="fail", review_evidence=["src.py:10 does not"])
        no_change.save(self.led, "x", 5, record)
        self.next_no_work_run()
        self.no_work_done(explanation="still fine")
        after = no_change.read(self.led, "x", 5)
        self.assertEqual(after["phase"], "rejected")
        self.assertEqual(after["claim_run"], record["claim_run"])
        self.assertEqual(len(after["refusals"]), 1)
        self.assertEqual(self.led.item("x", 5)["state"], "ready")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        self.next_no_work_run()
        self.no_work_done(explanation="really fine")
        self.assertEqual(self.led.item("x", 5)["state"], "parked")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)

    def test_no_change_done_with_open_pr_keeps_existing_ship_path(self):
        self.led.upsert_item("x", 5, pr=88, branch="mahler/5-x")
        self.gh.pr_state = "OPEN"
        self.no_work_done(explanation="src.py:10 satisfies acceptance")

        self.assertEqual(no_change.read(self.led, "x", 5), {})
        event = self.led.q("SELECT detail FROM events WHERE project='x' AND number=5 "
                           "AND kind='state' ORDER BY at DESC LIMIT 1")[0]["detail"]
        self.assertIn("build done — the conductor ships it", event)
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)

    def test_repeated_no_work_parks_before_third_build_and_replay_is_quiet(self):
        self.no_work_done(explanation="already   implemented")
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        self.assertEqual(self.led.item("x", 5)["attempts"], 0)
        # Persist to disk and reopen, as a daemon restart would.
        path = os.path.join(self.tmp, "restart.db")
        import sqlite3
        target = sqlite3.connect(path)
        try:
            self.led.con.backup(target)
        finally:
            target.close()
        self.led.close()
        self.led = Ledger(path, clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        sync.resume_item(self.led, "x", 5)
        self.next_no_work_run()
        ping, _, _ = self.no_work_done()
        self.assertEqual(self.led.item("x", 5)["state"], "parked")
        self.assertEqual(tick._candidates(self.ctx, [self.ctx.policy("x")]), [])
        ping.assert_called_once()
        comments = list(self.gh.comments)
        ping, probe, _ = self.no_work_done()
        ping.assert_not_called()
        probe.assert_not_called()
        self.assertEqual(self.gh.comments, comments)
        # Explicit go does not buy another automatic retry cycle or alert.
        sync.resume_item(self.led, "x", 5)
        self.next_no_work_run()
        ping, _, _ = self.no_work_done()
        self.assertEqual(self.led.item("x", 5)["state"], "parked")
        ping.assert_not_called()
        self.assertEqual(len([c for c in self.gh.comments
                              if "**Repeated no-work DONE" in c]), 1)

    def test_no_work_guard_retries_failed_comment_without_duplicate_delivery(self):
        for submitted in (False, True):
            with self.subTest(submitted=submitted):
                self.led.set_kv("no_work_done:x#5", None)
                self.gh.comments.clear()
                self.no_work_done()
                self.next_no_work_run()
                post = self.gh.comment

                def fail_guard(number, body):
                    if "**Repeated no-work DONE" in body:
                        if submitted:
                            post(number, body)
                        raise gh_module.GHError("temporary GitHub failure")
                    post(number, body)

                with mock.patch.object(self.gh, "comment", side_effect=fail_guard):
                    with self.assertRaises(gh_module.GHError):
                        self.no_work_done()
                record = json.loads(self.led.get_kv("no_work_done:x#5"))
                self.assertFalse(record["surfaced"])
                self.assertEqual(len(record["runs"]), 2)
                self.assertEqual(self.led.item("x", 5)["state"], "parked")
                self.assertEqual(tick._candidates(self.ctx, [self.ctx.policy("x")]), [])
                self.assertEqual(self.led.run(self.run["id"])["status"], "running")
                self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
                ping, _, _ = self.no_work_done()
                ping.assert_called_once()
                self.assertTrue(json.loads(self.led.get_kv("no_work_done:x#5"))["surfaced"])
                self.assertEqual(self.led.run(self.run["id"])["status"], "ended")
                ping, _, _ = self.no_work_done()
                ping.assert_not_called()
                self.assertEqual(len([c for c in self.gh.comments
                                      if "**Repeated no-work DONE" in c]), 1)
                self.next_no_work_run()

    def test_no_work_guard_keeps_comment_receipt_when_ping_raises(self):
        self.no_work_done()
        self.next_no_work_run()
        with self.assertRaises(RuntimeError):
            self.no_work_done(ping_error=RuntimeError("interrupted"))
        record = json.loads(self.led.get_kv("no_work_done:x#5"))
        self.assertTrue(record["commented"])
        self.assertFalse(record["surfaced"])
        ping, _, _ = self.no_work_done()
        ping.assert_called_once()
        self.assertEqual(len([c for c in self.gh.comments
                              if "**Repeated no-work DONE" in c]), 1)
        ping, _, _ = self.no_work_done()
        ping.assert_not_called()

    def test_changed_no_work_evidence_starts_new_signature(self):
        self.no_work_done()
        self.next_no_work_run()
        self.no_work_done(base="new-base")
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        self.next_no_work_run()
        self.no_work_done(base="new-base", explanation="different evidence")
        self.assertNotEqual(self.led.item("x", 5)["state"], "parked")
        record = json.loads(self.led.get_kv("no_work_done:x#5"))
        self.assertEqual(record["runs"], [self.run["id"]])

    def test_saved_work_clears_no_work_signature(self):
        self.no_work_done()
        self.next_no_work_run()
        saved = {"ref": "saved", "sha": "abc", "ahead": 1, "stat": None}
        _, probe, _ = self.no_work_done(saved=saved)
        self.assertIsNone(self.led.get_kv("no_work_done:x#5"))
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        probe.assert_not_called()

    def test_snapshot_failure_does_not_count_as_no_work(self):
        self.no_work_done()
        previous = self.led.get_kv("no_work_done:x#5")
        self.next_no_work_run()
        _, probe, remove = self.no_work_done(snapshot_error=runner.GitError("offline"))
        self.assertEqual(self.led.get_kv("no_work_done:x#5"), previous)
        probe.assert_not_called()
        remove.assert_not_called()

    def test_probe_failure_or_unsaved_work_preserves_signature_and_tree(self):
        self.no_work_done()
        previous = self.led.get_kv("no_work_done:x#5")
        for error in (runner.GitError("fetch failed"), None):
            with self.subTest(error=error):
                self.next_no_work_run()
                _, probe, remove = self.no_work_done(base=None, probe_error=error)
                self.assertEqual(self.led.get_kv("no_work_done:x#5"), previous)
                probe.assert_called_once()
                remove.assert_not_called()

    def test_replayed_partial_finalization_does_not_count_one_run_twice(self):
        self.no_work_done()
        self.led.update_run(self.run["id"], status="running")
        self.no_work_done()
        record = json.loads(self.led.get_kv("no_work_done:x#5"))
        self.assertEqual(record["runs"], [self.run["id"]])
        self.assertFalse(record["surfaced"])
        self.assertNotEqual(self.led.item("x", 5)["state"], "parked")

    def test_missing_tree_or_git_failure_does_not_count_as_no_work(self):
        self.no_work_done()
        previous = self.led.get_kv("no_work_done:x#5")
        self.next_no_work_run()
        with open(self.log, "w") as stream:
            stream.write("## Manual steps for the owner\nNone\nSTATUS: DONE already implemented\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping"), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree") as remove:
            finalize.finalize(self.ctx, self.run)  # real probe: missing worktree
        self.assertEqual(self.led.get_kv("no_work_done:x#5"), previous)
        remove.assert_not_called()

    def test_no_work_guard_honors_closed_stale_dry_run_and_fix(self):
        self.no_work_done()
        previous = self.led.get_kv("no_work_done:x#5")
        for case in ("dry", "fix", "stale", "closed"):
            with self.subTest(case=case):
                self.next_no_work_run(role="fix" if case == "fix" else "build")
                if case == "dry":
                    self.ctx.dry_run = True
                elif case == "fix":
                    self.led.upsert_item("x", 5, pr=123, branch="existing")
                elif case == "stale":
                    self.run["epoch"] -= 1
                elif case == "closed":
                    self.gh.state = "CLOSED"
                _, probe, _ = self.no_work_done()
                self.assertEqual(self.led.get_kv("no_work_done:x#5"), previous)
                probe.assert_not_called()
                if case == "fix":
                    self.assertEqual(self.led.item("x", 5)["state"], "verifying")
                if case == "closed":
                    self.assertEqual(self.led.item("x", 5)["state"], "done")
                self.ctx.dry_run = False
                self.led.release("x", 5)

    def _design_run(self, output, current_head=None):
        head = "a" * 40
        self.gh.head = current_head or head
        self.led.upsert_item("x", 5, state="working", pr=88, branch="mahler/5-x",
                             attempts=2)
        run_id = self.run_id
        self.led.update_run(run_id, role="design", model="test-model")
        self.run.update(role="design", model="test-model", branch="mahler/5-x")
        self.led.set_kv(prompt.design_input_key("x", 5, 88, run_id),
                        json.dumps({"head": head, "evidence": "complete review history"}))
        with open(self.log, "w") as stream:
            stream.write(output)
        return head

    def test_design_result_persists_by_pr_and_head_without_spending_attempts(self):
        head = "a" * 40
        payload = {"head": head, "disposition": "fix", "plan": {
            "summary": "Resolve the shared failure class",
            "files": ["src/one.py", "tests/test_one.py"],
            "steps": ["Update validation", "Cover the regression"],
            "tests": "python3 -m unittest tests.test_one",
        }}
        self._design_run(f"STATUS: DESIGNED {json.dumps(payload)}")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "git", side_effect=_clean_git(head)), \
                mock.patch.object(runner, "snapshot") as snapshot, \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)
        record = json.loads(self.led.get_kv(
            finalize._design_record_key("x", 5, 88, head)))
        self.assertEqual(record["head"], head)
        self.assertEqual(record["disposition"], "fix")
        self.assertEqual(record["plan"], payload["plan"])
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        self.assertEqual(self.led.item("x", 5)["attempts"], 2)
        snapshot.assert_not_called()

    def test_design_result_rejected_when_worktree_dirty(self):
        head = "a" * 40
        payload = {"head": head, "disposition": "fix", "plan": {
            "summary": "Plan", "files": ["src/a.py"], "steps": ["Fix it"],
            "tests": "python3 -m unittest"}}
        self._design_run(f"STATUS: DESIGNED {json.dumps(payload)}")
        dirty = lambda wt, *a, **k: " M src/a.py" if a[:1] == ("status",) else head
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "git", side_effect=dirty), \
                mock.patch.object(runner, "snapshot"), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)
        self.assertIsNone(self.led.get_kv(finalize._design_record_key("x", 5, 88, head)))
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")

    def test_design_payload_rejects_credential_wording(self):
        head = "a" * 40
        finding = {"severity": "low", "category": "behavior", "location": "l",
                   "scenario": "s", "consequence": "c"}
        for word in ("credential", "credentials", "secret", "secrets", "password",
                     "passwords", "API key", "api-keys", "token", "tokens"):
            for where in ("justification", "scenario"):
                with self.subTest(word=word, where=where):
                    f = dict(finding)
                    just = "fine"
                    if where == "justification":
                        just = f"leaks a {word}"
                    else:
                        f["scenario"] = f"prints the {word}"
                    payload = {"head": head, "disposition": "followups",
                               "justification": just, "findings": [f]}
                    self.assertIsNone(finalize._design_payload(json.dumps(payload)))
        ok = {"head": head, "disposition": "followups", "justification": "fine",
              "findings": [finding]}
        self.assertIsNotNone(finalize._design_payload(json.dumps(ok)))

    def test_stale_or_malformed_design_results_retry_in_verification(self):
        head = "a" * 40
        payload = {"head": head, "disposition": "fix", "plan": {
            "summary": "Plan", "files": ["src/a.py"], "steps": ["Fix it"],
            "tests": "python3 -m unittest",
        }}
        malformed_payloads = [
            {"head": head, "disposition": "fix", "plan": plan}
            for plan in (None, 1, "plan", [], [{}])
        ] + [
            {"head": head, "disposition": "followups", "justification": justification, "findings": findings}
            for justification, findings in (
                (None, [{"severity": "low", "category": "c", "location": "l", "scenario": "s", "consequence": "c"}]),
                ("", [{"severity": "low", "category": "c", "location": "l", "scenario": "s", "consequence": "c"}]),
                ("justification", None),
                ("justification", []),
                ("justification", [{"severity": "low"}]),
                ("justification", [{"severity": "low", "category": "c", "location": "l", "scenario": "s", "consequence": ""}]),
                ("justification dismisses security concern", [{"severity": "low", "category": "c", "location": "l", "scenario": "s", "consequence": "c"}]),
                ("justification", [{"severity": "low", "category": "security", "location": "l", "scenario": "s", "consequence": "c"}]),
                ("justification", [{"severity": "low", "category": "c", "location": "l", "scenario": "silent normal-flow data loss", "consequence": "c"}]),
                ("justification", [{"severity": "low", "category": "data-loss", "location": "l", "scenario": "s", "consequence": "c"}]),
                ("justification", [{"severity": "low", "category": "c", "location": "l", "scenario": "s", "consequence": "a quoted unsatisfied Done-when line"}]),
                ("justification", [{"severity": "low", "category": "c", "location": "l", "scenario": "s", "consequence": "a quoted unsatisfied done when line"}]),
                ("justification citing done when criterion", [{"severity": "low", "category": "c", "location": "l", "scenario": "s", "consequence": "c"}]),
            )
        ]
        for malformed in malformed_payloads:
            with self.subTest(payload=malformed):
                self.assertIsNone(finalize._design_payload(json.dumps(malformed)))
        for output, current_head in (
                (f"STATUS: DESIGNED {json.dumps(payload)}", "b" * 40),
                ("STATUS: DESIGNED {malformed", head),
                ("review stopped before producing a result", head),
                *((f"STATUS: DESIGNED {json.dumps(value)}", head)
                  for value in malformed_payloads)):
            with self.subTest(current_head=current_head, output=output):
                self._design_run(output, current_head)
                self.led.update_run(self.run_id, ended_at=None)
                self.led.release("x", 5)
                lease, _ = self.led.claim("x", 5, f"run:{self.run_id}", "auto", 30)
                self.run["epoch"] = lease["epoch"]
                self.led.update_run(self.run_id, epoch=lease["epoch"])
                with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                        mock.patch.object(runner, "git", side_effect=_clean_git(head)), \
                        mock.patch.object(runner, "snapshot") as snapshot, \
                        mock.patch.object(runner, "remove_worktree"):
                    finalize.finalize(self.ctx, self.run)
                self.assertEqual(self.led.item("x", 5)["state"], "verifying")
                self.assertEqual(self.led.item("x", 5)["attempts"], 2)
                self.assertIsNone(self.led.get_kv(
                    finalize._design_record_key("x", 5, 88, head)))
                self.assertIsNotNone(self.led.run(self.run_id)["ended_at"])
                self.assertEqual(self.led.lease("x", 5)["holder"], "conductor")
                snapshot.assert_not_called()

    def test_followup_disposition_is_accepted_when_valid(self):
        head = "a" * 40
        self.led.upsert_item("x", 5, state="working", pr=88, branch="mahler/5-x")
        self.led.update_run(self.run_id, role="design")
        self.run["role"] = "design"
        payload = {
            "head": head,
            "disposition": "followups",
            "justification": "This is acceptable because it is an internal tool.",
            "findings": [{
                "severity": "low",
                "category": "behavior",
                "location": "src/main.py",
                "scenario": "user clicks button",
                "consequence": "button does nothing"
            }]
        }
        ending = finalize.Ending(
            self.ctx, self.run, self.led.item("x", 5), self.ctx.policy("x"),
            {}, "cline", "DESIGNED", json.dumps(payload), None, "DESIGNED")
        self.gh.head = head
        self.led.set_kv(prompt.design_input_key("x", 5, 88, self.run_id),
                        json.dumps({"head": head, "evidence": "prior review"}))
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "git", side_effect=_clean_git(head)):
            result = finalize._prepare_design(ending)
            self.assertIsNotNone(result)
            self.assertEqual(result["data"]["disposition"], "followups")
            self.assertEqual(result["data"]["findings"], payload["findings"])

    def test_design_payload_rejects_data_loss_category_and_spaced_done_when(self):
        head = "a" * 40
        payload_data_loss = {
            "head": head,
            "disposition": "followups",
            "justification": "internal finding only",
            "findings": [{
                "severity": "low",
                "category": "data-loss",
                "location": "src/main.py",
                "scenario": "scenario",
                "consequence": "consequence",
            }],
        }
        self.assertIsNone(finalize._design_payload(json.dumps(payload_data_loss)))

        payload_done_when_justification = {
            "head": head,
            "disposition": "followups",
            "justification": "we will handle the done when requirement later",
            "findings": [{
                "severity": "low",
                "category": "behavior",
                "location": "src/main.py",
                "scenario": "scenario",
                "consequence": "consequence",
            }],
        }
        self.assertIsNone(finalize._design_payload(json.dumps(payload_done_when_justification)))

        payload_done_when_finding = {
            "head": head,
            "disposition": "followups",
            "justification": "deferring finding",
            "findings": [{
                "severity": "low",
                "category": "behavior",
                "location": "src/main.py",
                "scenario": "scenario",
                "consequence": "unsatisfied done when criterion",
            }],
        }
        self.assertIsNone(finalize._design_payload(json.dumps(payload_done_when_finding)))

        # False-rejection regression: substrings that contain the canonical phrases should be accepted
        payload_data_lossy = {
            "head": head,
            "disposition": "followups",
            "justification": "data-lossy behavior observed",
            "findings": [{
                "severity": "low",
                "category": "behavior",
                "location": "src/main.py",
                "scenario": "scenario",
                "consequence": "consequence",
            }],
        }
        self.assertIsNotNone(finalize._design_payload(json.dumps(payload_data_lossy)))

        payload_done_whenever = {
            "head": head,
            "disposition": "followups",
            "justification": "done-whenever handling",
            "findings": [{
                "severity": "low",
                "category": "behavior",
                "location": "src/main.py",
                "scenario": "scenario",
                "consequence": "consequence",
            }],
        }
        self.assertIsNotNone(finalize._design_payload(json.dumps(payload_done_whenever)))

        payload_insecurity = {
            "head": head,
            "disposition": "followups",
            "justification": "insecurity finding noted",
            "findings": [{
                "severity": "low",
                "category": "behavior",
                "location": "src/main.py",
                "scenario": "scenario",
                "consequence": "consequence",
            }],
        }
        self.assertIsNotNone(finalize._design_payload(json.dumps(payload_insecurity)))

        payload_data_lossiness = {
            "head": head,
            "disposition": "followups",
            "justification": "data-lossiness is acceptable",
            "findings": [{
                "severity": "low",
                "category": "behavior",
                "location": "src/main.py",
                "scenario": "scenario",
                "consequence": "consequence",
            }],
        }
        self.assertIsNotNone(finalize._design_payload(json.dumps(payload_data_lossiness)))

    def test_design_record_write_is_idempotent(self):
        head = "a" * 40
        payload = {"head": head, "disposition": "fix", "plan": {
            "summary": "Resolve the reviewed issue",
            "files": ["src/module.py"],
            "steps": ["Update the implementation"],
            "tests": "python3 -m unittest",
        }}
        self.led.upsert_item("x", 5, state="working", pr=88, branch="mahler/5-x")
        self.led.update_run(self.run_id, role="design")
        self.run["role"] = "design"
        self.led.set_kv(prompt.design_input_key("x", 5, 88, self.run_id),
                        json.dumps({"head": head, "evidence": "prior review"}))
        ending = finalize.Ending(
            self.ctx, self.run, self.led.item("x", 5), self.ctx.policy("x"),
            {}, "cline", "DESIGNED", json.dumps(payload), None, "DESIGNED")
        self.gh.head = head
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "git", side_effect=_clean_git(head)):
            prepared = finalize._prepare_design(ending)
        finalize._design_result(ending, prepared)
        key = finalize._design_record_key("x", 5, 88, head)
        saved = self.led.get_kv(key)
        finalize._design_result(ending, prepared)
        self.assertEqual(self.led.get_kv(key), saved)
        self.assertEqual(json.loads(saved)["plan"], payload["plan"])

    def last_event(self):
        rows = self.led.q("SELECT detail FROM events WHERE project='x' AND number=5 "
                          "AND kind='state' ORDER BY at DESC LIMIT 1")
        return rows[0]["detail"] if rows else ""

    def test_done_is_a_completed_build_not_a_failed_attempt(self):
        with open(self.log, "w") as fh:
            fh.write("implemented it, tests pass\n## Manual steps for the owner\nNone\nSTATUS: DONE wired the exporter\n")
        with mock.patch.object(self.ctx, "ping") as ping:
            snap, rm = self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "verifying")   # the conductor ships it next (D18)
        self.assertEqual(item["summary"], "wired the exporter")
        self.assertEqual(item["attempts"], 0)          # not a failed attempt
        run = self.led.q("SELECT outcome, status FROM runs WHERE id=?",
                         (self.run_id,))[0]
        self.assertEqual((run["outcome"], run["status"]), ("DONE", "ended"))
        snap.assert_called_once()      # the work is saved before every handoff
        rm.assert_called_once()        # and the worktree is cleaned up
        ping.assert_called_once()
        # D18/D19: the item's canonical lease transfers to the conductor —
        # it is not simply released back to the pool.
        lease = self.led.lease("x", 5)
        self.assertIsNotNone(lease)
        self.assertEqual(lease["holder"], "conductor")

    def test_done_build_is_not_a_schedule_candidate(self):
        with open(self.log, "w") as fh:
            fh.write("## Manual steps for the owner\nNone\nSTATUS: DONE everything green\n")
        self.finalize()
        cands = tick._candidates(self.ctx, [config.project_policy(self.cfg, "x")])
        self.assertEqual([(p["name"], r, it["number"]) for p, r, it in cands], [])

    def test_successful_exploration_ships_as_usual(self):
        self.run["explore"] = 1
        self.led.update_run(self.run_id, explore=1)
        with open(self.log, "w") as fh:
            fh.write("## Manual steps for the owner\nNone\nSTATUS: DONE implemented\n")
        with mock.patch.object(self.ctx, "ping"):
            self.finalize()
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        self.assertEqual(self.led.run(self.run_id)["outcome"], "DONE")

    def test_failed_exploration_preserves_attempt_and_escalation_budget(self):
        self.run["explore"] = 1
        self.led.update_run(self.run_id, explore=1)
        self.led.upsert_item("x", 5, attempts=2, esc_tier=1, esc_fails=1)
        with open(self.log, "w") as fh:
            fh.write("could not finish\n")
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"], item["esc_tier"],
                          item["esc_fails"]), ("ready", 2, 1, 1))

    def test_capacity_stops_preserve_fix_shipping_and_failure_budget(self):
        for reason in finalize.CAPACITY_STOPS:
            with self.subTest(reason=reason):
                self.led.upsert_item("x", 5, state="working", pr=88,
                                     attempts=2, esc_tier=1, esc_fails=1)
                self.run.update(role="fix", stop_reason=reason)
                self.led.release("x", 5)
                lease, _ = self.led.claim("x", 5, f"run:{self.run_id}", "auto", 30)
                self.run["epoch"] = lease["epoch"]
                with open(self.log, "w") as fh:
                    fh.write("provider unavailable\n")
                with mock.patch.object(self.ctx, "ping") as ping:
                    self.finalize()
                item = self.led.item("x", 5)
                self.assertEqual((item["state"], item["attempts"], item["esc_tier"],
                                  item["esc_fails"]), ("verifying", 2, 1, 1))
                self.assertEqual(self.led.lease("x", 5)["holder"], "conductor")
                self.assertFalse(any("needs you" in c.args[0].lower()
                                     for c in ping.call_args_list))

    def test_mid_run_provider_errors_preserve_budgets_only_for_capacity(self):
        # The subject is attempt budgets; reaping would list every process 72 times.
        self.enterContext(mock.patch.object(runner, "reap_run_worktree"))
        for message, capacity in (
                ('Selected model is at capacity', True),
                ('HTTP 429: Too Many Requests', True),
                ('HTTP 529: overloaded_error', True),
                ('Invalid API key', False)):
            for kind, event in provider_error_events(message):
                for role in ('build', 'fix'):
                    with self.subTest(kind=kind, message=message, role=role):
                        self.cfg['platforms']['provider-test'] = {
                            'kind': kind, 'backoff_minutes': 30, 'windows': ['5h']}
                        self.led.upsert_item('x', 5, state='working', pr=88,
                                             attempts=1, esc_tier=1, esc_fails=0)
                        self.led.release('x', 5)
                        run_id = self.led.create_run(project='x', number=5, role=role,
                            platform='provider-test', epoch=1, status='running')
                        lease, _ = self.led.claim('x', 5, f'run:{run_id}', 'auto', 30)
                        self.run.update(id=run_id, role=role, platform='provider-test',
                            epoch=lease['epoch'], stop_reason=None,
                            started_at=iso(NOW - timedelta(minutes=10)))
                        with open(self.log, 'w') as stream:
                            stream.write(json.dumps(event) + '\n')
                        self.write_exit(1)
                        with mock.patch.object(self.ctx, 'ping') as ping, \
                                mock.patch.object(finalize, '_try_verify_fallback', return_value=False), \
                                mock.patch.object(finalize, '_try_cline_nudge', return_value=False):
                            self.finalize()
                        item = self.led.item('x', 5)
                        if capacity:
                            self.assertEqual((item['attempts'], item['esc_tier'],
                                              item['esc_fails']), (1, 1, 0))
                            self.assertEqual(item['state'], 'verifying' if role == 'fix' else 'ready')
                            self.assertEqual(self.led.run(run_id)['stop_reason'], 'quota')
                            usage = self.led.usage('provider-test')['5h']
                            self.assertEqual(usage['used_pct'], 100)
                            self.assertEqual(datetime.fromisoformat(usage['resets_at']),
                                             NOW + timedelta(minutes=30))
                            self.assertFalse(any('needs you' in c.args[0].lower()
                                                 for c in ping.call_args_list))
                        else:
                            self.assertEqual(item['attempts'], 2)
                            self.assertIsNone(self.led.run(run_id)['stop_reason'])

    def test_no_status_line_is_still_a_failed_attempt(self):
        with open(self.log, "w") as fh:
            fh.write("Now opening the PR:\n")          # the mahler#8 failure mode
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")       # retried, as today
        self.assertEqual(item["attempts"], 1)
        self.assertIn("attempt 1 failed", self.last_event())

    def test_needs_you_still_beats_done(self):
        with open(self.log, "w") as fh:
            fh.write("STATUS: NEEDS-YOU [product] which licence key?\n")
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "needs_you")
        self.assertIn("which licence key?", self.last_event())
        ping.assert_called_once()
        # mahler#257: a needs-you ping opens the console on that item
        self.assertEqual(ping.call_args.kwargs["priority"], "high")
        self.assertEqual(ping.call_args.kwargs["tags"], "question")
        self.assertTrue(ping.call_args.kwargs["console"])

        # negative control: untagged NEEDS-YOU does not park; category enforcement is proven
        self.led.upsert_item("x", 5, state="working", attempts=0)
        with open(self.log, "w") as fh:
            fh.write("STATUS: NEEDS-YOU which licence key?\n")
        ping.reset_mock()
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        ping.assert_not_called()
        self.assertIn("deciding it (D52)", self.last_event())

    def run_untagged(self, text="STATUS: NEEDS-YOU May I file a follow-up?\n"):
        with open(self.log, "w") as fh:
            fh.write(text)
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        return ping

    def test_untagged_needs_you_goes_back_to_the_agent_once(self):
        ping = self.run_untagged()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["attempts"], 0)
        self.assertIn("deciding it (D52)", self.last_event())
        ping.assert_not_called()
        self.assertEqual(json.loads(self.led.get_kv("decide-yourself:x#5"))["question"],
                         "May I file a follow-up?")

    def test_review_non_owner_question_returns_to_verifying(self):
        self.run["role"] = "review"
        self.led.update_run(self.run_id, role="review")
        self.led.upsert_item("x", 5, state="verifying", pr=88)
        for tag in ("", "[scope] "):
            with self.subTest(tag=tag):
                self.led.set_kv("attempt_cycle:x#5", tag)
                ping = self.run_untagged(
                    "STATUS: NEEDS-YOU " + tag +
                    "Dispatch contract.yml or accept fallback with #436?\n")
                item = self.led.item("x", 5)
                self.assertEqual(item["state"], "verifying")
                self.assertEqual(item["attempts"], 0)
                ping.assert_not_called()
                self.assertEqual(json.loads(self.led.get_kv("decide-yourself:x#5"))["question"],
                                 "Dispatch contract.yml or accept fallback with #436?")

    def test_unknown_category_counts_as_untagged(self):
        self.run_untagged("STATUS: NEEDS-YOU [scope] Which one?\n")
        self.assertEqual(self.led.item("x", 5)["state"], "ready")

    def test_second_untagged_needs_you_in_the_cycle_reaches_the_owner(self):
        ping = self.run_untagged()
        # first untagged returns to ready with no ping, proving second-strike behavior
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        ping.assert_not_called()

        # second untagged in same cycle reaches owner
        ping = self.run_untagged()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "needs_you")
        self.assertEqual(item["question"], "May I file a follow-up?")
        ping.assert_called_once()

    def test_new_attempt_cycle_resets_the_strike(self):
        self.run_untagged()
        self.led.set_kv("attempt_cycle:x#5", "c2")
        self.run_untagged()
        self.assertEqual(self.led.item("x", 5)["state"], "ready")

    def test_allowed_category_is_stripped_and_parks(self):
        ping = self.run_untagged("STATUS: NEEDS-YOU [Money] Pay for it? OPTIONS: yes | no\n")
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "needs_you")
        self.assertEqual(item["question"], "Pay for it?")
        self.assertEqual(json.loads(item["options"]), ["yes", "no"])
        ping.assert_called_once()
        self.assertIsNone(self.led.get_kv("decide-yourself:x#5"))

    def test_unsorted_untagged_returns_to_inbox(self):
        self.led.upsert_item("x", 5, sorted_at=None)
        self.run_untagged()
        self.assertEqual(self.led.item("x", 5)["state"], "inbox")

    def test_done_clears_the_decide_yourself_record(self):
        self.led.set_kv("decide-yourself:x#5", json.dumps({"question": "q", "cycle": ""}))
        with open(self.log, "w") as fh:
            fh.write("## Manual steps for the owner\nNone\nSTATUS: DONE did it\n")
        self.finalize()
        self.assertIsNone(self.led.get_kv("decide-yourself:x#5"))

    def test_parse_needs_you_category(self):
        self.assertEqual(finalize.parse_needs_you_category("[credentials] key?"), ("credentials", "key?"))
        self.assertEqual(finalize.parse_needs_you_category("key?"), (None, "key?"))
        self.assertEqual(finalize.parse_needs_you_category(""), (None, ""))

    def test_needs_you_without_options_stores_the_whole_rest_as_the_question(self):
        with open(self.log, "w") as fh:
            fh.write("STATUS: NEEDS-YOU [product] which licence key?\n")
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["question"], "which licence key?")
        self.assertEqual(json.loads(item["options"]), [])
        self.assertIn("-> needs_you ([product] which licence key?)", self.last_event())
        from mahler import digest
        rate = digest.stuck_rate(self.led, self.led.now())
        self.assertEqual((rate["asks"], rate["stuck"]), (1, 0))

    def test_needs_you_options_split_from_the_question(self):
        with open(self.log, "w") as fh:
            fh.write("STATUS: NEEDS-YOU [product] Create a staging key or reuse prod? "
                     "OPTIONS: I'll create it | Reuse prod\n")
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "needs_you")
        self.assertEqual(item["question"], "Create a staging key or reuse prod?")
        self.assertEqual(json.loads(item["options"]), ["I'll create it", "Reuse prod"])
        # the stored question and the event both exclude the OPTIONS suffix
        self.assertIn("Create a staging key or reuse prod?", self.last_event())
        self.assertNotIn("OPTIONS", self.last_event())
        # the ping carries the question, not the raw STATUS line
        ping.assert_called_once()
        self.assertEqual(ping.call_args.args[1], "Create a staging key or reuse prod?")

    def test_needs_you_options_case_insensitive_marker(self):
        with open(self.log, "w") as fh:
            fh.write("STATUS: NEEDS-YOU [product] pick one options: A | B\n")
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["question"], "pick one")
        self.assertEqual(json.loads(item["options"]), ["A", "B"])

    def test_needs_you_options_capped_at_three_and_blanks_dropped(self):
        with open(self.log, "w") as fh:
            fh.write("STATUS: NEEDS-YOU [product] pick one OPTIONS: A ||  B  | | C | D\n")
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "needs_you")
        self.assertEqual(json.loads(item["options"]), ["A", "B", "C"])

        # negative control: untagged NEEDS-YOU does not park, so options handling is not relevant
        self.led.upsert_item("x", 5, state="working", attempts=0)
        with open(self.log, "w") as fh:
            fh.write("STATUS: NEEDS-YOU pick one OPTIONS: A ||  B  | | C | D\n")
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        ping.assert_not_called()

    def test_needs_you_option_text_cut_to_forty_characters(self):
        long_choice = "x" * 60
        with open(self.log, "w") as fh:
            fh.write(f"STATUS: NEEDS-YOU [product] pick one OPTIONS: {long_choice} | short\n")
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "needs_you")
        options = json.loads(item["options"])
        self.assertEqual(options[0], "x" * 40)
        self.assertEqual(options[1], "short")

        # negative control: untagged NEEDS-YOU does not park, so option truncation is not applied
        self.led.upsert_item("x", 5, state="working", attempts=0)
        with open(self.log, "w") as fh:
            fh.write(f"STATUS: NEEDS-YOU pick one OPTIONS: {long_choice} | short\n")
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        ping.assert_not_called()

    def test_a_real_stop_keeps_its_own_handoff(self):
        with open(self.log, "w") as fh:
            fh.write("## Manual steps for the owner\nNone\nSTATUS: DONE almost\n")
        self.led.claim("x", 5, "interactive:you", "interactive", 30)
        self.run["stop_reason"] = "preempted"
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "working")     # handed to your session
        self.assertEqual(item["attempts"], 0)          # a pre-emption is not a failure either
        self.assertNotIn("conductor ships it", self.last_event())

    def test_preempted_without_active_session_returns_to_ready(self):
        with open(self.log, "w") as fh:
            fh.write("## Manual steps for the owner\nNone\nSTATUS: DONE almost\n")
        self.run["stop_reason"] = "preempted"
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")       # no active session holding lease; returned to ready
        self.assertEqual(item["attempts"], 0)
        self.assertNotIn("conductor ships it", self.last_event())

    def test_delivered_yield_returns_to_ready_without_counting_failure(self):
        for reason in ("preempted", "parked", "quota", "lost-lease", "timeout"):
            with self.subTest(reason=reason):
                self.run["stop_reason"] = reason
                self.run["yield_at"] = None if reason == "preempted" else iso(NOW)
                self.led.upsert_item("x", 5, state="working", attempts=1,
                                     esc_fails=1, esc_tier=2)
                with open(self.log, "w") as fh:
                    fh.write("STATUS: YIELDED handed over\n")
                with mock.patch.object(self.ctx, "ping") as ping:
                    self.finalize()
                item = self.led.item("x", 5)
                self.assertEqual(item["state"], "ready")
                self.assertEqual((item["attempts"], item["esc_fails"], item["esc_tier"]),
                                 (1, 1, 2))
                run = self.led.q("SELECT outcome, status FROM runs WHERE id=?",
                                 (self.run_id,))[0]
                self.assertEqual((run["outcome"], run["status"]),
                                 ("YIELDED handed over", "ended"))
                self.assertIsNone(self.led.lease("x", 5))
                self.assertIn("mahler/snapshot/5-run7", ping.call_args.args[1])
                self.assertEqual(ping.call_args.kwargs["priority"], "low")

    def test_unsolicited_yield_counts_attempts_and_keeps_blocker(self):
        self.run["stop_reason"] = None
        self.led.upsert_item("x", 5, state="working", attempts=0)
        blockers = ("Awaiting conductor-supplied admitted source evidence",
                    "A different missing source",
                    "Another missing source")
        self.assertNotIn("unsolicited_yield", finalize.NO_ATTEMPT)
        for attempt in range(3):
            with self.subTest(attempt=attempt + 1):
                blocker = blockers[attempt]
                Path(self.log).write_text(f"STATUS: YIELDED {blocker}\n")
                with mock.patch.object(failures, "report"), \
                        mock.patch.object(self.ctx, "ping"):
                    self.finalize()
                item = self.led.item("x", 5)
                self.assertEqual(item["attempts"], attempt + 1)
                self.assertEqual(item["state"], "failed" if attempt == 2 else "ready")
                run = self.led.q("SELECT outcome, stop_reason, status FROM runs "
                                 "WHERE id=?", (self.run["id"],))[0]
                self.assertEqual(run["outcome"], f"YIELDED {blocker}")
                self.assertEqual(run["stop_reason"], "unsolicited_yield")
                self.assertEqual(run["status"], "ended")
                self.assertIn(blocker, self.last_event())
                if attempt < 2:
                    next_run_id = self.led.create_run(
                        project="x", number=5, role="build", platform="cline-free",
                        epoch=self.led.item("x", 5)["epoch"], status="running")
                    lease, _ = self.led.claim(
                        "x", 5, f"run:{next_run_id}", "auto", 30,
                        platform="cline-free", run_id=next_run_id)
                    self.assertIsNotNone(lease)
                    self.run = {**self.run, "id": next_run_id, "epoch": lease["epoch"],
                                "stop_reason": None}

    def test_yielded_hands_to_live_interactive_session(self):
        for reason in ("preempted", "parked", "quota", "lost-lease", "timeout"):
            with self.subTest(reason=reason):
                self.run["stop_reason"] = reason
                self.run["yield_at"] = iso(NOW)
                self.led.upsert_item("x", 5, state="working", attempts=1, esc_fails=1)
                self.led.claim("x", 5, "interactive:you", "interactive", 30)
                with open(self.log, "w") as fh:
                    fh.write("STATUS: YIELDED handed over\n")
                self.finalize()
                item = self.led.item("x", 5)
                self.assertEqual(item["state"], "working")
                self.assertEqual((item["attempts"], item["esc_fails"]), (1, 1))
                self.assertEqual(self.led.lease("x", 5)["holder"], "interactive:you")

    def test_blocked_counts_attempt_and_preserves_reason(self):
        with open(self.log, "w") as fh:
            fh.write("STATUS: BLOCKED flaky CI\n")
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["attempts"], 1)
        self.assertEqual(item["state"], "ready")
        outcome = "BLOCKED flaky CI"
        self.assertIn(outcome, self.last_event())
        run = self.led.q("SELECT outcome, status FROM runs WHERE id=?", (self.run_id,))[0]
        self.assertEqual((run["outcome"], run["status"]), (outcome, "ended"))
        self.assertIn(outcome, self.gh.comments[-1])

    def test_access_blocked_routes_build_and_fix_without_retry(self):
        reasons = (
            "Vercel deployment protection prevents the required live Groundwork Preview "
            "capture and console-card proof.",  # #727, run 11582 verbatim
            "LoGiN ReQuIrEd for live capture", "missing credential for live capture",
            "missing token for live capture", "needs a database password",
            "access denied for live capture",
        )
        for role in ("build", "fix"):
            for reason in reasons:
                with self.subTest(role=role, reason=reason):
                    case = RunTests()
                    case.setUp()
                    try:
                        case.run["role"] = role
                        case.led.update_run(case.run_id, role=role)
                        case.led.upsert_item("x", 5, attempts=0, esc_fails=1, esc_tier=1)
                        Path(case.log).write_text("STATUS: BLOCKED " + reason + "\n")
                        with mock.patch.object(case.ctx, "ping") as ping:
                            snap, _ = case.finalize()
                            case.finalize()
                        item = case.led.item("x", 5)
                        self.assertEqual((item["state"], item["attempts"], item["esc_fails"],
                                          item["esc_tier"]), ("needs_you", 0, 1, 1))
                        self.assertIsNone(case.led.lease("x", 5))
                        self.assertEqual(item["branch"], "mahler/snapshot/5-run7")
                        snap.assert_called_once()
                        row = case.led.run(case.run_id)
                        self.assertEqual((row["status"], row["outcome"]),
                                         ("ended", "BLOCKED " + reason))
                        self.assertIn("BLOCKED " + reason, case.gh.comments[0])
                        self.assertIn("Work saved", case.gh.comments[0])
                        for phrase in ("authorized access", "blocked operation", "handoff",
                                       "outside GitHub", "secret file or environment variable"):
                            self.assertIn(phrase, item["question"])
                        ping.assert_called_once()
                        self.assertEqual(ping.call_args.args[1], item["question"])
                        self.assertEqual(ping.call_args.kwargs["priority"], "high")
                    finally:
                        case.doCleanups()

    def test_automation_permission_endings_hold_and_recover(self):
        endings = (
            "macOS `System Events` process queries (`osascript` / JXA `applicationProcesses` and `processes`) time out with `AppleEvent timed out (-1712)` on the Mac mini even with `IOConsoleLocked = No` and `AXIsProcessTrusted = true`, preventing `scripts/smoke/run-smoke.sh` and `scripts/smoke/run-mac.sh` from detecting or driving `Couch Tour Beta`",
            'macOS Automation TCC prompt pending on Mac mini: "mahler-run" wants access to control "System Events" (UserNotificationCenter alert blocking osascript/mac_app_ready)',
            "Mac smoke journeys can't run because the System Events query times out (-1712), likely from a pending macOS permission dialog on the mini",
            "desktop gate: GATE-DENIED automation-system-events: mahler-run Automation access to System Events denied",
        )
        for role in ("build", "fix"):
            for reason in (*endings, *(f"GATE-DENIED automation-system-events: {s}"
                                       for s in endings[:3])):
                with self.subTest(role=role, reason=reason):
                    case = RunTests()
                    case.setUp()
                    try:
                        case.run["role"] = role
                        case.led.update_run(case.run_id, role=role)
                        before = {"attempts": 1, "esc_tier": 2, "esc_fails": 1}
                        after = {"attempts": 2, "esc_tier": 3, "esc_fails": 2}
                        cycle = "red:x#5:88:abc"
                        case.led.upsert_item("x", 5, pr=88 if role == "fix" else None,
                                             **(after if role == "fix" else before))
                        if role == "fix":
                            case.led.set_kv(f"{cycle}:charged", "1")
                            case.led.set_kv(f"fix-charge:{case.run_id}", json.dumps({
                                "cycle": cycle, "before": before, "after": after}))
                        Path(case.log).write_text("STATUS: BLOCKED " + reason + "\n")
                        with mock.patch.object(case.ctx, "ping") as ping, \
                                mock.patch.object(finalize, "_retry") as retry, \
                                mock.patch.object(finalize, "_check_blocked_condition") as external:
                            snap, _ = case.finalize()
                            case.finalize()
                            item = case.led.item("x", 5)
                            self.assertEqual(item["state"], "needs_you")
                            self.assertEqual({k: item[k] for k in before}, before)
                            self.assertIn("mahler-run", item["question"])
                            self.assertIn("Automation: System Events", item["question"])
                            self.assertEqual(item["branch"], "mahler/snapshot/5-run7")
                            parsed = platforms.status_line("STATUS: BLOCKED " + reason)
                            self.assertEqual(case.led.run(case.run_id)["outcome"],
                                             f"{parsed[0]} {parsed[1]}")
                            self.assertIn("Work saved", case.gh.comments[0])
                            snap.assert_called_once()
                            retry.assert_not_called()
                            external.assert_not_called()
                            ping.assert_called_once()
                            question = item["question"]
                            record = case.led.get_kv("blocked:x#5")
                            if role == "fix":
                                self.assertIsNone(case.led.get_kv(f"{cycle}:charged"))
                                self.assertIsNone(case.led.get_kv(f"fix-charge:{case.run_id}"))
                            with mock.patch.object(desktop, "run_check", return_value="free"), \
                                    mock.patch.object(desktop, "probe_automation",
                                                      side_effect=desktop.Deferred("denied")):
                                finalize.recheck_blocked(case.ctx, [{"name": "x"}])
                            self.assertEqual(case.led.item("x", 5)["question"], question)
                            self.assertEqual(case.led.get_kv("blocked:x#5"), record)
                            ping.assert_called_once()
                            with mock.patch.object(desktop, "run_check", return_value="free"), \
                                    mock.patch.object(desktop, "probe_automation", return_value=None):
                                finalize.recheck_blocked(case.ctx, [{"name": "x"}])
                            item = case.led.item("x", 5)
                            self.assertEqual(item["state"], "verifying" if role == "fix" else "ready")
                            self.assertFalse(item["question"])
                            self.assertFalse(json.loads(item["options"] or "[]"))
                            self.assertIsNone(case.led.get_kv("blocked:x#5"))
                    finally:
                        case.doCleanups()

    def test_automation_permission_negative_endings(self):
        for role in ("build", "fix"):
            for reason in (
                # Synthetic: run 21829's shield-return failure, not its exact wording.
                "System Events timed out (-1712) because the locked screen shield returned",
                "System Events timed out (-1712) with pending permission while screen is locked",
                "System Events timed out (-1712)",
                "Accessibility permission failed with error -25211",
            ):
                with self.subTest(role=role, reason=reason):
                    case = RunTests()
                    case.setUp()
                    try:
                        case.run["role"] = role
                        Path(case.log).write_text("STATUS: BLOCKED " + reason + "\n")
                        with mock.patch.object(case.ctx, "ping"):
                            case.finalize()
                        self.assertNotEqual(case.led.item("x", 5)["state"], "needs_you")
                    finally:
                        case.doCleanups()

    def test_automation_handoff_redacts_and_does_not_copy_agent_text(self):
        from mahler import redact
        secret = "sensitive-permission-test-value"
        redact.register(secret)
        self.addCleanup(redact._REGISTERED.discard, secret)
        Path(self.log).write_text(
            "STATUS: BLOCKED GATE-DENIED automation-system-events: " + secret + "\n")
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        self.assertNotIn(secret, self.led.item("x", 5)["question"])
        self.assertNotIn(secret, str(ping.call_args))
        self.assertNotIn(secret, self.gh.comments[0])
        self.assertIn(redact.MARK, self.gh.comments[0])
        self.assertIn("Work saved", self.gh.comments[0])

    def test_automation_recheck_does_not_resume_a_replaced_hold(self):
        for change in ("other-question", "later-state", "new-record"):
            with self.subTest(change=change):
                case = RunTests()
                case.setUp()
                try:
                    case.blocked_done("GATE-DENIED automation-system-events: denied")
                    def replace():
                        if change == "other-question":
                            case.led.upsert_item("x", 5, question="Different owner decision")
                        elif change == "later-state":
                            case.led.set_state("x", 5, "working", "another run")
                        else:
                            case.led.set_kv("blocked:x#5", '{"gui": true, "new": true}')
                    with mock.patch.object(desktop, "run_check", return_value="free"), \
                            mock.patch.object(desktop, "probe_automation", side_effect=replace):
                        finalize.recheck_blocked(case.ctx, [{"name": "x"}])
                    item = case.led.item("x", 5)
                    self.assertEqual(item["state"], "working" if change == "later-state" else "needs_you")
                    self.assertIsNotNone(case.led.get_kv("blocked:x#5"))
                    if change == "other-question":
                        self.assertEqual(item["question"], "Different owner decision")
                finally:
                    case.doCleanups()

    def test_automation_recheck_ignores_unrelated_owner_question(self):
        self.led.upsert_item("x", 5, state="needs_you", question="Choose a product option")
        with mock.patch.object(desktop, "run_check") as gate, \
                mock.patch.object(desktop, "probe_automation") as probe:
            finalize.recheck_blocked(self.ctx, [{"name": "x"}])
        self.assertEqual(self.led.item("x", 5)["question"], "Choose a product option")
        self.assertEqual(self.led.item("x", 5)["state"], "needs_you")
        gate.assert_not_called()
        probe.assert_not_called()

    def test_automation_fix_refund_does_not_overwrite_newer_counters(self):
        self.run["role"] = "fix"
        self.led.update_run(self.run_id, role="fix")
        self.led.upsert_item("x", 5, pr=88, attempts=4, esc_tier=2, esc_fails=3)
        cycle = "red:x#5:88:abc"
        charge = {"cycle": cycle, "before": {"attempts": 1, "esc_tier": 1, "esc_fails": 0},
                  "after": {"attempts": 2, "esc_tier": 1, "esc_fails": 1}}
        self.led.set_kv(f"{cycle}:charged", "1")
        self.led.set_kv(f"fix-charge:{self.run_id}", json.dumps(charge))
        self.blocked_done("GATE-DENIED automation-system-events: denied")
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"], item["esc_tier"], item["esc_fails"]),
                         ("needs_you", 4, 2, 3))
        self.assertEqual(self.led.get_kv(f"{cycle}:charged"), "1")
        self.assertEqual(json.loads(self.led.get_kv(f"fix-charge:{self.run_id}")), charge)

    def test_automation_permission_respects_lifecycle_and_stale_lease(self):
        for reason in ("parked", "preempted", "quota", "lost-lease", "handoff", "stale"):
            with self.subTest(reason=reason):
                case = RunTests()
                case.setUp()
                try:
                    if reason == "stale":
                        case.led.claim("x", 5, "owner", "interactive", 60)
                    else:
                        case.run["stop_reason"] = reason
                    Path(case.log).write_text(
                        "STATUS: BLOCKED GATE-DENIED automation-system-events: denied\n")
                    with mock.patch.object(case.ctx, "ping"):
                        case.finalize()
                    self.assertNotEqual(case.led.item("x", 5)["state"], "needs_you")
                    self.assertIsNone(case.led.get_kv("blocked:x#5"))
                finally:
                    case.doCleanups()

    def test_access_question_does_not_copy_supplied_secret(self):
        Path(self.log).write_text("STATUS: BLOCKED missing token: arbitrary-sensitive-value\n")
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        self.assertNotIn("arbitrary-sensitive-value", self.led.item("x", 5)["question"])
        self.assertNotIn("arbitrary-sensitive-value", str(ping.call_args))

    def test_non_access_blockers_still_retry_for_build_and_fix(self):
        for role in ("build", "fix"):
            for reason in ("flaky CI", "tokenization failure", "memory access violation",
                           "branch protection test failure"):
                with self.subTest(role=role, reason=reason):
                    case = RunTests()
                    case.setUp()
                    try:
                        case.run["role"] = role
                        Path(case.log).write_text("STATUS: BLOCKED " + reason + "\n")
                        with mock.patch.object(case.ctx, "ping"):
                            case.finalize()
                        item = case.led.item("x", 5)
                        self.assertEqual((item["state"], item["attempts"]), ("ready", 1))
                    finally:
                        case.doCleanups()

    def test_access_blocker_respects_lifecycle_and_stale_lease(self):
        for role in ("build", "fix"):
            for reason in ("parked", "preempted", "quota", "no_credit",
                           "model_unavailable", "lost-lease", "handoff", "stale"):
                with self.subTest(role=role, reason=reason):
                    case = RunTests()
                    case.setUp()
                    try:
                        case.run["role"] = role
                        if reason == "stale":
                            case.led.claim("x", 5, "owner", "interactive", 60)
                        else:
                            case.run["stop_reason"] = reason
                        Path(case.log).write_text("STATUS: BLOCKED missing token\n")
                        with mock.patch.object(case.ctx, "ping") as ping:
                            case.finalize()
                        item = case.led.item("x", 5)
                        expected = "working" if reason == "stale" else (
                            "parked" if reason == "parked" else "ready")
                        self.assertEqual(item["state"], expected)
                        self.assertEqual(item["attempts"], 0)
                        self.assertFalse(any("needs you" in call.args[0]
                                             for call in ping.call_args_list))
                        if reason == "stale":
                            self.assertEqual(case.led.lease("x", 5)["holder"], "owner")
                    finally:
                        case.doCleanups()

    def test_handoff_sets_ready_and_drops_lease_atomically(self):
        with open(self.log, "w") as fh:
            fh.write("reached quota\n")
        self.run["stop_reason"] = "quota"
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertIsNone(self.led.lease("x", 5))

    def finalize_with_draft(self, log, *, green):
        """Finalize a run that left one issue draft. -> the draft keys kept for filing."""
        Path(self.tmp, "issue-drafts.json").write_text(json.dumps(
            [{"key": "F1", "title": "Finding F1", "body": "Details of F1."}]))
        Path(self.log).write_text(log)
        with mock.patch.object(finalize, "_try_verify_fallback", return_value=green), \
                mock.patch.object(finalize, "_try_cline_nudge", return_value=False), \
                mock.patch.object(self.ctx, "ping"):
            self.finalize()
        return issue_drafts.unfiled(self.led, "x", 5)

    def test_workflow_request_dispatches_only_allowed_existing_workflow(self):
        request = [{"action": "dispatch", "workflow": "macos-release.yml", "ref": "v0.109",
                    "inputs": {"release_tag": "v0.109", "is_beta": "true"}}]
        self.cfg["projects"]["x"]["allowed_workflows"] = ["macos-release.yml"]
        self.gh.workflow_exists = mock.Mock(return_value=True)
        self.gh.dispatch_workflow = mock.Mock()
        Path(self.tmp, "workflow-requests.json").write_text(json.dumps(request))
        Path(self.log).write_text("STATUS: DONE requested dispatch\n")
        self.finalize()
        self.gh.dispatch_workflow.assert_called_once_with(
            "macos-release.yml", "v0.109", {"release_tag": "v0.109", "is_beta": "true"})

    def test_workflow_request_rejects_disallowed_and_missing(self):
        for allow, exists in (([], True), (["macos-release.yml"], False)):
            with self.subTest(allow=allow, exists=exists):
                case = RunTests()
                case.setUp()
                try:
                    case.cfg["projects"]["x"]["allowed_workflows"] = allow
                    case.gh.project_workflow_policy = mock.Mock(
                        return_value=["macos-release.yml"])
                    case.gh.workflow_exists = mock.Mock(return_value=exists)
                    case.gh.dispatch_workflow = mock.Mock()
                    Path(case.tmp, "workflow-requests.json").write_text(json.dumps([
                        {"action": "dispatch", "workflow": "macos-release.yml", "ref": "v0.109",
                         "inputs": {}}]))
                    Path(case.log).write_text("STATUS: DONE requested dispatch\n")
                    case.finalize()
                    case.gh.dispatch_workflow.assert_not_called()
                    from mahler import workflow_requests
                    stored = json.loads(case.led.get_kv(workflow_requests.key("x", 5)))
                    if not allow:
                        self.assertEqual(case.led.item("x", 5)["state"], "waiting")
                        self.assertEqual(stored["requests"][0]["status"], "pending")
                        case.gh.project_workflow_policy.assert_not_called()
                    else:
                        self.assertEqual(stored["requests"][0]["status"], "rejected")
                finally:
                    case.doCleanups()

    def test_workflow_rerun_checks_run_belongs_to_allowed_workflow(self):
        self.cfg["projects"]["x"]["allowed_workflows"] = ["macos-release.yml"]
        self.gh.workflow_exists = mock.Mock(return_value=True)
        self.gh.actions_run = mock.Mock(return_value={"path": ".github/workflows/other.yml"})
        self.gh.rerun_run = mock.Mock()
        Path(self.tmp, "workflow-requests.json").write_text(json.dumps([
            {"action": "rerun", "workflow": "macos-release.yml", "run_id": 42}]))
        Path(self.log).write_text("STATUS: DONE requested rerun\n")
        self.finalize()
        self.gh.rerun_run.assert_not_called()
        self.gh.actions_run.assert_called_once_with(42)
        from mahler import workflow_requests
        stored = json.loads(self.led.get_kv(workflow_requests.key("x", 5)))
        self.assertEqual(stored["requests"][0]["status"], "rejected")
        self.assertEqual(stored["requests"][0]["error"],
                         "run belongs to a different workflow")

    def test_allowed_workflow_rerun_for_each_role(self):
        for role, status in (("sort", "READY"), ("build", "DONE"), ("fix", "DONE")):
            with self.subTest(role=role):
                case = RunTests()
                case.setUp()
                try:
                    case.run["role"] = role
                    case.cfg["projects"]["x"]["allowed_workflows"] = ["macos-release.yml"]
                    case.gh.workflow_exists = mock.Mock(return_value=True)
                    case.gh.actions_run = mock.Mock(
                        return_value={"path": ".github/workflows/macos-release.yml"})
                    case.gh.rerun_run = mock.Mock()
                    Path(case.tmp, "workflow-requests.json").write_text(json.dumps([
                        {"action": "rerun", "workflow": "macos-release.yml", "run_id": 42}]))
                    Path(case.log).write_text(f"STATUS: {status} requested rerun\n")
                    case.finalize()
                    case.gh.rerun_run.assert_called_once_with(42)
                    case.finalize()
                    case.gh.rerun_run.assert_called_once_with(42)
                finally:
                    case.doCleanups()

    def test_yielded_and_waiting_build_fix_runs_honour_workflow_requests_uncharged(self):
        for role in ("build", "fix"):
            for status in ("YIELDED", "WAITING"):
                with self.subTest(role=role, status=status):
                    case = RunTests()
                    case.setUp()
                    try:
                        case.run["role"] = role
                        case.led.update_run(case.run_id, role=role)
                        case.led.upsert_item("x", 5, pr=88 if role == "fix" else None,
                                             attempts=2, esc_fails=1, esc_tier=2)
                        before = case.led.item("x", 5)
                        case.cfg["projects"]["x"]["allowed_workflows"] = ["macos-release.yml"]
                        case.gh.workflow_exists = mock.Mock(return_value=True)
                        case.gh.actions_run = mock.Mock(
                            return_value={"path": ".github/workflows/macos-release.yml"})
                        case.gh.rerun_run = mock.Mock()
                        Path(case.tmp, "workflow-requests.json").write_text(json.dumps([
                            {"action": "rerun", "workflow": "macos-release.yml", "run_id": 44}]))
                        Path(case.log).write_text(f"STATUS: {status} requesting a rerun\n")

                        case.finalize()

                        item = case.led.item("x", 5)
                        record = waits.load(case.led, "x", 5)
                        self.assertEqual(item["state"], "waiting")
                        self.assertEqual((item["attempts"], item["esc_fails"], item["esc_tier"]),
                                         (before["attempts"], before["esc_fails"],
                                          before["esc_tier"]))
                        self.assertEqual(record["cause"], "workflow_request")
                        self.assertEqual(record["resume"], "verifying" if role == "fix" else "ready")
                        case.gh.rerun_run.assert_called_once_with(44)
                    finally:
                        case.doCleanups()

    def test_disallowed_workflow_wait_rechecks_recover_without_recharging(self):
        from mahler import workflow_requests

        for policy_source in ("project", "repository"):
            with self.subTest(policy_source=policy_source):
                case = RunTests()
                case.setUp()
                now = [NOW]
                case.led.clock = lambda: now[0]
                case.run["role"] = "build"
                case.led.update_run(case.run_id, role="build")
                case.led.upsert_item("x", 5, attempts=2, esc_fails=1, esc_tier=2)
                before = case.led.item("x", 5)
                if policy_source == "project":
                    case.cfg["projects"]["x"]["allowed_workflows"] = ["other.yml"]
                else:
                    case.gh.project_workflow_policy = mock.Mock(return_value=["other.yml"])
                case.gh.workflow_exists = mock.Mock(return_value=True)
                case.gh.actions_run = mock.Mock(
                    return_value={"path": ".github/workflows/macos-release.yml"})
                case.gh.rerun_run = mock.Mock()
                Path(case.tmp, "workflow-requests.json").write_text(json.dumps([
                    {"action": "rerun", "workflow": "macos-release.yml", "run_id": 44}]))
                Path(case.log).write_text("STATUS: YIELDED rerun request queued\n")

                # A second item in the same project is held for the same policy,
                # while a separate permitted request must not clear that hold.
                case.led.upsert_item("x", 6, state="ready", attempts=1, esc_fails=1,
                                     esc_tier=1)
                for number in (5, 6):
                    workflow_requests.save(case.led, "x", number, number, [
                        {"request": {"action": "rerun", "workflow": "macos-release.yml",
                                     "run_id": 44}, "status": "pending"}])
                waits.hold(case.led, "x", 6, "workflow_request", "pending", resume="ready")
                case.led.upsert_item("x", 7, state="ready")
                workflow_requests.save(case.led, "x", 7, 7, [
                    {"request": {"action": "dispatch", "workflow": "other.yml",
                                 "ref": "main", "inputs": {}}, "status": "pending"}])
                waits.hold(case.led, "x", 7, "workflow_request", "pending", resume="ready")
                case.gh.dispatch_workflow = mock.Mock()

                try:
                    with mock.patch.object(case.ctx, "gh", return_value=case.gh), \
                            mock.patch.object(case.ctx, "ping") as ping:
                        case.finalize()
                        self.assertFalse(workflow_requests.process(case.ctx, "x", 6)[0])
                        self.assertTrue(workflow_requests.process(case.ctx, "x", 7)[0])
                        self.assertIsNotNone(case.led.get_kv("workflow-policy:x"))
                        case.gh.dispatch_workflow.assert_called_once_with(
                            "other.yml", "main", {})
                        self.assertEqual(ping.call_count, 1)
                        self.assertEqual(ping.call_args.kwargs["project"], "x")
                        self.assertIn("macos-release.yml", ping.call_args.args[1])
                        self.assertIn("allowed_workflows", ping.call_args.args[1])

                        initial_since = waits.load(case.led, "x", 5)["since"]
                        now[0] += timedelta(minutes=15)
                        waits.recheck(case.ctx, "x")
                        first = waits.load(case.led, "x", 5)
                        first_item = case.led.item("x", 5)
                        first_state_time = first_item["state_changed_at"]
                        self.assertEqual((first["since"], first["checks"]),
                                         (initial_since, 1))
                        self.assertEqual(first["bound_at"], first_state_time)
                        self.assertIn("x", first["reason"])
                        self.assertIn("macos-release.yml", first["reason"])
                        self.assertIn("allowed_workflows", first["reason"])
                        state_reason = waits._last_state_reason(case.led, "x", 5)
                        self.assertIn("macos-release.yml", state_reason)
                        self.assertIn("allowed_workflows", state_reason)
                        self.assertEqual(first["next_at"],
                                         iso(now[0] + timedelta(minutes=30)))
                        self.assertEqual(ping.call_count, 1)
                        for number in (5, 6):
                            self.assertEqual(case.led.item("x", number)["state"], "waiting")
                            pending = json.loads(case.led.get_kv(
                                workflow_requests.key("x", number)))
                            self.assertEqual(pending["requests"][0]["status"], "pending")

                        now[0] += timedelta(minutes=30)
                        waits.recheck(case.ctx, "x")
                        second = waits.load(case.led, "x", 5)
                        self.assertEqual((second["since"], second["checks"]),
                                         (initial_since, 2))
                        self.assertEqual(second["bound_at"],
                                         case.led.item("x", 5)["state_changed_at"])
                        self.assertEqual(second["bound_at"], first_state_time)
                        self.assertEqual(second["next_at"],
                                         iso(now[0] + timedelta(minutes=60)))
                        self.assertEqual(ping.call_count, 1)
                        self.assertEqual(case.gh.rerun_run.call_count, 0)
                        for number in (5, 6):
                            self.assertEqual(case.led.item("x", number)["state"], "waiting")
                            pending = json.loads(case.led.get_kv(
                                workflow_requests.key("x", number)))
                            self.assertEqual(pending["requests"][0]["status"], "pending")

                        if policy_source == "project":
                            case.cfg["projects"]["x"]["allowed_workflows"] = [
                                "macos-release.yml", "other.yml"]
                        else:
                            case.gh.project_workflow_policy.return_value = [
                                "macos-release.yml", "other.yml"]
                        now[0] += timedelta(minutes=60)
                        waits.recheck(case.ctx, "x")

                    self.assertEqual(case.gh.rerun_run.call_count, 2)
                    self.assertEqual(case.led.get_kv("workflow-policy:x"), None)
                    for number, expected_resume in ((5, "ready"), (6, "ready")):
                        item = case.led.item("x", number)
                        self.assertEqual((item["state"], item["attempts"], item["esc_fails"],
                                          item["esc_tier"]),
                                         (expected_resume,
                                          before["attempts"] if number == 5 else 1,
                                          before["esc_fails"] if number == 5 else 1,
                                          before["esc_tier"] if number == 5 else 1))
                        request_record = json.loads(case.led.get_kv(
                            workflow_requests.key("x", number)))
                        self.assertEqual(request_record["requests"][0]["status"], "done")
                    case.gh.rerun_run.assert_has_calls([mock.call(44), mock.call(44)])
                finally:
                    case.doCleanups()

    def test_workflow_permission_error_is_reported_once_per_project(self):
        self.cfg["projects"]["x"]["allowed_workflows"] = ["macos-release.yml"]
        self.gh.workflow_exists = mock.Mock(return_value=True)
        self.gh.dispatch_workflow = mock.Mock(side_effect=gh_module.GHError("HTTP 403"))
        Path(self.tmp, "workflow-requests.json").write_text(json.dumps([
            {"action": "dispatch", "workflow": "macos-release.yml", "ref": "v0.109",
             "inputs": {}}]))
        Path(self.log).write_text("STATUS: DONE requested dispatch\n")
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
            waits._recheck_item(self.ctx, "x", self.led.item("x", 5))
        self.assertEqual(self.led.item("x", 5)["state"], "waiting")
        self.assertEqual(ping.call_count, 1)
        self.assertIn("credentials", str(ping.call_args).lower())

    def test_workflow_permission_hold_deduplicates_across_items_and_recovers(self):
        from mahler import workflow_requests
        self.cfg["projects"]["x"]["allowed_workflows"] = ["macos-release.yml"]
        self.gh.workflow_exists = mock.Mock(return_value=True)
        self.gh.dispatch_workflow = mock.Mock(side_effect=gh_module.GHError("HTTP 403"))
        req = {"action": "dispatch", "workflow": "macos-release.yml", "ref": "v0.109",
               "inputs": {}}
        for number in (5, 6):
            self.led.upsert_item("x", number, state="ready")
            workflow_requests.save(self.led, "x", number, number, [
                {"request": req, "status": "pending"}])
            waits.hold(self.led, "x", number, "workflow_request", "pending", resume="ready")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping") as ping:
            for number in (5, 6):
                self.assertFalse(workflow_requests.process(self.ctx, "x", number)[0])
            self.assertEqual(ping.call_count, 1)
            self.gh.dispatch_workflow.side_effect = None
            self.assertTrue(workflow_requests.process(self.ctx, "x", 5)[0])
            self.assertIsNone(self.led.get_kv("workflow-credentials:x"))

    def test_workflow_lookup_permission_errors_deduplicate_and_recover(self):
        from mahler import workflow_requests

        for failing_lookup in ("project_workflow_policy", "workflow_exists", "actions_run"):
            with self.subTest(lookup=failing_lookup):
                case = RunTests()
                case.setUp()
                try:
                    case.cfg["projects"]["y"] = {"path": case.tmp, "repo": "y/z"}
                    if failing_lookup != "project_workflow_policy":
                        for project in ("x", "y"):
                            case.cfg["projects"][project]["allowed_workflows"] = ["macos-release.yml"]
                    case.gh.project_workflow_policy = mock.Mock(return_value=["macos-release.yml"])
                    case.gh.workflow_exists = mock.Mock(return_value=True)
                    case.gh.actions_run = mock.Mock(
                        return_value={"path": ".github/workflows/macos-release.yml"})
                    case.gh.dispatch_workflow = mock.Mock()
                    case.gh.rerun_run = mock.Mock()
                    lookup = getattr(case.gh, failing_lookup)
                    lookup.side_effect = gh_module.GHError("HTTP 403")
                    req = ({"action": "rerun", "workflow": "macos-release.yml", "run_id": 42}
                           if failing_lookup == "actions_run" else
                           {"action": "dispatch", "workflow": "macos-release.yml",
                            "ref": "v0.109", "inputs": {}})
                    for project, number in (("x", 5), ("x", 6), ("y", 5)):
                        case.led.upsert_item(project, number, state="ready")
                        workflow_requests.save(case.led, project, number, number, [
                            {"request": req, "status": "pending"}])
                        waits.hold(case.led, project, number, "workflow_request", "pending",
                                   resume="ready")
                    with mock.patch.object(case.ctx, "gh", return_value=case.gh), \
                            mock.patch.object(case.ctx, "ping") as ping:
                        for project, number in (("x", 5), ("x", 5), ("x", 6), ("y", 5)):
                            self.assertFalse(workflow_requests.process(case.ctx, project, number)[0])
                            self.assertEqual(case.led.item(project, number)["state"], "waiting")
                            record = json.loads(case.led.get_kv(workflow_requests.key(project, number)))
                            self.assertEqual(record["requests"][0]["status"], "pending")
                        self.assertEqual(ping.call_count, 2)
                        self.assertEqual([call.kwargs["project"] for call in ping.call_args_list],
                                         ["x", "y"])
                        for call in ping.call_args_list:
                            self.assertIn("credentials", str(call).lower())
                        case.gh.dispatch_workflow.assert_not_called()
                        case.gh.rerun_run.assert_not_called()
                        self.assertEqual(case.led.get_kv("workflow-credentials:x"), "1")
                        self.assertEqual(case.led.get_kv("workflow-credentials:y"), "1")
                        lookup.side_effect = None
                        self.assertTrue(workflow_requests.process(case.ctx, "x", 5)[0])
                        self.assertIsNone(case.led.get_kv("workflow-credentials:x"))
                        self.assertEqual(case.led.get_kv("workflow-credentials:y"), "1")
                finally:
                    case.doCleanups()

    def test_workflow_lookup_other_errors_do_not_report_credentials(self):
        from mahler import workflow_requests

        self.cfg["projects"]["x"]["allowed_workflows"] = ["macos-release.yml"]
        req = {"action": "dispatch", "workflow": "macos-release.yml", "ref": "v0.109",
               "inputs": {}}
        self.led.upsert_item("x", 5, state="ready")
        workflow_requests.save(self.led, "x", 5, 5, [{"request": req, "status": "pending"}])
        waits.hold(self.led, "x", 5, "workflow_request", "pending", resume="ready")
        self.gh.dispatch_workflow = mock.Mock()
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(self.ctx, "ping") as ping:
            for error in (gh_module.GHError("HTTP 1403"), ValueError("HTTP 403")):
                self.gh.workflow_exists = mock.Mock(side_effect=error)
                self.assertFalse(workflow_requests.process(self.ctx, "x", 5)[0])
            ping.assert_not_called()
        self.gh.dispatch_workflow.assert_not_called()
        self.assertIsNone(self.led.get_kv("workflow-credentials:x"))
        self.assertEqual(self.led.item("x", 5)["state"], "waiting")

    def test_workflow_uses_base_project_policy_when_not_overridden(self):
        self.gh.project_workflow_policy = mock.Mock(return_value=["macos-release.yml"])
        self.gh.workflow_exists = mock.Mock(return_value=True)
        self.gh.dispatch_workflow = mock.Mock()
        Path(self.tmp, "workflow-requests.json").write_text(json.dumps([
            {"action": "dispatch", "workflow": "macos-release.yml", "ref": "v0.109",
             "inputs": {}}]))
        Path(self.log).write_text("STATUS: DONE requested dispatch\n")
        self.finalize()
        self.gh.project_workflow_policy.assert_called_once_with("main")
        self.gh.dispatch_workflow.assert_called_once()

    def test_multiple_workflow_requests_do_not_repeat_uncertain_send(self):
        from mahler import workflow_requests
        self.cfg["projects"]["x"]["allowed_workflows"] = ["macos-release.yml"]
        self.gh.workflow_exists = mock.Mock(return_value=True)
        self.gh.dispatch_workflow = mock.Mock(side_effect=[None, gh_module.GHError("timeout")])
        request = {"action": "dispatch", "workflow": "macos-release.yml", "ref": "v0.109",
                   "inputs": {}}
        Path(self.tmp, "workflow-requests.json").write_text(json.dumps([request, request]))
        Path(self.log).write_text("STATUS: DONE requested dispatch\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh):
            self.finalize()
            self.assertFalse(workflow_requests.process(self.ctx, "x", 5)[0])
        self.assertEqual(self.gh.dispatch_workflow.call_count, 2)
        record = json.loads(self.led.get_kv(workflow_requests.key("x", 5)))
        self.assertEqual([entry["status"] for entry in record["requests"]], ["done", "sending"])

    def test_verify_green_run_without_a_status_line_keeps_its_issue_drafts(self):
        """D18 accepts the run as DONE, so its drafts count too (mahler#2441)."""
        log = "## Manual steps for the owner\nNone\nEverything is committed.\n"
        self.assertEqual(self.finalize_with_draft(log, green=True), ["F1"])
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")

    def test_run_stopped_by_quota_keeps_its_issue_drafts(self):
        """The next run gets a new run directory and never sees this file (mahler#2441)."""
        self.run["stop_reason"] = "quota"
        self.assertEqual(self.finalize_with_draft("reached quota\n", green=False), ["F1"])
        self.assertEqual(self.led.item("x", 5)["state"], "ready")

    def test_unconfirmed_run_hands_over_no_issue_drafts(self):
        self.assertEqual(self.finalize_with_draft("Still looking.\n", green=False), [])
        self.assertEqual(self.led.item("x", 5)["attempts"], 1)

    def test_stale_sort_cannot_overwrite_an_interactive_claim_and_ship(self):
        """phish-in#533: sort in flight -> interactive claim -> ship -> sort
        finishes READY. The item must stay verifying with the shipped branch."""
        self.led.release("x", 5, holder=f"run:{self.run_id}", epoch=1, to_state="working")
        sort_id = self.led.create_run(project="x", number=5, role="sort",
                                      platform="cline-free", epoch=2, status="running")
        self.led.claim("x", 5, f"run:{sort_id}", "auto", 30, platform="cline-free", run_id=sort_id)
        epoch = self.led.item("x", 5)["epoch"]
        self.led.claim("x", 5, "session:abc", "interactive", 30)       # pre-empts the sort
        self.led.set_state("x", 5, "verifying", "shipped", branch="mahler/5-shipped", pr=77)
        self.assertGreater(self.led.item("x", 5)["epoch"], epoch)
        self.run.update(id=sort_id, role="sort", epoch=epoch)
        with open(self.log, "w") as fh:
            fh.write("STATUS: READY looks good\n")
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "verifying")
        self.assertEqual(item["branch"], "mahler/5-shipped")
        self.assertEqual(item["pr"], 77)
        self.assertEqual(self.led.lease("x", 5)["holder"], "session:abc")
        ev = self.led.q("SELECT detail FROM events WHERE project='x' AND number=5 "
                        "AND kind='stale_transition_dropped'")
        self.assertEqual(len(ev), 1)
        self.assertIn(f'"run": {sort_id}', ev[0]["detail"])
        self.assertEqual(self.led.q("SELECT status FROM runs WHERE id=?", (sort_id,))[0]["status"], "ended")

    def test_remote_claim_and_ship_fences_late_sort_and_build(self):
        canonical = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(canonical.close)
        canonical_cfg = copy.deepcopy(self.cfg)
        canonical_cfg["projects"]["x"]["enabled"] = True
        self.cfg["projects"]["x"]["remote_ledger"] = {"host": "canonical", "client_id": "secondary"}
        routed = RoutedLedger(self.led, self.cfg)
        self.ctx.led = routed

        def call(project, operation, **args):
            return remote_lease_operation(
                {"version": 1, "project": project, "operation": operation, **args},
                canonical_cfg, canonical)

        with mock.patch.object(routed, "_call", side_effect=call):
            for role, status in (("sort", "READY"), ("build", "YIELDED")):
                with self.subTest(role=role):
                    lease, _ = routed.claim("x", 5, f"run:{self.run_id}", "auto", 30)
                    self.run.update(role=role, epoch=lease["epoch"])
                    replacement, _ = routed.claim("x", 5, "session:abc", "interactive", 30)
                    routed.set_state("x", 5, "verifying", "shipped",
                                     branch="mahler/5-shipped", pr=77)
                    routed.release("x", 5, holder="session:abc", epoch=replacement["epoch"])
                    self.assertIsNone(routed.lease("x", 5))
                    with open(self.log, "w") as fh:
                        fh.write(f"STATUS: {status} handoff\n")
                    snap, rm = self.finalize()
                    item = routed.item("x", 5)
                    self.assertEqual((item["state"], item["branch"], item["pr"]),
                                     ("verifying", "mahler/5-shipped", 77))
                    event = routed.q("SELECT detail FROM events WHERE kind='stale_transition_dropped'")[-1]
                    self.assertEqual(json.loads(event["detail"])["epoch"], lease["epoch"])
                    self.assertEqual(routed.run(self.run_id)["status"], "ended")
                    rm.assert_called_once()
                    if role == "build":
                        snap.assert_called_once()

    def test_stale_build_cannot_overwrite_an_interactive_claim_and_ship(self):
        """The same sequence for a build: its YIELDED/preempted finish must not
        touch the branch, PR or state the interactive holder shipped, but its
        uncommitted work must still be snapshotted before cleanup."""
        self.run["stop_reason"] = "preempted"
        self.led.claim("x", 5, "session:abc", "interactive", 30)
        self.led.set_state("x", 5, "verifying", "shipped", branch="mahler/5-shipped", pr=77)
        self.led.release("x", 5, holder="session:abc", epoch=self.led.item("x", 5)["epoch"])
        with open(self.log, "w") as fh:
            fh.write("STATUS: YIELDED handoff\n")
        snap, rm = self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "verifying")
        self.assertEqual(item["branch"], "mahler/5-shipped")
        self.assertEqual(item["pr"], 77)
        ev = self.led.q("SELECT 1 FROM events WHERE project='x' AND number=5 "
                        "AND kind='stale_transition_dropped'")
        self.assertEqual(len(ev), 1)
        snap.assert_called_once()
        rm.assert_called_once()

    def test_claim_during_snapshot_preserves_shipped_item(self):
        """A separate CLI connection can preempt while the snapshot pushes."""
        path = os.path.join(self.tmp, "ledger.db")
        disk = Ledger(path, clock=lambda: NOW)
        self.addCleanup(disk.close)
        self.led.con.backup(disk.con)
        self.led = disk
        self.ctx = scheduler.Ctx(self.cfg, disk, dry_run=False)
        interactive = Ledger(path, clock=lambda: NOW)
        self.addCleanup(interactive.close)
        saved = {"ref": "mahler/snapshot/5-run7", "sha": "abc123", "ahead": 1, "stat": None}

        def claim_and_ship(*args, **kwargs):
            lease, _ = interactive.claim("x", 5, "session:abc", "interactive", 30)
            self.assertIsNotNone(lease)
            interactive.set_state("x", 5, "verifying", "shipped",
                                  branch="mahler/5-shipped", pr=77, setup_fails=2)
            return saved

        with open(self.log, "w") as fh:
            fh.write("## Manual steps for the owner\nNone\nSTATUS: DONE implemented it\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", side_effect=claim_and_ship) as snap, \
                mock.patch.object(runner, "remove_worktree") as rm:
            finalize.finalize(self.ctx, self.run)

        item = disk.item("x", 5)
        self.assertEqual((item["state"], item["branch"], item["pr"], item["setup_fails"]),
                         ("verifying", "mahler/5-shipped", 77, 2))
        self.assertEqual(disk.lease("x", 5)["holder"], "session:abc")
        events = disk.q("SELECT detail FROM events WHERE kind='stale_transition_dropped'")
        self.assertEqual(len(events), 1)
        self.assertEqual(json.loads(events[0]["detail"]), {
            "run": self.run_id, "role": "build", "epoch": 1,
            "outcome": "DONE", "preserved_state": "verifying"})
        run = disk.run(self.run_id)
        self.assertEqual((run["status"], run["outcome"]), ("ended", "DONE"))
        self.assertIsNotNone(run["ended_at"])
        self.assertTrue(any(saved["ref"] in comment for comment in self.gh.comments))
        snap.assert_called_once()
        rm.assert_called_once()

    def test_slow_finalization_allows_separate_writer_and_preserves_new_epoch(self):
        """Write while slow work is still on the stack, before it can return.

        A short test-only busy timeout makes the old lock fail deterministically
        without sleeping for the production ten seconds or relying on timing.
        """
        for phase in ("verify", "review_body", "review_comment", "setup_comment", "setup_tail"):
            with self.subTest(phase=phase):
                path = os.path.join(self.tmp, phase + ".db")
                disk = Ledger(path, clock=lambda: NOW)
                self.addCleanup(disk.close)
                self.led.con.backup(disk.con)
                interactive = Ledger(path, clock=lambda: NOW)
                self.addCleanup(interactive.close)
                interactive.con.execute("PRAGMA busy_timeout=50")
                ctx = scheduler.Ctx(self.cfg, disk, dry_run=False)
                run = dict(self.run)
                run["role"] = "review" if phase.startswith("review") else "build"
                self.cfg["projects"]["x"]["verify"] = "true"
                disk.upsert_item("x", 5, pr=66)
                disk.set_kv("review:x#5", json.dumps({"run_id": run["id"], "pr": 66}))
                with open(self.log, "w") as fh:
                    fh.write('STATUS: REVIEW-PASS {}\n' if phase.startswith("review") else "no status\n")
                with open(run["status_path"], "w") as fh:
                    fh.write("97" if phase.startswith("setup") else "0")
                saved = {"ref": "mahler/snapshot/5-run7", "sha": "abc", "ahead": 1, "stat": None}
                calls = []

                def claim_during_slow_work(*args, **kwargs):
                    lease, _ = interactive.claim("x", 5, "session:new", "interactive", 30)
                    self.assertIsNotNone(lease)
                    self.assertFalse(disk.con.in_transaction)
                    interactive.set_state("x", 5, "verifying", "new handoff",
                                          branch="mahler/5-new", pr=77, setup_fails=2,
                                          summary="owner summary", attempts=2)
                    interactive.set_kv("review:x#5", '{"run_id":999,"verdict":"pass"}')
                    calls.append(True)
                    return True if phase == "verify" else ""

                target, name = {
                    "verify": (finalize, "_try_verify_fallback"),
                    "review_body": (self.gh, "issue_body"),
                    "review_comment": (finalize, "_post_review_comment"),
                    "setup_comment": (finalize, "_setup_failed_comment"),
                    "setup_tail": (runner, "setup_tail"),
                }[phase]
                with mock.patch.object(ctx, "gh", return_value=self.gh), \
                        mock.patch.object(ctx, "ping"), \
                        mock.patch.object(runner, "snapshot", return_value=saved), \
                        mock.patch.object(runner, "remove_worktree") as remove, \
                        mock.patch.object(runner, "commits_ahead", return_value=1), \
                        mock.patch.object(self.gh, "issue_body", return_value="", create=True), \
                        mock.patch.object(finalize.review, "parse", return_value=[]), \
                        mock.patch.object(target, name, side_effect=claim_during_slow_work):
                    finalize.finalize(ctx, run)
                self.assertEqual(calls, [True])
                item = disk.item("x", 5)
                self.assertEqual(tuple(item[k] for k in
                                       ("state", "branch", "pr", "setup_fails", "summary", "attempts")),
                                 ("verifying", "mahler/5-new", 77, 2, "owner summary", 2))
                self.assertEqual(disk.lease("x", 5)["holder"], "session:new")
                self.assertEqual(disk.get_kv("review:x#5"), '{"run_id":999,"verdict":"pass"}')
                self.assertIsNone(disk.get_kv("unconfirmed:x#5"))
                self.assertEqual(disk.run(run["id"])["status"], "ended")
                remove.assert_called_once()
                if phase in ("verify", "setup_tail"):
                    self.assertTrue(any(saved["ref"] in c for c in self.gh.comments))

    def test_stale_setup_failure_cannot_overwrite_claim_and_ship(self):
        """Exit 97 is normal finalization too: a superseded run records its
        outcome and saves its tree without changing the current handoff."""
        self.led.upsert_item("x", 5, setup_fails=1)
        self.led.claim("x", 5, "session:abc", "interactive", 30)
        self.led.set_state("x", 5, "verifying", "shipped",
                           branch="mahler/5-shipped", pr=77)
        self.led.release("x", 5, holder="session:abc",
                         epoch=self.led.item("x", 5)["epoch"])
        with open(self.run["status_path"], "w") as fh:
            fh.write("97\n")
        snap, rm = self.finalize()

        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "verifying")
        self.assertEqual(item["branch"], "mahler/5-shipped")
        self.assertEqual(item["pr"], 77)
        self.assertEqual(item["setup_fails"], 1)
        run = self.led.run(self.run_id)
        self.assertEqual((run["status"], run["outcome"], run["exit_code"]),
                         ("ended", "setup failed", 97))
        ev = self.led.q("SELECT 1 FROM events WHERE project='x' AND number=5 "
                        "AND kind='stale_transition_dropped'")
        self.assertEqual(len(ev), 1)
        snap.assert_called_once()
        rm.assert_called_once()

    def test_lost_lease_also_returns_to_ready(self):
        """A run that lost its lease (D6: stolen or reaped elsewhere) hands
        the item back to the queue exactly like a quota stop — reason
        'lost-lease' is its own branch, not covered by the quota case."""
        with open(self.log, "w") as fh:
            fh.write("someone else holds the lease now\n")
        self.run["stop_reason"] = "lost-lease"
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["attempts"], 0)          # not a failed attempt
        self.assertIn("handoff (lost-lease)", self.last_event())

    def test_stop_and_hand_off_returns_to_ready_with_no_attempt(self):
        """A run stopped from the console (mahler#252) is a handoff, not a
        failed attempt: the item goes back to ready and the owner is pinged,
        exactly like a quota or lost-lease stop."""
        with open(self.log, "w") as fh:
            fh.write("stopped for a console handoff\n")
        self.run["stop_reason"] = "handoff"
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["attempts"], 0)          # not a failed attempt
        self.assertIn("handoff (handoff)", self.last_event())
        ping.assert_called_once()

    def test_claude_usage_and_quota_mirrors_to_opus_on_finalize(self):
        self.run["platform"] = "claude"
        ev = {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "unifiedWindows": {
                    "five_hour": {"utilization": 0.45, "resetsAt": 1789200000},
                    "seven_day": {"utilization": 0.65, "resetsAt": 1789200000},
                }
            }
        }
        res = {"type": "result", "result": "## Manual steps for the owner\nNone\nSTATUS: DONE shipped it", "subtype": "success"}
        with open(self.log, "w") as fh:
            fh.write(json.dumps(ev) + "\n" + json.dumps(res) + "\n")
        self.finalize()
        # Both claude and claude-opus should have received the mirrored usage
        claude_5h = self.led.q("SELECT used_pct FROM usage WHERE platform='claude' AND window='5h' ORDER BY sampled_at DESC LIMIT 1")
        opus_5h = self.led.q("SELECT used_pct FROM usage WHERE platform='claude-opus' AND window='5h' ORDER BY sampled_at DESC LIMIT 1")
        self.assertTrue(claude_5h)
        self.assertTrue(opus_5h)
        self.assertEqual(claude_5h[0]["used_pct"], 45.0)
        self.assertEqual(opus_5h[0]["used_pct"], 45.0)

    def push_failed_done(self, role="build", **item):
        """A DONE run whose snapshot push fails. -> the ping mock."""
        self.run["role"] = role
        self.led.update_run(self.run_id, role=role)
        if item:
            self.led.upsert_item("x", 5, **item)
        with open(self.log, "w") as fh:
            fh.write("## Manual steps for the owner\nNone\nSTATUS: DONE finished\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot",
                                  side_effect=runner.GitError("push rejected: offline")), \
                mock.patch.object(runner, "remove_worktree") as rm, \
                mock.patch.object(finalize.time, "sleep"), \
                mock.patch.object(self.ctx, "ping") as ping:
            finalize.finalize(self.ctx, self.run)
        rm.assert_not_called()
        return ping

    def assert_push_failure_path(self, ping, failures="1"):
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(self.led.get_kv("push_failures:x#5"), failures)
        self.assertEqual(item["attempts"], 0)
        titles = " ".join(str(c.args[0]) for c in ping.call_args_list)
        self.assertNotIn("Build finished", titles)
        self.assertNotIn("Fix pushed", titles)
        rec = json.loads(self.led.get_kv("unpushed_worktree:x#5"))
        self.assertEqual(rec, {"run": self.run_id, "worktree": self.run["worktree"]})

    def test_done_build_with_old_branch_and_failed_push_is_not_shipped(self):
        ping = self.push_failed_done(branch="mahler/snapshot/5-run1")
        self.assert_push_failure_path(ping)

    def test_done_build_with_pr_and_failed_push_is_not_shipped(self):
        ping = self.push_failed_done(branch="mahler/snapshot/5-run1", pr=12)
        self.assert_push_failure_path(ping)

    def test_done_build_without_branch_and_failed_push_waits_for_retry(self):
        ping = self.push_failed_done()
        self.assert_push_failure_path(ping)

    def test_done_fix_with_pr_and_failed_push_refunds_launch_charge(self):
        self.led.upsert_item("x", 5, pr=12, branch="mahler/snapshot/5-run1",
                             attempts=2, esc_tier=1, esc_fails=1)
        self.led.set_kv(f"fix-charge:{self.run_id}", json.dumps({
            "cycle": "red:x#5:12:abc", "before": {"attempts": 1, "esc_tier": 1, "esc_fails": 0},
            "after": {"attempts": 2, "esc_tier": 1, "esc_fails": 1}}))
        ping = self.push_failed_done(role="fix")
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual((item["attempts"], item["esc_tier"], item["esc_fails"]), (1, 1, 0))
        self.assertEqual(self.led.get_kv("push_failures:x#5"), "1")
        self.assertNotIn("Fix pushed", " ".join(str(c.args[0]) for c in ping.call_args_list))
        self.assertIsNotNone(self.led.get_kv("unpushed_worktree:x#5"))

    def test_stale_run_with_failed_push_leaves_the_item_alone(self):
        self.led.release("x", 5, holder=f"run:{self.run_id}")
        self.led.claim("x", 5, "interactive:me", "interactive", 30)
        self.led.set_state("x", 5, "working", "someone else")
        self.push_failed_done(branch="mahler/snapshot/5-run1")
        self.assertEqual(self.led.item("x", 5)["state"], "working")
        self.assertIsNone(self.led.get_kv("unpushed_worktree:x#5"))
        self.assertIsNone(self.led.get_kv("push_failures:x#5"))

    def unpushed(self, failures=None):
        wt = os.path.join(self.tmp, "wt")
        os.makedirs(wt, exist_ok=True)
        self.led.upsert_item("x", 5, state="ready", branch="mahler/snapshot/5-run1")
        self.led.set_kv("unpushed_worktree:x#5", json.dumps({"run": self.run_id, "worktree": wt}))
        if failures:
            self.led.set_kv("push_failures:x#5", str(failures))
        return wt

    def test_retry_pushes_from_kept_worktree_and_moves_to_verifying(self):
        wt = self.unpushed(failures=1)
        saved = {"ref": "mahler/snapshot/5-run9", "sha": "abc", "ahead": 1, "stat": None}
        with mock.patch.object(runner, "snapshot", return_value=saved) as snap, \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(self.ctx, "ping"):
            finalize.retry_unpushed(self.ctx, "x", self.led.item("x", 5))
        self.assertEqual(snap.call_args.args[1], wt)
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["branch"]), ("verifying", "mahler/snapshot/5-run9"))
        self.assertIsNone(self.led.get_kv("unpushed_worktree:x#5"))
        self.assertIsNone(self.led.get_kv("push_failures:x#5"))

    def test_retry_failure_counts_then_asks_owner_naming_worktree(self):
        wt = self.unpushed(failures=1)
        with mock.patch.object(runner, "snapshot", side_effect=runner.GitError("offline")), \
                mock.patch.object(self.ctx, "ping"):
            finalize.retry_unpushed(self.ctx, "x", self.led.item("x", 5))
            self.assertEqual(self.led.get_kv("push_failures:x#5"), "2")
            self.assertEqual(self.led.item("x", 5)["state"], "ready")
            finalize.retry_unpushed(self.ctx, "x", self.led.item("x", 5))
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "needs_you")
        self.assertIn(wt, item["question"])

    def test_retry_with_missing_worktree_clears_the_record(self):
        self.unpushed()
        os.rmdir(os.path.join(self.tmp, "wt"))
        with mock.patch.object(runner, "snapshot") as snap:
            finalize.retry_unpushed(self.ctx, "x", self.led.item("x", 5))
        snap.assert_not_called()
        self.assertIsNone(self.led.get_kv("unpushed_worktree:x#5"))
        self.assertEqual(self.led.item("x", 5)["state"], "ready")

    def test_retry_records_or_clears_the_staged_version(self):
        for index, expected in (
                ({"index_ref": "mahler/snapshot/5-run9-index", "index_sha": "b" * 40},
                 {"ref": "mahler/snapshot/5-run9-index", "work_sha": "a" * 40}),
                ({}, None)):
            with self.subTest(index=index):
                self.unpushed()
                self.led.set_kv("handoff_index:x#5", '{"ref": "old", "work_sha": "old"}')
                saved = {"ref": "mahler/snapshot/5-run9", "sha": "abc", "head_sha": "a" * 40,
                         "ahead": 1, "stat": None, **index}
                with mock.patch.object(runner, "snapshot", return_value=saved), \
                        mock.patch.object(runner, "remove_worktree") as rm, \
                        mock.patch.object(self.ctx, "ping"):
                    finalize.retry_unpushed(self.ctx, "x", self.led.item("x", 5))
                self.assertEqual(json.loads(self.led.get_kv("handoff_index:x#5") or "null"),
                                 expected)
                self.assertEqual(self.led.item("x", 5)["branch"], "mahler/snapshot/5-run9")
                rm.assert_called_once()

    def test_retry_with_only_staged_work_does_not_ship(self):
        self.unpushed()
        self.led.upsert_item("x", 5, branch=None)
        saved = {"ref": None, "sha": "abc", "head_sha": "a" * 40, "ahead": 0, "stat": "",
                 "index_ref": "mahler/snapshot/5-run9-index", "index_sha": "b" * 40}
        with mock.patch.object(runner, "snapshot", return_value=saved), \
                mock.patch.object(runner, "remove_worktree") as rm, \
                mock.patch.object(self.ctx, "ping") as ping:
            finalize.retry_unpushed(self.ctx, "x", self.led.item("x", 5))
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["branch"]), ("ready", None))
        self.assertEqual(json.loads(self.led.get_kv("handoff_index:x#5"))["ref"],
                         saved["index_ref"])
        self.assertIsNone(self.led.get_kv("unpushed_worktree:x#5"))
        ping.assert_not_called()
        rm.assert_called_once()

    def test_retry_keeps_a_worktree_whose_index_could_not_be_saved(self):
        self.unpushed()
        self.led.set_kv("handoff_index:x#5", "earlier")
        saved = {"ref": "mahler/snapshot/5-run9", "sha": "abc", "head_sha": "a" * 40,
                 "ahead": 1, "stat": None, "index_failed": True}
        with mock.patch.object(runner, "snapshot", return_value=saved), \
                mock.patch.object(runner, "remove_worktree") as rm, \
                mock.patch.object(self.ctx, "ping"):
            finalize.retry_unpushed(self.ctx, "x", self.led.item("x", 5))
        rm.assert_not_called()
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        self.assertEqual(self.led.get_kv("handoff_index:x#5"), "earlier")

    def test_write_access_question_with_only_staged_work_is_not_shipped(self):
        Path(self.log).write_text("STATUS: NEEDS-YOU [credentials] Grant GitHub write access\n")
        saved = {"ref": None, "sha": "abc", "head_sha": "a" * 40, "ahead": 0, "stat": "",
                 "index_ref": "mahler/snapshot/5-run1-index", "index_sha": "b" * 40}
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=saved), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(self.ctx, "ping"):
            finalize.finalize(self.ctx, self.run)
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["branch"]), ("ready", None))

    def test_unfinished_run_keeps_its_worktree_unless_it_is_proved_clean(self):
        for probe, removed in (({"return_value": "base-sha"}, True), ({"return_value": None}, False),
                               ({"side_effect": runner.GitError("fetch failed")}, False)):
            for stop, stale in (("quota", False), (None, False), ("preempted", True)):
                with self.subTest(probe=probe, stop=stop, stale=stale):
                    self.setUp()
                    Path(self.log).write_text("STATUS: BLOCKED cannot go on\n" if stop is None else "")
                    self.run["stop_reason"] = stop
                    if stale:
                        self.led.claim("x", 5, "session:abc", "interactive", 30)
                    with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                            mock.patch.object(runner, "snapshot", return_value=None), \
                            mock.patch.object(runner, "no_work_base", **probe) as clean, \
                            mock.patch.object(runner, "remove_worktree", return_value=[]) as rm, \
                            mock.patch.object(self.ctx, "ping"):
                        finalize.finalize(self.ctx, self.run)
                    clean.assert_called_once()
                    self.assertEqual(rm.called, removed)
                    self.assertIsNone(self.led.get_kv("no_work_done:x#5"))

    def finalize_with_failing_snapshot(self, error):
        """Finalize a DONE run whose every snapshot try raises `error`.
        -> the snapshot, sleep and remove_worktree mocks."""
        with open(self.log, "w") as fh:
            fh.write("## Manual steps for the owner\nNone\nSTATUS: DONE wired the exporter\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", side_effect=error) as snap, \
                mock.patch.object(runner, "remove_worktree") as rm, \
                mock.patch.object(finalize.time, "sleep") as sleep, \
                mock.patch.object(self.ctx, "ping"):
            finalize.finalize(self.ctx, self.run)
        return snap, sleep, rm

    def test_snapshot_failure_keeps_the_worktree_and_still_ends_the_run(self):
        snap, sleep, rm = self.finalize_with_failing_snapshot(
            runner.GitError("no space left on device"))
        # A literal, not SNAPSHOT_TRIES: changing the count must fail here (mahler#2345).
        self.assertEqual(snap.call_count, 3)
        self.assertEqual(sleep.call_args_list, [mock.call(0), mock.call(0)])
        rm.assert_not_called()               # the worktree is kept, not removed
        run = self.led.q("SELECT status, outcome FROM runs WHERE id=?", (self.run_id,))[0]
        self.assertEqual((run["status"], run["outcome"]), ("ended", "DONE"))
        self.assertIn("snapshot failed, keeping worktree", "\n".join(self.ctx.lines))
        self.assertIn("Couldn't push a snapshot", self.gh.comments[-1])

    def check_snapshot_timeout_is_not_retried(self, error):
        snap, sleep, rm = self.finalize_with_failing_snapshot(error)
        snap.assert_called_once()            # mahler#2073: no in-tick retry of a hang
        sleep.assert_not_called()
        rm.assert_not_called()
        self.assertIn("snapshot failed, keeping worktree", "\n".join(self.ctx.lines))

    def test_snapshot_timeout_keeps_worktree_without_retrying_this_tick(self):
        self.check_snapshot_timeout_is_not_retried(runner._FsTimeout("snapshot", "/wt", 180))

    def test_snapshot_os_timeout_keeps_worktree_without_retrying_this_tick(self):
        # The builtin the OS raises for ETIMEDOUT, not only the runner's own subclass.
        self.check_snapshot_timeout_is_not_retried(TimeoutError("operation timed out"))

    def test_handoff_comment_failure_does_not_break_finalize(self):
        with open(self.log, "w") as fh:
            fh.write("reached quota\n")
        self.run["stop_reason"] = "quota"
        saved = {"ref": "mahler/snapshot/5-run7", "sha": "abc123", "ahead": 1, "stat": None}
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=saved), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(self.gh, "comment",
                                  side_effect=gh_module.GHError("rate limited")):
            finalize.finalize(self.ctx, self.run)   # must not raise
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertIn("couldn't post handoff comment", "\n".join(self.ctx.lines))

    def kilo_variants(self):
        self.cfg["platforms"]["kilo"]["variants"] = ["model-a", "model-b"]
        config.expand_variants(self.cfg)
        a, b = "kilo/model-a/default", "kilo/model-b/default"
        self.run["platform"] = a
        return a, b

    def test_variant_quota_backoff_blocks_siblings_until_expiry(self):
        a, b = self.kilo_variants()
        self.cfg["platforms"][b]["windows"] = ["daily"]
        self.cfg["platforms"]["other-login"] = dict(
            self.cfg["platforms"][b], account="work")
        self.cfg["routing"]["build"] = [b]
        self.assertEqual(router.pick(self.cfg, self.led, "build", size="s")[0], b)
        with open(self.log, "w") as fh:
            fh.write("Add credits to continue\n")
        self.finalize()
        for name in ("kilo", a, b):
            pc = self.cfg["platforms"][name]
            for window in pc.get("windows", router.WINDOWS):
                sample = self.led.usage(name)[window]
                self.assertEqual(sample["used_pct"], 100.0)
                self.assertEqual(sample["resets_at"], iso(NOW + timedelta(hours=1)))
        self.assertEqual(self.led.usage("other-login"), {})
        self.assertEqual(self.led.usage("cline-free"), {})
        with mock.patch.object(self.led, "now", return_value=NOW + timedelta(minutes=59)):
            self.assertIsNone(router.pick(self.cfg, self.led, "build", size="s")[0])
        with mock.patch.object(self.led, "now", return_value=NOW + timedelta(hours=1)):
            self.assertEqual(router.pick(self.cfg, self.led, "build", size="s")[0], b)

    def test_agy_base_rejection_recovers_at_launch_without_spending_attempt(self):
        from tests.test_model_availability import AGY_ERROR
        from mahler import platforms
        base = "agy-gemini"
        self.cfg["platforms"][base]["model"] = "gemini-3.8-flash-high"
        config.expand_variants(self.cfg)
        self.cfg["routing"]["build"] = [base]
        self.run.update(platform=base, configured_model="gemini-3.8-flash-high")
        self.led.update_run(self.run_id, platform=base, configured_model="gemini-3.8-flash-high")
        for name in self.cfg["platforms"]:
            for window in ("5h", "weekly"):
                self.led.record_usage(name, window, 0, iso(NOW + timedelta(hours=6)))
        Path(self.log).write_text(AGY_ERROR)
        self.write_exit(1)
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"]), ("ready", 0))
        self.assertEqual(self.led.run(self.run_id)["stop_reason"], "model_unavailable")
        selected, _ = router.pick_for_project(self.cfg, self.led, self.ctx.policy("x"), "build")
        self.assertEqual(selected, base + "/gemini-4-hydrogen-medium/default")
        # Exercise the real launch adapter up to its mocked environment boundary.
        with mock.patch.object(platforms, "argv_for", wraps=platforms.argv_for) as argv, \
                mock.patch.object(runner, "run_env", side_effect=RuntimeError("launch boundary")):
            with self.assertRaisesRegex(RuntimeError, "launch boundary"):
                runner.launch(self.ctx, "x", item, "build", selected, self.run_id, 1,
                              "prompt", {"worktree": self.tmp, "run_dir": self.tmp})
        self.assertEqual(argv.call_args.args[0]["model"], "gemini-4-hydrogen-medium")
        self.assertIn("gemini-4-hydrogen-medium", ping.call_args.args[1])

    def test_variant_model_rejection_does_not_hold_sibling(self):
        a, b = self.kilo_variants()
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"type": "error", "error": {"message": "model not found: model-a"}}) + "\n")
        self.write_exit(1)
        self.finalize()
        self.assertTrue(model_availability.blocked(self.led, a, self.cfg["platforms"][a]))
        self.assertEqual(self.led.usage(b), {})
        self.cfg["routing"]["build"] = [a, b]
        self.assertEqual(router.pick(self.cfg, self.led, "build", size="s")[0], b)

    def test_cline_daily_cap_waits_until_the_named_reset_not_the_flat_backoff(self):
        # mahler#124: Cline's free model names its own reset time in the
        # error text ("Try again in 9h 41m") — honor it instead of always
        # retrying after backoff_minutes (60).
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"error": {
                "code": "INFERENCE_CAP_ERROR",
                "message": "Error 429: Daily free limit reached on model "
                           "z-ai/glm-5.3-flash. Try again in 9h 41m"}}) + "\n")
        self.finalize()
        usage = self.led.q("SELECT resets_at, used_pct FROM usage WHERE platform='cline-free' "
                           "AND window='5h' ORDER BY sampled_at DESC LIMIT 1")
        self.assertTrue(usage)
        self.assertEqual(usage[0]["used_pct"], 100.0)
        resets_at = datetime.fromisoformat(usage[0]["resets_at"].replace("Z", "+00:00"))
        expected = NOW + timedelta(hours=9, minutes=41)
        self.assertLess(abs((resets_at - expected).total_seconds()), 60)
        run = self.led.q("SELECT stop_reason FROM runs WHERE id=?", (self.run_id,))[0]
        self.assertEqual(run["stop_reason"], "quota")

    def test_no_credit_backs_off_without_spending_item_attempt(self):
        self.cfg["platforms"]["cline-free"].pop("free_models_url")   # pinned-model credit path
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"type": "error", "message":
                                 "Insufficient balance. Your Cline Credits balance is $-0.07"}) + "\n")
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["attempts"]), ("ready", 0))
        self.assertEqual(self.led.run(self.run_id)["stop_reason"], "no_credit")
        hold = self.led.usage("cline-free")[router.HOLD]
        until = datetime.fromisoformat(hold["resets_at"].replace("Z", "+00:00"))
        self.assertEqual(until, NOW + timedelta(hours=1))
        self.assertEqual(ping.call_count, 0)

    def test_successful_paid_cline_free_run_rejects_model_without_spending_attempt(self):
        self.run["model"] = "a/free"
        self.led.update_run(self.run_id, model="a/free")
        self.led.set_kv("cline:free_models", json.dumps(["a/free", "b/free"]))
        self.led.set_kv("cline:free_validated", json.dumps({"a/free": iso(NOW)}))
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"type": "run_result", "finishReason": "completed",
                                 "text": "## Manual steps for the owner\nNone\nSTATUS: DONE built", "totalCost": 0.25}) + "\n")

        self.finalize()

        item = self.led.item("x", 5)
        run = self.led.run(self.run_id)
        rejected = json.loads(self.led.get_kv("cline:free_rejected"))
        self.assertEqual((item["state"], item["attempts"]), ("ready", 0))
        self.assertEqual((run["stop_reason"], run["cost_usd"]), ("no_credit", 0.25))
        self.assertIn("a/free", rejected)
        self.assertNotIn("b/free", rejected)

    def test_credit_alert_fires_once_after_a_day_and_recovery_pings_once(self):
        self.cfg["platforms"]["cline-free"].pop("free_models_url")   # pinned-model credit path
        self.led.set_kv("credit_state:cline-free", json.dumps({
            "since": iso(NOW - timedelta(hours=24)), "failures": 4,
            "balance": "$-0.07", "alerted": False}))
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"type": "error", "message": "credits balance is $-0.07"}) + "\n")
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        self.assertEqual(ping.call_count, 1)
        self.assertIn("still retrying every 24h", ping.call_args.args[1])
        self.assertEqual(len(self.led.q("SELECT kind FROM events WHERE kind='credit_exhausted'")), 1)
        # A successful startup clears the hold and emits exactly one recovery ping.
        self.run_id = self.led.create_run(project="x", number=5, role="build",
                                          platform="cline-free", epoch=2, status="running")
        self.run.update(id=self.run_id, epoch=2)
        self.led.claim("x", 5, f"run:{self.run_id}", "auto", 60,
                       platform="cline-free", run_id=self.run_id)
        with open(self.log, "w") as fh:
            fh.write("## Manual steps for the owner\nNone\nSTATUS: DONE recovered\n")
        with mock.patch.object(self.ctx, "ping") as recovered:
            self.finalize()
        self.assertEqual(self.led.get_kv("credit_state:cline-free"), "{}")
        self.assertEqual(recovered.call_count, 2)  # recovery + normal DONE handoff
        self.assertTrue(any("credits recovered" in call.args[0] for call in recovered.call_args_list))

    def write_exit(self, code, when=NOW):
        with open(self.run["status_path"], "w") as fh:
            fh.write(str(code))
        os.utime(self.run["status_path"], (when.timestamp(), when.timestamp()))

    def test_successful_model_error_fix_ships_without_a_hold(self):
        self.write_exit(0)
        with open(self.log, "w") as fh:
            fh.write("Error: invalid model during an earlier retry\n")
            fh.write("## Manual steps for the owner\nNone\nSTATUS: DONE Fixed invalid model handling\n")
        self.finalize()
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        self.assertNotIn(router.HOLD, self.led.usage("cline-free"))

    def test_model_rejection_requires_failure_and_known_exit_time(self):
        log = {"model_unavailable": True}
        self.assertFalse(finalize._model_unavailable_fast(self.run, log, 1, None))
        self.write_exit(1)
        for code, ok, verb in ((0, None, None), (1, True, None), (1, None, "DONE")):
            with self.subTest(code=code, ok=ok, verb=verb):
                self.assertFalse(finalize._model_unavailable_fast(
                    self.run, {**log, "ok": ok}, code, verb))
        for seconds, expected in ((-1, False), (119, True), (120, False), (121, False)):
            self.write_exit(1, NOW + timedelta(seconds=seconds))
            self.assertEqual(finalize._model_unavailable_fast(self.run, log, 1, None), expected)

    def test_model_rejection_within_two_minutes_holds_without_spending_an_attempt(self):
        """Issue #420: a fast model-rejection error is excluded, not a failed
        attempt — the item's attempts/esc_fails are untouched, and the variant
        goes on a 24h hold with its own ping instead."""
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"type": "error",
                                 "error": {"message": "model not found: bogus-model"}}) + "\n")
        # Exit at 90s, only observed at 130s.
        self.run["started_at"] = iso(NOW - timedelta(seconds=130))
        self.write_exit(1, NOW - timedelta(seconds=40))
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["attempts"], 0)
        self.assertEqual(item["esc_fails"], 0)
        ping.assert_called_once()
        self.assertIn("rejected its configured model", ping.call_args.args[1])
        self.assertTrue(model_availability.blocked(self.led, "cline-free", self.cfg["platforms"]["cline-free"]))

    def test_codex_named_model_rejection_does_not_spend_attempts(self):
        self.run["platform"] = "codex"
        self.write_exit(1)
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"type": "turn.failed",
                                 "error": {"message": "Model 'foo' is not supported"}}) + "\n")
        with mock.patch.object(self.ctx, "ping") as ping:
            self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual((item["attempts"], item["esc_fails"]), (0, 0))
        self.assertTrue(model_availability.blocked(self.led, "codex", self.cfg["platforms"]["codex"]))
        ping.assert_called_once()

    def test_model_rejection_past_the_grace_period_is_a_normal_attempt(self):
        """A model that ran a while before erroring is a different problem —
        it must not spend the 24h hold on what might be a mid-run fluke."""
        self.run["started_at"] = iso(NOW - timedelta(minutes=5))
        self.write_exit(1)
        with open(self.log, "w") as fh:
            fh.write(json.dumps({"type": "error",
                                 "error": {"message": "model not found: bogus-model"}}) + "\n")
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["attempts"], 1)
        self.assertNotIn(router.HOLD, self.led.usage("cline-free"))

    def test_sort_waiting_does_not_increment_attempts_or_fail(self):
        from mahler import waits
        self.led.upsert_item("x", 5, state="working", attempts=2, esc_tier=0, sorted_at=None)
        self.run["role"] = "sort"
        self.led.update_run(self.run_id, role="sort")
        with open(self.log, "w") as fh:
            fh.write("STATUS: waiting Conductor must write comments\n")
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "waiting")
        self.assertEqual(item["attempts"], 2)
        wait_rec = waits.load(self.led, "x", 5)
        self.assertIsNotNone(wait_rec)
        self.assertEqual(wait_rec["cause"], "other")
        self.assertEqual(wait_rec["resume"], "inbox")
        self.assertIn("Conductor must write comments", wait_rec["reason"])

    def test_sort_waiting_consecutive_runs_carries_backoff_and_since(self):
        from mahler import waits
        self.led.upsert_item("x", 5, state="working", attempts=0, esc_tier=0, sorted_at=None)
        self.run["role"] = "sort"
        self.led.update_run(self.run_id, role="sort")
        with open(self.log, "w") as fh:
            fh.write("STATUS: waiting First wait\n")
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "waiting")
        rec1 = waits.load(self.led, "x", 5)
        self.assertEqual(rec1["checks"], 0)
        since1 = rec1["since"]

        # Run again and end waiting a second time
        self.run_id = self.led.create_run(project="x", number=5, role="sort",
                                          platform="cline-free", epoch=2, status="running")
        self.run.update(id=self.run_id, epoch=2)
        with open(self.log, "w") as fh:
            fh.write("STATUS: waiting Second wait\n")
        self.finalize()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "waiting")
        self.assertEqual(item["attempts"], 0)
        rec2 = waits.load(self.led, "x", 5)
        self.assertEqual(rec2["since"], since1)
        self.assertEqual(rec2["checks"], 1)

    def test_delayed_finalization_records_process_exit_time(self):
        Path(self.log).write_text("## Manual steps for the owner\nNone\nSTATUS: DONE completed task\n")
        exit_time = NOW + timedelta(minutes=5)
        Path(self.run["status_path"]).write_text("0\n")
        os.utime(self.run["status_path"], (exit_time.timestamp(), exit_time.timestamp()))
        later = NOW + timedelta(days=1)
        self.led.clock = lambda: later
        self.finalize()
        run_rec = self.led.run(self.run_id)
        self.assertEqual(run_rec["ended_at"], iso(exit_time))
        self.assertEqual(run_rec["actual_mins"], 5.0)

    def test_exit_timestamp_fallback_when_missing_pre_start_or_future(self):
        later = NOW + timedelta(days=1)
        cases = (
            ("missing", None),
            ("pre_start", NOW - timedelta(minutes=5)),
            ("future", later + timedelta(minutes=5)),
            ("unreadable", "unreadable"),
        )
        for name, mtime in cases:
            with self.subTest(case=name):
                self.led.clock = lambda: NOW
                run_id = self.led.create_run(project="x", number=5, role="build",
                                             platform="cline-free", epoch=1, status="running",
                                             started_at=iso(NOW))
                self.led.claim("x", 5, f"run:{run_id}", "auto",
                               self.cfg["defaults"]["auto_lease_minutes"],
                               platform="cline-free", run_id=run_id)
                run = dict(self.run, id=run_id, started_at=iso(NOW),
                           status_path=os.path.join(self.tmp, f"exit_{name}"))
                Path(self.log).write_text("STATUS: DONE\n")
                if mtime == "unreadable":
                    Path(run["status_path"]).write_text("0\n")
                elif mtime is not None:
                    Path(run["status_path"]).write_text("0\n")
                    os.utime(run["status_path"], (mtime.timestamp(), mtime.timestamp()))
                elif os.path.exists(run["status_path"]):
                    os.unlink(run["status_path"])
                self.led.clock = lambda: later
                saved = {"ref": "mahler/snapshot/5-run7", "sha": "abc123", "ahead": 1, "stat": None}
                orig_stat = os.stat
                def fake_stat(p, *args, **kwargs):
                    if name == "unreadable" and str(p) == run["status_path"]:
                        raise OSError("stat failed")
                    return orig_stat(p, *args, **kwargs)

                with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                        mock.patch.object(os, "stat", side_effect=fake_stat), \
                        mock.patch.object(runner, "snapshot", return_value=saved), \
                        mock.patch.object(runner, "remove_worktree"):
                    finalize.finalize(self.ctx, run)
                run_rec = self.led.run(run_id)
                self.assertEqual(run_rec["ended_at"], iso(later))
                self.assertEqual(run_rec["actual_mins"], round((later - NOW).total_seconds() / 60.0, 2))

    def test_delayed_finalization_setup_failure_records_process_exit_time(self):
        exit_time = NOW + timedelta(minutes=5)
        Path(self.run["status_path"]).write_text("97\n")
        os.utime(self.run["status_path"], (exit_time.timestamp(), exit_time.timestamp()))
        later = NOW + timedelta(days=1)
        self.led.clock = lambda: later
        with mock.patch.object(self.ctx, "ping"), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)
        run_rec = self.led.run(self.run_id)
        self.assertEqual(run_rec["ended_at"], iso(exit_time))
        self.assertEqual(run_rec["actual_mins"], 5.0)

    def test_resolve_ended_at_boundaries_and_corrupt_inputs(self):
        later = NOW + timedelta(days=1)
        self.led.clock = lambda: later

        # Missing status_path
        self.assertEqual(finalize._resolve_ended_at(self.led, {"started_at": iso(NOW)}), later)

        # Missing started_at
        status_file = os.path.join(self.tmp, "exit_boundary")
        Path(status_file).write_text("0\n")
        self.assertEqual(finalize._resolve_ended_at(self.led, {"status_path": status_file}), later)

        # Corrupt started_at
        self.assertEqual(finalize._resolve_ended_at(self.led, {"started_at": "not-a-date", "status_path": status_file}), later)

        # Exact boundary: exit_dt == started
        os.utime(status_file, (NOW.timestamp(), NOW.timestamp()))
        resolved = finalize._resolve_ended_at(self.led, {"started_at": iso(NOW), "status_path": status_file})
        self.assertEqual(resolved, NOW)

        # Exact boundary: exit_dt == now
        os.utime(status_file, (later.timestamp(), later.timestamp()))
        resolved = finalize._resolve_ended_at(self.led, {"started_at": iso(NOW), "status_path": status_file})
        self.assertEqual(resolved, later)






class ResumeNudgeTests(unittest.TestCase):
    """Free builder resume tests (mahler#426): shared env, stdin redirection,
    2-resume cap, network error resumption, and kilo session-not-found fallback."""

    def setUp(self):
        from types import SimpleNamespace
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["accounts"]["work"] = {"env": {"GH_CONFIG_DIR": "~/.gh-work"}}
        self.cfg["projects"]["x"] = {
            "path": self.tmp, "repo": "x/y", "base": "main",
            "account": "work", "link": [], "run_timeout_minutes": 60,
            "worktree_root": self.tmp,
        }
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.led.upsert_item("x", 5, state="working", priority=2, sorted_at=iso(NOW))
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.gh = FakeGH()
        self.runs_dir = os.path.join(self.tmp, "runs")
        self.patch_runs = mock.patch.object(config, "RUNS_DIR", self.runs_dir)
        self.patch_runs.start()
        self.addCleanup(self.patch_runs.stop)

    def _make_run(self, platform="cline-free", nudged=0, role="build"):
        run_id = self.led.create_run(project="x", number=5, role=role,
                                     platform=platform, epoch=3, status="running")
        self.led.update_run(run_id, nudged=nudged)
        self.led.claim("x", 5, f"run:{run_id}", "auto",
                       self.cfg["defaults"]["auto_lease_minutes"],
                       platform=platform, run_id=run_id)
        epoch = self.led.lease("x", 5)["epoch"]
        self.led.update_run(run_id, epoch=epoch)
        run_dir = os.path.join(self.runs_dir, str(run_id))
        os.makedirs(run_dir, exist_ok=True)
        log_path = os.path.join(run_dir, "agent.log")
        status_path = os.path.join(run_dir, "exit")
        run = {"id": run_id, "project": "x", "number": 5, "role": role,
               "platform": platform, "epoch": epoch, "pid": None,
               "worktree": os.path.join(self.tmp, "wt"), "branch": "mahler/5-x",
               "log_path": log_path, "status_path": status_path,
               "started_at": iso(NOW), "stop_reason": None, "nudged": nudged}
        return run, run_id, log_path, status_path

    def test_orphaned_cline_session_lookup_is_removed(self):
        self.assertFalse(hasattr(finalize, "_cline_session_id"))

    def test_cline_continuation_uses_resume_file_without_history(self):
        run, run_id, log_path, status_path = self._make_run()
        Path(status_path).write_text("0\n")
        env = {"MAHLER_RUN_ID": str(run_id)}
        argv = ["cline", "--json", "resume prompt"]
        with mock.patch("subprocess.run") as command, \
                mock.patch.object(finalize.platforms, "resume_argv_for", return_value=argv) as resume, \
                mock.patch.object(runner, "run_env", return_value=env), \
                mock.patch.object(runner, "spawn", return_value=777) as spawn:
            self.assertTrue(finalize._try_cline_nudge(
                self.ctx, run, "cline", {"ok": True, "session_id": "old-session"},
                self.ctx.policy("x")))

        command.assert_not_called()
        resume_file = Path(self.runs_dir) / str(run_id) / "resume-1.md"
        prompt_text = resume_file.read_text()
        self.assertIn("Carry on with the next step", prompt_text)
        resume.assert_called_once_with(
            self.cfg["platforms"]["cline-free"], prompt_text, run["worktree"],
            "build", 60, session_id=None)
        spawn.assert_called_once_with(
            argv, run["worktree"], log_path, status_path, env=env,
            append=True, stdin_path=str(resume_file))
        updated = self.led.run(run_id)
        self.assertEqual((updated["nudged"], updated["status"], updated["pid"]),
                         (1, "running", 777))

    def test_cline_nudge_mints_role_scoped_permissions(self):
        from mahler import github_app
        for role, issues in (("build", "read"), ("fix", "read"),
                             ("review", "read"), ("sort", "write")):
            with self.subTest(role=role):
                run, run_id, log_path, status_path = self._make_run(role=role)
                Path(status_path).write_text("0\n")
                app = github_app.Installation(
                    123, 456, "/unused", Path(self.tmp) / "cache" / role)
                response = io.BytesIO(json.dumps({
                    "token": "scoped-test-token", "expires_at": "2099-01-01T00:00:00Z",
                }).encode())
                with mock.patch.object(config, "project_github_app", return_value=app), \
                        mock.patch.object(app, "_jwt", return_value="test-jwt"), \
                        mock.patch.object(app, "token", wraps=app.token) as token, \
                        mock.patch.object(github_app.urllib.request, "urlopen", return_value=response) as http, \
                        mock.patch.object(runner, "fence_hooks", return_value="/hooks"), \
                        mock.patch.object(finalize.platforms, "resume_argv_for", return_value=["cline"]), \
                        mock.patch.object(runner, "spawn", return_value=777) as spawn:
                    self.assertTrue(finalize._try_cline_nudge(
                        self.ctx, run, "cline", {"ok": True, "session_id": "s"},
                        self.ctx.policy("x")))
                expected = {**github_app.AGENT_PERMISSIONS, "issues": issues}
                token.assert_called_once_with(
                    repository="y", permissions=None if role == "sort" else expected)
                http.assert_called_once()
                payload = json.loads(http.call_args.args[0].data)
                self.assertEqual(payload, {"repositories": ["y"], "permissions": expected})
                if role != "sort":
                    self.assertNotIn("write", payload["permissions"].values())
                self.assertEqual(spawn.call_args.kwargs["env"]["GH_TOKEN"], "scoped-test-token")

    def test_resume_env_includes_fence_epoch_and_gh_overlay(self):
        run, run_id, log_path, status_path = self._make_run("cline-free", nudged=0)
        with open(log_path, "w") as fh:
            fh.write(json.dumps({"type": "run_result", "text": "partial work",
                                 "finishReason": "completed"}) + "\n")
        with open(status_path, "w") as fh:
            fh.write("0\n")

        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "commits_ahead", return_value=0), \
                mock.patch.object(runner, "fence_hooks", return_value="/runs/hooks"), \
                mock.patch.object(runner, "spawn", return_value=777) as spawn:
            finalize.finalize(self.ctx, run)

        spawn.assert_called_once()
        env = spawn.call_args.kwargs["env"]
        claimed_epoch = self.led.lease("x", 5)["epoch"]
        self.assertEqual(env["MAHLER_EPOCH"], str(claimed_epoch))
        self.assertEqual(env["MAHLER_RUN_ID"], str(run_id))
        self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "core.hooksPath")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "/runs/hooks")
        self.assertEqual(env["GH_CONFIG_DIR"], os.path.expanduser("~/.gh-work"))
        self.assertEqual(self.led.run(run_id)["nudged"], 1)

    def test_two_resume_cap(self):
        # 1st resume: nudged 0 -> 1
        run, run_id, log_path, status_path = self._make_run("cline-free", nudged=0)
        with open(log_path, "w") as fh:
            fh.write(json.dumps({"type": "run_result", "text": "partial", "finishReason": "completed"}) + "\n")
        with open(status_path, "w") as fh:
            fh.write("0\n")
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "fence_hooks", return_value="/hooks"), \
                mock.patch.object(runner, "spawn", return_value=101):
            finalize.finalize(self.ctx, run)
        self.assertEqual(self.led.run(run_id)["status"], "running")
        self.assertEqual(self.led.run(run_id)["nudged"], 1)

        # 2nd resume: nudged 1 -> 2
        run["nudged"] = 1
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "fence_hooks", return_value="/hooks"), \
                mock.patch.object(runner, "spawn", return_value=102):
            finalize.finalize(self.ctx, run)
        self.assertEqual(self.led.run(run_id)["status"], "running")
        self.assertEqual(self.led.run(run_id)["nudged"], 2)

        # 3rd attempt: nudged 2 -> capped, does not resume
        run["nudged"] = 2
        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "spawn") as spawn:
            finalize.finalize(self.ctx, run)
        spawn.assert_not_called()
        self.assertEqual(self.led.run(run_id)["status"], "ended")
        self.assertEqual(self.led.item("x", 5)["attempts"], 1)

    def test_network_error_resumes_cline_on_exit_1(self):
        run, run_id, log_path, status_path = self._make_run("cline-free", nudged=0)
        with open(log_path, "w") as fh:
            fh.write(json.dumps({"type": "error", "message": "Network connection lost"}) + "\n")
        with open(status_path, "w") as fh:
            fh.write("1\n")

        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "fence_hooks", return_value="/hooks"), \
                mock.patch.object(runner, "spawn", return_value=201) as spawn:
            finalize.finalize(self.ctx, run)
        spawn.assert_called_once()
        self.assertEqual(self.led.run(run_id)["status"], "running")
        self.assertEqual(self.led.run(run_id)["nudged"], 1)

    def test_network_error_resumes_kilo_on_exit_1(self):
        self.enterContext(mock.patch.dict(os.environ, {"HOME": self.tmp}))
        run, run_id, log_path, status_path = self._make_run("kilo", nudged=0)
        with open(log_path, "w") as fh:
            fh.write(json.dumps({"type": "step_start", "sessionID": "ses_kilo999",
                                 "part": {"type": "step-start"}}) + "\n")
            fh.write(json.dumps({"type": "error", "sessionID": "ses_kilo999",
                                 "error": {"message": "The socket connection was closed unexpectedly"}}) + "\n")
        with open(status_path, "w") as fh:
            fh.write("1\n")

        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "fence_hooks", return_value="/hooks"), \
                mock.patch.object(runner, "spawn", return_value=202) as spawn:
            finalize.finalize(self.ctx, run)
        spawn.assert_called_once()
        argv = spawn.call_args.args[0]
        self.assertIn("--session", argv)
        self.assertEqual(argv[argv.index("--session") + 1], "ses_kilo999")
        self.assertEqual(self.led.run(run_id)["session_id"], "ses_kilo999")
        self.assertEqual(self.led.run(run_id)["status"], "running")

    def test_kilo_session_not_found_uses_fresh_run_fallback(self):
        self.enterContext(mock.patch.dict(os.environ, {"HOME": self.tmp}))
        run, run_id, log_path, status_path = self._make_run("kilo", nudged=0)
        with open(log_path, "w") as fh:
            fh.write(json.dumps({"type": "step_start", "sessionID": "ses_stale",
                                 "part": {"type": "step-start"}}) + "\n")
            fh.write(json.dumps({"type": "error", "error": {"message": "Error: Session not found"}}) + "\n")
        with open(status_path, "w") as fh:
            fh.write("1\n")

        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "fence_hooks", return_value="/hooks"), \
                mock.patch.object(runner, "spawn", return_value=203) as spawn:
            finalize.finalize(self.ctx, run)
        spawn.assert_called_once()
        argv = spawn.call_args.args[0]
        self.assertNotIn("--session", argv)
        self.assertIn("--dir", argv)
        self.assertEqual(self.led.run(run_id)["status"], "running")

    def test_quota_error_does_not_resume(self):
        run, run_id, log_path, status_path = self._make_run("cline-free", nudged=0)
        with open(log_path, "w") as fh:
            fh.write(json.dumps({"type": "run_result", "finishReason": "error",
                                 "text": "rate limit exceeded: 429"}) + "\n")
        with open(status_path, "w") as fh:
            fh.write("1\n")

        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "spawn") as spawn:
            finalize.finalize(self.ctx, run)
        spawn.assert_not_called()
        self.assertEqual(self.led.run(run_id)["status"], "ended")
        self.assertEqual(self.led.run(run_id)["stop_reason"], "quota")

    def test_resume_writes_prompt_file_with_stdin_redirection(self):
        run, run_id, log_path, status_path = self._make_run("cline-free", nudged=0)
        with open(log_path, "w") as fh:
            fh.write(json.dumps({"type": "run_result", "text": "stop", "finishReason": "completed"}) + "\n")
        with open(status_path, "w") as fh:
            fh.write("0\n")

        with mock.patch.object(self.ctx, "gh", return_value=self.gh), \
                mock.patch.object(runner, "snapshot", return_value=None), \
                mock.patch.object(runner, "remove_worktree"), \
                mock.patch.object(runner, "fence_hooks", return_value="/hooks"), \
                mock.patch.object(runner, "spawn", return_value=204) as spawn:
            finalize.finalize(self.ctx, run)

        spawn.assert_called_once()
        stdin_path = spawn.call_args.kwargs["stdin_path"]
        expected_path = os.path.join(self.runs_dir, str(run_id), "resume-1.md")
        self.assertEqual(stdin_path, expected_path)
        self.assertTrue(os.path.isfile(expected_path))
        with open(expected_path) as fh:
            prompt_content = fh.read()
        self.assertIn("You stopped before finishing. Carry on with the next step of your instructions, and end with the STATUS line.", prompt_content)
        self.assertIn("commit it locally", prompt_content)
        self.assertIn("the conductor snapshots and pushes", prompt_content.lower())
        self.assertNotIn("push it", prompt_content.lower())


class FinalizeConductorPushTests(unittest.TestCase):
    """DESIGN D18 / D47 / mahler#1144: local commits from DONE/YIELDED runs are
    snapshotted and pushed by the conductor; stale runs observe the epoch fence."""

    def setUp(self):
        from types import SimpleNamespace
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"] = {"x": {"repo": "mkny13/x", "path": os.path.join(self.tmp, "repo"), "base": "main"}}
        self.cfg["platforms"] = {"claude": {"kind": "claude", "account": "personal"}}
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.led.upsert_item("x", 5, title="Task", state="working", branch=None)
        self.gh = FakeGH()
        self.gh.repo = "mkny13/x"
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.ctx.gh = lambda project: self.gh

        self.run_id = self.led.create_run(project="x", number=5, role="build",
                                          platform="claude", epoch=1, status="running")
        self.led.claim("x", 5, f"run:{self.run_id}", "auto", 10,
                       platform="claude", run_id=self.run_id)
        self.log_path = os.path.join(self.tmp, "agent.log")
        self.run = {"id": self.run_id, "project": "x", "number": 5, "role": "build",
                    "platform": "claude", "epoch": 1, "pid": None,
                    "worktree": os.path.join(self.tmp, "wt"), "branch": "mahler/5-x",
                    "log_path": self.log_path, "status_path": os.path.join(self.tmp, "exit"),
                    "started_at": iso(NOW), "stop_reason": None}
        os.makedirs(self.run["worktree"], exist_ok=True)

    def test_locally_committed_done_run_snapshotted_for_conductor_push(self):
        Path(self.log_path).write_text("## Manual steps for the owner\nNone\nSTATUS: DONE all done\n")
        saved = {"ref": "mahler/snapshot/5-run1", "sha": "abc123456", "ahead": 2, "stat": "2 files"}
        with mock.patch.object(runner, "snapshot", return_value=saved) as mock_snap, \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)

        mock_snap.assert_called_once()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "verifying")
        self.assertEqual(item["branch"], "mahler/snapshot/5-run1")

        # Conductor ship pushes the branch from the snapshot
        from mahler import ship
        with mock.patch.object(self.gh, "push_branch", return_value="abc123456") as mock_push, \
                mock.patch.object(self.gh, "pr_create", return_value=12):
            ship._ship_item(self.ctx, "x", self.led.item("x", 5))
            mock_push.assert_called_once_with(
                self.cfg["projects"]["x"]["path"], "mahler/5-task", "mahler/snapshot/5-run1")

    def test_done_run_carries_structured_pr_body_content_to_conductor(self):
        Path(self.log_path).write_text("## Manual steps for the owner\nNone\nSTATUS: DONE all done\n")
        body_section = "## Existing tests changed (and why)\n- test_old.py: updated coverage"
        Path(self.tmp, "pr-body.md").write_text(body_section)
        saved = {"ref": "mahler/snapshot/5-run1", "sha": "abc123456", "ahead": 2, "stat": "2 files"}
        with mock.patch.object(runner, "snapshot", return_value=saved), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)

        self.assertEqual(self.led.get_kv("pr-body:x#5"), body_section)

    def test_agent_steps_reach_the_pr_with_and_without_a_body_file(self):
        from mahler import ship
        saved = {"ref": "mahler/snapshot/5-run1", "sha": "abc123456", "ahead": 2, "stat": "2 files"}
        for body in ("## Evidence\nran it", None):
            with self.subTest(body=body):
                self.setUp()
                Path(self.log_path).write_text(
                    "## Manual steps for the owner\nNone\n\n"
                    "## Post-merge steps for an agent\n1. Restart the job\n\n"
                    "STATUS: DONE all done\n")
                if body:
                    Path(self.tmp, "pr-body.md").write_text(body)
                with mock.patch.object(runner, "snapshot", return_value=saved), \
                        mock.patch.object(runner, "remove_worktree"):
                    finalize.finalize(self.ctx, self.run)
                with mock.patch.object(self.gh, "push_branch", return_value="abc123456"), \
                        mock.patch.object(self.gh, "pr_create", return_value=12) as create:
                    ship._ship_item(self.ctx, "x", self.led.item("x", 5))
                opened = create.call_args.args[3]
                self.assertIn("## Post-merge steps for an agent\n1. Restart the job", opened)
                self.assertEqual(opened.count("## Post-merge steps for an agent"), 1)
                self.assertIn("## Manual steps for the owner\nNone", opened)
                if body:
                    self.assertIn(body, opened)

    def test_pr_body_content_is_redacted(self):
        from mahler import redact
        registered = "registered-secret-value-123"
        redact.register(registered)
        self.addCleanup(redact._REGISTERED.discard, registered)
        ghp = "ghp_" + "a" * 36
        Path(self.log_path).write_text("## Manual steps for the owner\nNone\nSTATUS: DONE all done\n")
        Path(self.tmp, "pr-body.md").write_text(f"## Evidence\n{ghp} and {registered}")
        saved = {"ref": "mahler/snapshot/5-run1", "sha": "abc123456", "ahead": 2, "stat": "2 files"}
        with mock.patch.object(runner, "snapshot", return_value=saved), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)
        stored = self.led.get_kv("pr-body:x#5")
        self.assertNotIn(ghp, stored)
        self.assertNotIn(registered, stored)
        self.assertIn(redact.MARK, stored)

    def test_locally_committed_yielded_run_snapshotted_for_conductor_push(self):
        Path(self.log_path).write_text("STATUS: YIELDED checkpoint\n")
        self.run["yield_at"] = iso(NOW)
        saved = {"ref": "mahler/snapshot/5-run1", "sha": "abc123456", "ahead": 1, "stat": "1 file"}
        with mock.patch.object(runner, "snapshot", return_value=saved) as mock_snap, \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)

        mock_snap.assert_called_once()
        item = self.led.item("x", 5)
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["branch"], "mahler/snapshot/5-run1")

    def test_stale_run_observes_epoch_fence_on_finalize(self):
        Path(self.log_path).write_text("## Manual steps for the owner\nNone\nSTATUS: DONE all done\n")
        saved = {"ref": "mahler/snapshot/5-run1", "sha": "abc123456", "ahead": 2, "stat": "2 files"}
        # Supersede the epoch via a newer claim
        self.led.claim("x", 5, "session:human", "interactive", 30)
        with mock.patch.object(runner, "snapshot", return_value=saved), \
                mock.patch.object(runner, "remove_worktree"):
            finalize.finalize(self.ctx, self.run)

        item = self.led.item("x", 5)
        # Item state and branch were not overwritten by the stale run
        self.assertNotEqual(item["branch"], "mahler/snapshot/5-run1")
        self.assertNotEqual(item["state"], "verifying")


if __name__ == "__main__":
    unittest.main()


class StagedHandoffTests(unittest.TestCase):
    """mahler#2361, end to end on isolated repositories: a run leaves one version staged
    and another in its files, ends without shipping, its worktree is removed, and the
    next run gets both back."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t = self.tmp = tmp.name
        self.remote, self.repo = os.path.join(t, "remote.git"), os.path.join(t, "repo")
        sh(t, "git", "init", "-q", "--bare", "-b", "main", self.remote)
        sh(t, "git", "clone", "-q", self.remote, self.repo)
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            sh(self.repo, "git", "config", k, v)
        Path(self.repo, "a.txt").write_text("base\n")
        self.push_base("init")
        self.enterContext(mock.patch.object(config, "RUNS_DIR", os.path.join(t, "runs")))
        self.enterContext(mock.patch.object(finalize, "SNAPSHOT_RETRY_DELAY", 0))
        self.cfg = copy.deepcopy(config.DEFAULTS)
        self.cfg["projects"] = {"x": {"repo": "x/y", "path": self.repo, "base": "main",
                                      "worktree_root": os.path.join(t, "worktrees")}}
        self.cfg["platforms"] = {"claude": {"kind": "claude", "account": "personal"}}
        self.led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(self.led.close)
        self.led.upsert_item("x", 5, title="Task", state="ready", sorted_at=iso(NOW))
        self.gh = FakeGH()
        self.ctx = scheduler.Ctx(self.cfg, self.led, dry_run=False)
        self.ctx.gh = lambda project: self.gh
        self.ping = self.enterContext(mock.patch.object(self.ctx, "ping"))

    def push_base(self, message):
        sh(self.repo, "git", "add", "-A")
        sh(self.repo, "git", "commit", "-qm", message)
        sh(self.repo, "git", "push", "-q", "origin", "main")

    def launch(self, role="build"):
        """A run that got as far as a prepared worktree. -> its row, as finalize gets it."""
        run_id = self.led.create_run(project="x", number=5, role=role, platform="claude",
                                     epoch=0, status="running")
        lease, info = self.led.claim("x", 5, f"run:{run_id}", "auto", 10, platform="claude",
                                     run_id=run_id)
        self.assertIsNotNone(lease, info)
        prep = runner.prepare(self.ctx, "x", self.led.item("x", 5), role, "claude", run_id)
        self.led.set_kv(f"launch_head:{run_id}", prep["head_sha"])
        self.led.update_run(run_id, epoch=lease["epoch"], worktree=prep["worktree"],
                            branch=prep["branch"], started_at=iso(NOW),
                            log_path=os.path.join(prep["run_dir"], "agent.log"),
                            status_path=os.path.join(prep["run_dir"], "exit"))
        self.led.set_state("x", 5, "working", "test run")
        return self.led.run(run_id)

    def leave(self, run, staged, working):
        path = Path(run["worktree"], "a.txt")
        path.write_text(staged)
        sh(run["worktree"], "git", "add", "a.txt")
        path.write_text(working)

    def end(self, run, text="STATUS: BLOCKED cannot go on\n", stop=None, code="0"):
        Path(run["log_path"]).write_text(text)
        Path(run["status_path"]).write_text(code)
        if stop:
            self.led.update_run(run["id"], stop_reason=stop)
        finalize.finalize(self.ctx, self.led.run(run["id"]))
        self.assertEqual(self.led.run(run["id"])["status"], "ended")

    def record(self):
        return json.loads(self.led.get_kv("handoff_index:x#5") or "null")

    def branches(self):
        return sh(self.remote, "git", "for-each-ref", "--format=%(refname:short)",
                  "refs/heads/mahler/snapshot/").split()

    def assert_versions(self, run, staged, working):
        self.assertEqual(sh(run["worktree"], "git", "show", ":a.txt"), staged.strip())
        self.assertEqual(Path(run["worktree"], "a.txt").read_text(), working)

    def test_staged_only_work_survives_every_unfinished_ending(self):
        for text, stop in (("STATUS: BLOCKED cannot go on\n", None), ("", "quota"),
                           ("STATUS: YIELDED handing over\n", "preempted")):
            with self.subTest(text=text, stop=stop):
                self.setUp()
                run = self.launch()
                self.leave(run, "staged\n", "base\n")
                self.end(run, text, stop)
                self.assertFalse(os.path.exists(run["worktree"]))
                item = self.led.item("x", 5)
                self.assertEqual((item["state"], item["branch"]), ("ready", None))
                ref = f"mahler/snapshot/5-run{run['id']}-index"
                self.assertEqual(self.record(), {
                    "ref": ref, "work_sha": sh(self.repo, "git", "rev-parse", "origin/main")})
                self.assertEqual(self.branches(), [ref])
                self.assertIn(ref, self.gh.comments[-1])
                self.assertNotIn("Work saved", self.gh.comments[-1])
                self.assertIsNone(self.led.get_kv(f"quota-head:{run['id']}"))
                if stop == "preempted":
                    self.assertIn(ref, self.ping.call_args.args[1])
                self.assert_versions(self.launch(), "staged\n", "base\n")

    def test_both_versions_survive_cleanup_and_a_moved_base(self):
        run = self.launch()
        self.leave(run, "staged\n", "working\n")
        self.end(run)
        self.assertFalse(os.path.exists(run["worktree"]))
        ref = f"mahler/snapshot/5-run{run['id']}"
        self.assertEqual(self.led.item("x", 5)["branch"], ref)
        self.assertEqual(self.record()["ref"], f"{ref}-index")
        self.assertEqual(self.record()["work_sha"], sh(self.remote, "git", "rev-parse", ref))
        for part in (f"Work saved: `{ref}`", f"Staged changes saved: `{ref}-index`"):
            self.assertIn(part, self.gh.comments[-1])
        Path(self.repo, "b.txt").write_text("someone else\n")
        self.push_base("base moves")
        following = self.launch()
        self.assert_versions(following, "staged\n", "working\n")
        # It settles on one version, so there is no staged version left to hand on.
        sh(following["worktree"], "git", "add", "-A")
        self.end(following)
        self.assertIsNone(self.record())
        self.assert_versions(self.launch(), "working\n", "working\n")

    def test_done_with_only_staged_work_retries_instead_of_shipping(self):
        run = self.launch()
        self.leave(run, "staged\n", "base\n")
        self.end(run, "## Manual steps for the owner\nNone\nSTATUS: DONE finished\n")
        item = self.led.item("x", 5)
        self.assertEqual((item["state"], item["branch"], item["attempts"]), ("ready", None, 1))
        self.assertEqual(no_change.read(self.led, "x", 5), {})
        self.assertIsNone(self.led.get_kv("no_work_done:x#5"))
        self.assertFalse(os.path.exists(run["worktree"]))
        self.assert_versions(self.launch(), "staged\n", "base\n")

    def test_staged_only_work_never_starts_the_verify_fallback(self):
        self.cfg["projects"]["x"]["verify"] = "true"
        run = self.launch()
        self.leave(run, "staged\n", "base\n")
        with mock.patch.object(runner, "start_verify_in_worktree") as verify:
            self.end(run, "no status line\n")
        verify.assert_not_called()
        self.assertEqual(self.led.item("x", 5)["state"], "ready")
        self.assertIsNotNone(self.record())

    def test_errored_run_does_not_pass_off_a_recovered_index_as_its_work(self):
        """mahler#1485: the index it was given makes the worktree dirty from the start."""
        for change in (None, "index", "files"):
            with self.subTest(change=change):
                self.setUp()
                first = self.launch()
                self.leave(first, "staged\n", "working\n")
                self.end(first)
                self.cfg["projects"]["x"]["verify"] = "true"
                run = self.launch()
                self.assert_versions(run, "staged\n", "working\n")
                if change == "index":
                    self.leave(run, "staged again\n", "working\n")
                elif change == "files":
                    Path(run["worktree"], "new.txt").write_text("new\n")
                Path(run["log_path"]).write_text("boom\n")
                Path(run["status_path"]).write_text("1")
                with mock.patch.object(runner, "start_verify_in_worktree",
                                       return_value={"pid": None}) as verify:
                    finalize.finalize(self.ctx, self.led.run(run["id"]))
                self.assertEqual(verify.called, change is not None)

    def conflict(self, run):
        wt = run["worktree"]
        Path(wt, "a.txt").write_text("ours\n")
        sh(wt, "git", "commit", "-qam", "ours")
        sh(wt, "git", "checkout", "-q", "--detach", "origin/main")
        Path(wt, "a.txt").write_text("theirs\n")
        sh(wt, "git", "commit", "-qam", "theirs")
        theirs = sh(wt, "git", "rev-parse", "HEAD")
        sh(wt, "git", "checkout", "-q", run["branch"])
        with self.assertRaises(subprocess.CalledProcessError):
            sh(wt, "git", "merge", theirs)
        return sh(wt, "git", "ls-files", "-u")

    def test_unresolved_conflict_keeps_the_worktree_and_saves_the_files(self):
        run = self.launch()
        unmerged = self.conflict(run)
        self.assertTrue(unmerged)
        self.end(run)
        self.assertEqual(sh(run["worktree"], "git", "ls-files", "-u"), unmerged)
        ref = f"mahler/snapshot/5-run{run['id']}"
        self.assertEqual((self.led.item("x", 5)["branch"], self.branches()), (ref, [ref]))
        self.assertIsNone(self.record())
        self.assertIn(run["worktree"], self.gh.comments[-1])

    def swept(self, hours):
        """Worktrees the janitor would remove `hours` after the runs ended."""
        with mock.patch.object(self.led, "clock", lambda: NOW + timedelta(hours=hours)):
            return [wt for wt, *_ in janitor._stale_worktrees(self.ctx, self.ctx.policy("x"))]

    def test_worktree_kept_for_its_index_outlives_the_grace_period(self):
        """mahler#2444: nothing else holds the unmerged index, so it stays until the item
        is done. It does not stop the item from launching again meanwhile."""
        run = self.launch()
        self.conflict(run)
        self.end(run)
        self.assertEqual(self.swept(25), [])
        self.assertIsNone(self.led.get_kv("unpushed_worktree:x#5"))
        following = self.launch()
        self.end(following)
        self.assertFalse(os.path.exists(following["worktree"]))
        self.assertEqual(self.swept(24 * 30), [])
        self.led.set_state("x", 5, "done", "test")
        self.assertEqual(self.swept(25), [run["worktree"]])

    def test_kept_worktree_does_not_hide_later_work(self):
        """mahler#2444: it holds the item's branch, so later runs work under another name.
        Their replays must still reach the item's branch, or the next run would start
        from the old copy there and leave out what they committed."""
        def commit(run, name):
            Path(run["worktree"], name).write_text("work\n")
            sh(run["worktree"], "git", "add", name)
            sh(run["worktree"], "git", "commit", "-qm", name)
        for n in (1, 2, 3):
            run = self.launch()
            commit(run, f"work{n}.txt")
            if n == 2:
                self.conflict(run)
            self.end(run)
            self.assertEqual(os.path.exists(run["worktree"]), n == 2)
            Path(self.repo, f"base{n}.txt").write_text("someone else\n")
            self.push_base("base moves")
        run = self.launch()
        self.assertEqual(run["branch"], f"mahler/5-task-r{run['id']}")
        self.assertEqual(sorted(p.name for p in Path(run["worktree"]).glob("*[0-9].txt")),
                         [f"{who}{n}.txt" for who in ("base", "work") for n in (1, 2, 3)])
        self.assertEqual(sh(self.remote, "git", "for-each-ref", "--format=%(refname:short)",
                            "refs/heads/mahler/5-*"), "mahler/5-task")

    def test_stale_run_kept_for_its_index_outlives_the_grace_period(self):
        run = self.launch()
        self.conflict(run)
        self.led.release("x", 5, holder=f"run:{run['id']}")
        self.led.claim("x", 5, "session:abc", "interactive", 30)
        self.end(run)
        self.assertEqual(self.swept(25), [])

    def test_push_retry_that_cannot_save_the_index_outlives_the_grace_period(self):
        """mahler#2444: the retry pushes the files, which ends the unpushed-work record
        that had protected the worktree."""
        run = self.launch()
        unmerged = self.conflict(run)
        with mock.patch.object(runner, "snapshot", side_effect=runner.GitError("offline")):
            self.end(run, "## Manual steps for the owner\nNone\nSTATUS: DONE finished\n")
        self.assertIsNotNone(self.led.get_kv("unpushed_worktree:x#5"))
        self.assertEqual(self.swept(30), [])
        finalize.retry_unpushed(self.ctx, "x", self.led.item("x", 5))
        self.assertIsNone(self.led.get_kv("unpushed_worktree:x#5"))
        self.assertEqual(self.led.item("x", 5)["state"], "verifying")
        self.assertEqual(self.swept(30), [])
        self.assertEqual(sh(run["worktree"], "git", "ls-files", "-u"), unmerged)
        self.led.set_state("x", 5, "done", "test")
        self.assertEqual(self.swept(30), [run["worktree"]])

    def test_conflict_survives_the_verify_fallback_too(self):
        """The fallback finalizes the run again on a later tick, without a new snapshot."""
        self.cfg["projects"]["x"]["verify"] = "true"
        run = self.launch()
        unmerged = self.conflict(run)
        with mock.patch.object(runner, "start_verify_in_worktree", return_value={"pid": None}), \
                mock.patch.object(runner, "poll_verify_in_worktree", return_value=False):
            Path(run["log_path"]).write_text("no status line\n")
            Path(run["status_path"]).write_text("0")
            finalize.finalize(self.ctx, self.led.run(run["id"]))
            self.assertIsNotNone(self.led.get_kv(f"fallback_verify:{run['id']}"))
            self.end(run, "no status line\n")
        self.assertEqual(sh(run["worktree"], "git", "ls-files", "-u"), unmerged)

    def test_work_a_snapshot_missed_keeps_the_worktree(self):
        run = self.launch()
        self.leave(run, "staged\n", "base\n")
        with mock.patch.object(runner, "snapshot", return_value=None):
            self.end(run)
        self.assertEqual(sh(run["worktree"], "git", "show", ":a.txt"), "staged")

    def test_clean_unfinished_run_leaves_nothing_behind(self):
        run = self.launch()
        self.end(run)
        self.assertFalse(os.path.exists(run["worktree"]))
        self.assertEqual((self.branches(), self.record()), ([], None))
        self.assertIn("Nothing new to save.", self.gh.comments[-1])

    def test_stale_run_saves_its_versions_without_touching_the_record(self):
        run = self.launch()
        self.leave(run, "staged\n", "working\n")
        self.led.release("x", 5, holder=f"run:{run['id']}")
        self.led.claim("x", 5, "session:abc", "interactive", 30)
        self.led.set_kv("handoff_index:x#5", '{"ref": "theirs"}')
        self.end(run)
        self.assertEqual(self.record(), {"ref": "theirs"})
        self.assertIsNone(self.led.item("x", 5)["branch"])
        ref = f"mahler/snapshot/5-run{run['id']}"
        self.assertEqual(self.branches(), [ref, f"{ref}-index"])

    def fail_launch(self, stall):
        """A launch that dies after its worktree is prepared, or in the recovery itself."""
        real = runner.git

        def git(repo, *args, **kw):
            if stall and args[0] == "apply":
                raise runner._FsTimeout("apply", repo, 120)
            return real(repo, *args, **kw)
        last = self.led.last_run("x", 5, roles=("build",))["id"]
        with mock.patch.object(tick.prompt, "build", side_effect=RuntimeError("no prompt")), \
                mock.patch.object(tick.launch_health, "allowed", return_value=True), \
                mock.patch.object(runner, "git", side_effect=git), \
                mock.patch.object(runner, "launch") as launch:
            self.assertFalse(tick.start(self.ctx, "x", self.led.item("x", 5), "build", "claude"))
        launch.assert_not_called()
        failed = self.led.last_run("x", 5, roles=("build",))
        self.assertGreater(failed["id"], last)
        self.assertIn("apply" if stall else "no prompt", failed["outcome"])
        self.led.set_kv("wait:x#5", None)
        self.led.set_state("x", 5, "ready", "test")
        return failed

    def test_failed_launch_keeps_what_the_next_one_needs(self):
        """mahler#2444: a launch replays the saved work onto a moved base and pushes it
        before it can fail, so the next one starts from the replay. After a stall the
        failed worktree also still holds the item's branch."""
        for stall in (False, True):
            for moves in (0, 1, 2):
                with self.subTest(stall=stall, moves=moves):
                    self.setUp()
                    run = self.launch()
                    self.leave(run, "staged\n", "working\n")
                    self.end(run)
                    saved, branches = self.record(), self.branches()
                    for n in range(max(moves, 1)):
                        if moves:
                            Path(self.repo, f"b{n}.txt").write_text("someone else\n")
                            self.push_base("base moves")
                        failed = self.fail_launch(stall)
                        self.assertEqual(os.path.exists(os.path.join(
                            self.tmp, "worktrees", "x", f"5-run{failed['id']}")), stall)
                    record = self.record()
                    self.assertEqual(record.pop("replayed_sha", None), sh(
                        self.remote, "git", "rev-parse", "mahler/5-task") if moves else None)
                    self.assertEqual((record, self.branches()), (saved, branches))
                    following = self.launch()
                    self.assert_versions(following, "staged\n", "working\n")
                    # A run that then does nothing still hands both versions on.
                    self.end(following, "", "quota")
                    self.assertEqual(self.record()["ref"],
                                     f"mahler/snapshot/5-run{following['id']}-index")
                    self.assert_versions(self.launch(), "staged\n", "working\n")


class ReviewInconclusiveTests(unittest.TestCase):
    def ending(self, led, run_id, platform="kilo"):
        from types import SimpleNamespace
        states, pings = [], []
        e = SimpleNamespace(
            led=led, project="x", number=5, run={"id": run_id, "platform": platform},
            outcome="no status", set_state=lambda *a, **k: states.append((a, k)),
            ping=lambda *a, **k: pings.append(a))
        return e, states, pings

    def test_records_dedupes_and_escalates_on_third(self):
        import json
        from mahler import ship
        led = Ledger(":memory:")
        led.upsert_item("x", 5, title="t", state="verifying")
        key = finalize._review_kv_key("x", 5)
        kv = f"reviewinconclusive:x#5:sha1"
        for rid, expect in ((1, "verifying"), (1, "verifying"), (2, "verifying"), (3, "verifying"), (4, "waiting")):
            led.set_kv(key, json.dumps({"run_id": rid, "sha": "sha1"}))
            e, states, pings = self.ending(led, rid)
            finalize._review_inconclusive(e)
            if expect == "waiting":
                self.assertEqual(states, [])
                self.assertEqual(led.item("x", 5)["state"], "waiting")
                self.assertEqual(json.loads(led.get_kv("wait:x#5"))["cause"], "review_inconclusive")
            else:
                self.assertEqual(states[0][0][0], expect)
            self.assertEqual(pings, [])
        self.assertEqual([r["run_id"] for r in json.loads(led.get_kv(kv))], [1, 2, 3, 4])
        self.assertEqual(led.get_kv('reviewescalate:x#5:sha1'), '1')
        ctx = mock.Mock(led=led)
        self.assertEqual(ship._kv_json_list(led, kv)[0]["platform"], "kilo")
        self.assertEqual(ship._kv_json_list(led, "reviewinconclusive:x#5:sha2"), [])

    def test_replay_after_cap_keeps_waiting(self):
        import json
        led = Ledger(":memory:")
        led.upsert_item("x", 5, title="t", state="verifying")
        key = finalize._review_kv_key("x", 5)
        for rid in (1, 2, 3, 4):
            led.set_kv(key, json.dumps({"run_id": rid, "sha": "sha1"}))
            e, states, pings = self.ending(led, rid)
            finalize._review_inconclusive(e)
        # Replay of run 4: the review record is already cleared.
        self.assertIsNone(led.get_kv(key))
        e, states, pings = self.ending(led, 4)
        finalize._review_inconclusive(e)
        self.assertEqual(led.item("x", 5)["state"], "waiting")
        self.assertEqual(pings, [])
        self.assertEqual(len(json.loads(led.get_kv("reviewinconclusive:x#5:sha1"))), 4)

    def test_parse_rejected_verdicts_escalate_then_wait(self):
        for verb in ("REVIEW-PASS", "REVIEW-FAIL"):
            with self.subTest(verb=verb):
                led = Ledger(":memory:")
                self.addCleanup(led.close)
                led.upsert_item("x", 5, title="t", state="verifying", pr=9)
                key = finalize._review_kv_key("x", 5)
                for rid in range(1, finalize.REVIEW_INCONCLUSIVE_CAP + 2):
                    led.set_kv(key, json.dumps({"run_id": rid, "sha": "sha1", "pr": 9}))
                    e, states, pings = self.ending(led, rid)
                    e.item = led.item("x", 5)
                    e.outcome = verb
                    e.rest = '{"findings": [{"severity": "unclassifiable"}]}'
                    e.ctx = mock.Mock()
                    e.ctx.gh.return_value.issue_body.return_value = ""
                    finalize.REVIEW_OUTCOMES[verb](e)
                    self.assertIsNone(led.get_kv(key))
                    self.assertEqual(pings, [])
                    if rid == finalize.REVIEW_INCONCLUSIVE_CAP:
                        self.assertEqual(led.get_kv("reviewescalate:x#5:sha1"), "1")
                self.assertEqual(led.item("x", 5)["state"], "waiting")
                self.assertEqual(json.loads(led.get_kv("wait:x#5"))["cause"], "review_inconclusive")
                self.assertEqual(len(json.loads(led.get_kv("reviewinconclusive:x#5:sha1"))), 4)
                self.assertIsNone(led.get_kv("reviewinconclusive:x#5:sha2"))

    def test_credit_failures_do_not_count(self):
        import json
        led = Ledger(":memory:")
        key = finalize._review_kv_key("x", 5)
        for rid in range(1, 6):
            led.set_kv(key, json.dumps({"run_id": rid, "sha": "sha1"}))
            e, states, pings = self.ending(led, rid)
            e.reason = "no_credit"
            finalize._review_inconclusive(e)
            self.assertEqual(states[0][0][0], "verifying")
        self.assertIsNone(led.get_kv("reviewinconclusive:x#5:sha1"))

    def test_route_excludes_platform_only_for_same_sha(self):
        import json
        from mahler import ship
        led = Ledger(":memory:")
        led.set_kv("reviewinconclusive:x#5:sha1", json.dumps([{"run_id": 1, "platform": "kilo"}]))
        ctx = mock.Mock(led=led)
        item = {"number": 5, "branch": "b", "labels": "[]", "pr": 9}
        with mock.patch.object(ship, "_code_source", return_value={"platform": "claude"}), \
                mock.patch.object(ship, "_pr_authors", return_value=set()), \
                mock.patch.object(ship.router, "capacity_recovery", return_value=(False,)):
            self.assertEqual(ship._review_route(ctx, "x", item, "sha1")[2], {"claude", "kilo"})
            self.assertEqual(ship._review_route(ctx, "x", item, "sha2")[2], {"claude"})


class LongStatusLineTests(unittest.TestCase):
    PAYLOAD = json.dumps({"mode": "claim", "evidence": ["x" * 200] * 20,
                          "human_checks": []})

    def _check(self, log):
        verb, rest = finalize._log_status_line(log)
        self.assertEqual(verb, "REVIEW-PASS")
        self.assertEqual(no_change.parse_payload(rest)["mode"], "claim")

    def test_kilo_long_status_line(self):
        line = "STATUS: REVIEW-PASS " + self.PAYLOAD
        self.assertGreater(len(line), 4000)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "kilo.log")
            with open(path, "w") as fh:
                fh.write(json.dumps({"type": "text", "part": {"type": "text",
                                                              "text": "done\n" + line}}) + "\n")
            log = platforms.read_log(path, "kilo")
        self.assertIsNone(platforms.status_line(log["last_text"])[0])
        self._check(log)

    def test_plaintext_long_status_line(self):
        line = "STATUS: REVIEW-PASS " + self.PAYLOAD
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "agent.log")
            with open(path, "w") as fh:
                fh.write("working\n" + line + "\n")
            log = platforms.read_log(path, "copilot")
        self.assertIsNone(platforms.status_line(log["last_text"])[0])
        self._check(log)

    def test_final_short_status_wins(self):
        log = {"final": "STATUS: DONE ok", "terminal_report": "STATUS: BLOCKED x",
               "last_text": ""}
        self.assertEqual(finalize._log_status_line(log), ("DONE", "ok"))


class ZeroWorkQuotaFinalizeTests(unittest.TestCase):
    def test_three_zero_work_quota_endings_exclude_platform(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["routing"]["build"] = ["kilo"]
        cfg["platforms"]["kilo"]["enabled"] = True
        pol = config.project_policy(cfg, "x")
        led = Ledger(":memory:", clock=lambda: NOW)
        self.addCleanup(led.close)
        led.upsert_item("x", 11, state="working", title="t")
        ctx = mock.MagicMock(cfg=cfg, led=led, dry_run=False, burst_lines=None)
        ctx.policy.return_value = pol
        for _ in range(3):
            rid = led.create_run(project="x", number=11, role="build", platform="kilo", epoch=0)
            run = led.run(rid)
            e = finalize.Ending(ctx, run, led.item("x", 11), pol,
                                {"quota_hit": True, "tokens": {}, "usage": []},
                                "kilo", None, None, "quota", "no status line")
            e.saved = {"ahead": 0, "dirty": False}
            finalize._record_zero_work_quota(e)
        item = led.item("x", 11)
        with mock.patch.object(platforms, "available", return_value=True):
            chosen, _ = router.pick_for_project(cfg, led, pol, "build", size="s", item=item)
        self.assertIsNone(chosen)
