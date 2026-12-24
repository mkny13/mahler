"""Tests for platform adapters and resume commands (mahler#426)."""

import copy
import json
import os
import re
import tempfile
import unittest
from unittest import mock

import tests
from mahler import config, platforms, router
from mahler.ledger import Ledger


def provider_error_events(message):
    """Synthetic failures in the adapters' established stream event shapes."""
    return (
        ('claude', {'type': 'result', 'subtype': 'error_during_execution',
                    'is_error': True, 'errors': [message]}),
        ('claude', {'type': 'error', 'error': {'message': message}}),
        ('cline', {'type': 'run_result', 'finishReason': 'error', 'text': message}),
        ('copilot', {'type': 'session.error', 'data': {'message': message}}),
        ('codex', {'type': 'turn.failed', 'error': {'message': message}}),
        ('kilo', {'type': 'error', 'error': {'data': {'message': message}}}),
        ('agy', {'event': 'result', 'result': {'status': 'FAILED', 'response': message}}),
        ('kiro', {'type': 'runError', 'data': {'message': message}}),
        ('vibe', {'type': 'error', 'message': message}),
    )


class AgyClaudeArgvTests(unittest.TestCase):
    def test_exact_default_model_without_conflicting_effort(self):
        pconf = config.DEFAULTS["platforms"]["agy-claude"]
        for role in ("plan", "sort", "build", "fix", "review"):
            with self.subTest(role=role):
                argv = platforms.argv_for(pconf, "prompt", "/worktree", role, 60)
                self.assertEqual(argv.count("--model"), 1)
                self.assertEqual(argv[argv.index("--model") + 1],
                                 "claude-opus-5-5-medium")
                self.assertEqual(argv.count("claude-opus-5-5-medium"), 1)
                self.assertNotIn("--effort", argv)


class ResumeRejectionTests(unittest.TestCase):
    def test_explicit_session_errors_across_supported_protocols(self):
        for message in ("Session saved-123 not found", "Conversation has expired",
                        "No conversation found with session ID: saved-123",
                        "Thread 'saved-123' does not exist"):
            for kind, event in provider_error_events(message):
                if kind not in {"claude", "codex", "kilo", "vibe"}:
                    continue
                with self.subTest(kind=kind, message=message), tempfile.TemporaryDirectory() as tmp:
                    path = os.path.join(tmp, "agent.log")
                    with open(path, "w") as stream:
                        stream.write(json.dumps(event) + "\n")
                    self.assertTrue(platforms.resume_rejected(platforms.read_log(path, kind)))

    def test_generic_errors_and_assistant_text_do_not_reject_resume(self):
        for message in ("authentication expired", "File not found", "session failed",
                        "connection reset", "test assertion failed"):
            self.assertFalse(platforms.resume_rejected({"last_error": message}))
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "agent.log")
            with open(path, "w") as stream:
                stream.write(json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "text", "text": "The test checks session not found"}]}}))
            self.assertFalse(platforms.resume_rejected(platforms.read_log(path, "claude")))


class NetworkErrorDetectionTests(unittest.TestCase):
    def test_matches_network_patterns_case_insensitively(self):
        patterns = [
            "Network connection lost",
            "The socket connection was closed unexpectedly",
            "The operation timed out",
            "Session not found",
            "Error: session not found: abc123",
            "NETWORK CONNECTION LOST",
            "The Socket Connection Was Closed Unexpectedly",
        ]
        for p in patterns:
            with self.subTest(pattern=p):
                self.assertTrue(platforms.is_network_error(p))

    def test_non_network_errors_return_false(self):
        non_network = [
            "429 rate limit exceeded",
            "Daily free limit reached. Try again in 2h",
            "Add credits to continue",
            "SyntaxError: invalid syntax",
            "Build failed",
            "",
            None,
        ]
        for p in non_network:
            with self.subTest(pattern=p):
                self.assertFalse(platforms.is_network_error(p))


class CreditExhaustionTests(unittest.TestCase):
    def test_credit_phrases_are_distinct_from_rate_limits(self):
        for text in ("Insufficient balance. Your Cline Credits balance is $-0.07",
                     "Add credits to continue, or switch to a free model",
                     "credits balance is $-0.01"):
            with self.subTest(text=text):
                self.assertTrue(platforms.is_credit_exhausted(text))
        self.assertFalse(platforms.is_credit_exhausted("429 rate limit exceeded"))

    def test_logs_classify_cline_and_kilo_credit_failures(self):
        cases = (
            ("cline", {"type": "error", "message": "Insufficient balance. Your Cline Credits balance is $-0.07"}),
            ("kilo", {"type": "error", "error": {"data": {"statusCode": 402,
                    "message": "Add credits to continue"}}}),
        )
        for kind, event in cases:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as d:
                path = os.path.join(d, "agent.log")
                with open(path, "w") as fh:
                    fh.write(json.dumps(event) + "\n")
                result = platforms.read_log(path, kind)
                self.assertTrue(result["credit_exhausted"])
                self.assertTrue(result["quota_hit"])

    def test_rate_limit_stays_quota(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "agent.log")
            with open(path, "w") as fh:
                fh.write(json.dumps({"type": "error", "message": "429 rate limit exceeded"}) + "\n")
            result = platforms.read_log(path, "cline")
            self.assertFalse(result["credit_exhausted"])
            self.assertTrue(result["quota_hit"])

    def test_lessons_report_is_bounded_and_leaves_status_alone(self):
        text = "x\nLESSONS: lesson-a, `lesson-b`, lesson-a, Bad Name, ../x\nSTATUS: DONE ok"
        self.assertEqual(platforms.lessons_report(text), (["lesson-a", "lesson-b"], 3))
        self.assertEqual(platforms.status_line(text), ("DONE", "ok"))
        self.assertEqual(platforms.lessons_report("LESSONS: none"), ([], 0))
        self.assertEqual(platforms.lessons_report("STATUS: DONE"), ([], 0))
        many = "LESSONS: " + ",".join(f"lesson-{i}" for i in range(30))
        names, ignored = platforms.lessons_report(many)
        self.assertEqual((len(names), ignored), (20, 10))

    def test_status_line_strips_markdown_emphasis(self):
        self.assertEqual(platforms.status_line("STATUS: **DONE** all set"),
                         ("DONE", "all set"))
        self.assertEqual(platforms.status_line("STATUS: MERGED by mistake"),
                         ("MERGED", "by mistake"))

    def test_status_line_skips_templates_but_keeps_real_and_redacted_statuses(self):
        templates = (
            "STATUS: NEEDS-YOU [<category>] <the question, on one line> [OPTIONS: <choice> | <choice>]",
            "STATUS: YIELDED <handoff summary>",
            "STATUS: BLOCKED <reason>",
        )
        for line in templates:
            with self.subTest(line=line):
                self.assertEqual(platforms.status_line(line), (None, None))
        self.assertEqual(platforms.status_line("\n".join(templates)), (None, None))
        self.assertEqual(platforms.status_line("STATUS: DONE fixed\n" + "\n".join(templates)),
                         ("DONE", "fixed"))
        self.assertEqual(platforms.status_line("STATUS: BLOCKED token <redacted>"),
                         ("BLOCKED", "token <redacted>"))

    def test_status_line_reads_json_verdicts_quoting_angle_brackets(self):
        payload = json.dumps({"findings": [{
            "severity": "blocking", "category": "scope", "location": "a.py:1",
            "scenario": "see <http://www.cidoc-crm.org/cidoc-crm/>", "consequence": "c",
            "done_when": "Links use show.link.tag.<slug> and <next-beta-tag>"}]})
        for verb in ("REVIEW-FAIL", "REVIEW-PASS"):
            with self.subTest(verb=verb):
                self.assertEqual(platforms.status_line(f"STATUS: {verb} {payload}"),
                                 (verb, payload))

    def test_status_line_keeps_real_text_containing_angle_brackets(self):
        for verb, rest in (
                ("DONE", "links now use show.link.tag.<slug>"),
                ("DONE", "status lines quoting <reason> are no longer dropped"),
                ("BLOCKED", "the build rejects <next-beta-tag>"),
                ("BLOCKED", "<http://example.test/> returns 500"),
                ("NEEDS-YOU", "[product] Should <title> show the venue? "
                              "[OPTIONS: show <venue> | hide it]")):
            with self.subTest(verb=verb, rest=rest):
                self.assertEqual(platforms.status_line(f"STATUS: {verb} {rest}"), (verb, rest))

    def test_status_line_skips_every_template_in_the_recipes(self):
        recipes = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "recipes")
        templates = []
        for name in sorted(os.listdir(recipes)):
            with open(os.path.join(recipes, name), encoding="utf-8") as fh:
                text = fh.read()
            templates += re.findall(r"`(STATUS: [^`\n]*<[^`\n]*)`", text)
            templates += re.findall(r"(?m)^(STATUS: .*<.*)$", text)
        self.assertTrue(templates)
        for line in templates:
            for echoed in (line, f"`{line}`.", f"**{line}**"):
                with self.subTest(line=echoed):
                    self.assertEqual(platforms.status_line(echoed), (None, None))


class ReadLogResumeInfoTests(unittest.TestCase):
    def test_claude_and_sdk_verification_tool_tails(self):
        def events(kind, blocks, results=()):
            if kind == "claude":
                return [{"type": "assistant", "message": {"content": blocks}},
                        *([{"type": "user", "message": {"content": list(results)}}] if results else [])]
            return [{"type": "AssistantMessage", "content": [
                {k: v for k, v in block.items() if k != "type"} for block in blocks]},
                    *([{"type": "UserMessage", "content": [
                        {k: v for k, v in block.items() if k != "type"} for block in results]}]
                      if results else [])]

        def read(kind, records):
            with tempfile.TemporaryDirectory() as d:
                path = os.path.join(d, "agent.log")
                with open(path, "w") as fh:
                    fh.write("\n".join(map(json.dumps, records)))
                return platforms.read_log(path, kind)

        for kind in ("claude", "agent-sdk"):
            for name, args in (
                    ("Bash", {"command": "python3 -m unittest discover -s tests",
                              "run_in_background": True}),
                    ("Monitor", {"command": "until grep -q '^s=' tasks/abc.output; do sleep 5; done"}),
                    ("Bash", {"command": "until grep -q '^s=' /tmp/tasks/abc.output; do sleep 5; done"}),
                    ("Bash", {"command": "cat /tmp/tasks/abc.output"})):
                with self.subTest(kind=kind, name=name, args=args):
                    use = {"type": "tool_use", "id": "a", "name": name, "input": args}
                    log = read(kind, events(kind, [use]))
                    self.assertTrue(log.get("tool_wait_pending"))
            use = {"type": "tool_use", "id": "a", "name": "Bash",
                   "input": {"command": "sleep 240 && cat /tmp/tasks/abc.output"}}
            result = {"type": "tool_result", "tool_use_id": "a", "is_error": True,
                      "content": "Exit code 137\nKilled"}
            with self.subTest(kind=kind, case="killed"):
                self.assertTrue(read(kind, events(kind, [use], [result])).get("tool_wait_killed"))
                self.assertTrue(read(kind, events(kind, [use])).get("tool_wait_active"))
            with self.subTest(kind=kind, case="completed"):
                done = dict(result, content="done", is_error=False)
                log = read(kind, events(kind, [use], [done]))
                self.assertFalse(log.get("tool_wait_pending"))
                self.assertFalse(log.get("tool_wait_active"))
                self.assertFalse(log.get("tool_wait_killed"))
            with self.subTest(kind=kind, case="unrelated kill"):
                other = dict(use, input={"command": "cat src/main.py"})
                self.assertFalse(read(kind, events(kind, [other], [result])).get("tool_wait_killed"))
            with self.subTest(kind=kind, case="later tool"):
                later = {"type": "tool_use", "id": "b", "name": "Read", "input": {"file_path": "x"}}
                log = read(kind, events(kind, [use], [result]) + events(kind, [later]))
                self.assertFalse(log.get("tool_wait_killed"))
            with self.subTest(kind=kind, case="background acknowledgement"):
                background = dict(use, input={"command": "python3 -m unittest",
                                              "run_in_background": True})
                ack = dict(result, content="Command running in background with ID: abc",
                           is_error=False)
                log = read(kind, events(kind, [background], [ack]))
                self.assertTrue(log.get("tool_wait_pending"))
                completed = dict(result, content="tests passed", is_error=False)
                self.assertFalse(read(kind, events(kind, [background], [completed])
                                      ).get("tool_wait_pending"))
                later = {"type": "tool_use", "id": "b", "name": "Read", "input": {"file_path": "x"}}
                later_result = {"type": "tool_result", "tool_use_id": "b", "is_error": False,
                                "content": "file contents"}
                log_later = read(kind, events(kind, [background], [ack])
                                 + events(kind, [later], [later_result]))
                self.assertTrue(log_later.get("tool_wait_pending"))
                notif = {"type": "text", "text": "<task-notification><task-id>abc</task-id>"
                                                 "<status>completed</status></task-notification>"}
                notif_ev = ({"type": "user", "message": {"content": [notif]}} if kind == "claude"
                            else {"type": "UserMessage", "content": [notif]})
                log_done = read(kind, events(kind, [background], [ack])
                                + events(kind, [later], [later_result]) + [notif_ev])
                self.assertFalse(log_done.get("tool_wait_pending"))
            with self.subTest(kind=kind, case="other result id"):
                unrelated = dict(result, tool_use_id="other")
                log = read(kind, events(kind, [use], [unrelated]))
                self.assertTrue(log.get("tool_wait_active"))
                self.assertFalse(log.get("tool_wait_killed"))

    def test_claude_unrecognized_model_notice_is_not_a_failure(self):
        """Claude Code 2.1.353 prints this for 5.6 and then runs normally (mahler#2303)."""
        for model in ("claude-sonnet-5-6", "claude-opus-5-6"):
            notice = ('[claude-code:unrecognized_model] '
                      + json.dumps({"model": model, "query_source": "sdk"}))
            events = [
                {"type": "system", "subtype": "init", "session_id": "s1", "model": model},
                notice,
                {"type": "assistant", "message": {"model": model, "content": [
                    {"type": "text", "text": "pong"}]}},
                {"type": "result", "subtype": "success", "is_error": False,
                 "result": "STATUS: DONE", "session_id": "s1",
                 "usage": {"input_tokens": 2, "cache_creation_input_tokens": 3,
                           "cache_read_input_tokens": 4, "output_tokens": 5}},
            ]
            for complete in (True, False):    # a run killed early must not look refused either
                with self.subTest(model=model, complete=complete), \
                        tempfile.TemporaryDirectory() as d:
                    path = os.path.join(d, "claude.log")
                    with open(path, "w") as fh:
                        for ev in events if complete else events[:2]:
                            fh.write((ev if isinstance(ev, str) else json.dumps(ev)) + "\n")
                    log = platforms.read_log(path, "claude")
                    for flag in ("quota_hit", "model_unavailable", "auth_denied",
                                 "credit_exhausted"):
                        self.assertFalse(log[flag], flag)
                    self.assertIsNone(log["last_error"])
                    if complete:
                        self.assertTrue(log["ok"])
                        self.assertEqual(log["final"], "STATUS: DONE")
                        self.assertEqual(log["tokens"]["out"], 5)
                        self.assertIsNotNone(log["tokens"]["in"])

    def test_claude_results_preserve_earlier_result(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "claude.log")
            texts = ["PARENT-EVIDENCE:\n- met | Docs | verified\nEND-PARENT-EVIDENCE\nSTATUS: DONE",
                     "STATUS: DONE"]
            with open(path, "w") as fh:
                for text in texts:
                    fh.write(json.dumps({"type": "result", "subtype": "success", "result": text}) + "\n")
            result = platforms.read_log(path, "claude")
            self.assertEqual(result["results"], texts)
            self.assertEqual(result["final"], texts[-1])

    def test_claude_results_are_bounded_and_redacted(self):
        secret = "ghp_" + "a" * 36
        texts = [f"result {i} " + "x " * 10500 + secret for i in range(7)]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "claude.log")
            with open(path, "w") as fh:
                for text in texts:
                    fh.write(json.dumps({"type": "result", "subtype": "success", "result": text}) + "\n")
            result = platforms.read_log(path, "claude")
            self.assertEqual(len(result["results"]), 5)
            self.assertTrue(all(len(text) <= 20000 for text in result["results"]))
            self.assertTrue(all(secret not in text and "<redacted>" in text for text in result["results"]))
            self.assertTrue(result["final"].endswith("<redacted>"))

    def test_claude_log_counts_tool_calls_and_failed_results_only(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "claude.log")
            events = (
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Bash", "id": "one"},
                    {"type": "tool_use", "name": "Read", "id": "two"},
                    {"type": "tool_use", "name": "Bash", "id": "three"}]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "one", "is_error": True},
                    {"type": "tool_result", "tool_use_id": "two", "is_error": False}]}},
            )
            with open(path, "w") as fh:
                fh.write("".join(json.dumps(event) + "\n" for event in events))
            result = platforms.read_log(path, "claude")
            self.assertEqual(result["tool_counts"],
                             {"calls": {"Bash": 2, "Read": 1}, "failed": 1})
            self.assertNotIn("tool_counts", platforms.read_log(path, "codex"))
        self.assertNotIn("tool_counts", platforms.read_log("/missing/claude.log", "claude"))

    def test_kilo_log_extracts_session_id_and_last_error(self):
        with tempfile.TemporaryDirectory() as d:
            log_path = os.path.join(d, "kilo.log")
            with open(log_path, "w") as fh:
                fh.write(json.dumps({"type": "step_start", "sessionID": "ses_abc123",
                                     "part": {"type": "step-start"}}) + "\n")
                fh.write(json.dumps({"type": "error", "sessionID": "ses_abc123",
                                     "error": {"message": "Network connection lost"}}) + "\n")
            res = platforms.read_log(log_path, "kilo")
            self.assertEqual(res["session_id"], "ses_abc123")
            self.assertEqual(res["last_error"], "Network connection lost")
            self.assertTrue(platforms.is_network_error(res["last_error"]))

    def test_cline_log_extracts_last_error_from_error_event(self):
        with tempfile.TemporaryDirectory() as d:
            log_path = os.path.join(d, "cline.log")
            with open(log_path, "w") as fh:
                fh.write(json.dumps({"type": "error",
                                     "message": "The socket connection was closed unexpectedly"}) + "\n")
            res = platforms.read_log(log_path, "cline")
            self.assertEqual(res["last_error"], "The socket connection was closed unexpectedly")
            self.assertTrue(platforms.is_network_error(res["last_error"]))

    def test_cline_log_extracts_last_error_from_run_result(self):
        with tempfile.TemporaryDirectory() as d:
            log_path = os.path.join(d, "cline.log")
            with open(log_path, "w") as fh:
                fh.write(json.dumps({"type": "run_result", "finishReason": "error",
                                     "text": "The operation timed out"}) + "\n")
            res = platforms.read_log(log_path, "cline")
            self.assertEqual(res["last_error"], "The operation timed out")
            self.assertTrue(platforms.is_network_error(res["last_error"]))

    def test_raw_text_session_not_found_is_captured(self):
        with tempfile.TemporaryDirectory() as d:
            log_path = os.path.join(d, "kilo.log")
            with open(log_path, "w") as fh:
                fh.write("Error: Session not found\n")
            res = platforms.read_log(log_path, "kilo")
            self.assertEqual(res["last_error"], "Error: Session not found")
            self.assertTrue(platforms.is_network_error(res["last_error"]))


class ModelUnavailableDetectionTests(unittest.TestCase):
    """Issue #420: a CLI rejecting the configured model is a permanent
    problem, distinct from a quota hit, matched across every kind's real
    error shape."""

    def test_matches_and_does_not_confuse_with_quota(self):
        for text in ("Model not found: bogus-model", "unsupported model",
                     "Error: invalid model 'foo'", "MODEL_NOT_FOUND",
                     "the API does not support model gpt-1",
                     "Model 'foo' not found", "Model 'foo' is not supported",
                     'Model "org/foo-1" is not allowed',
                     "Model foo is not enabled",
                     "Error: Model 'claude-opus-4.8' is not available."):
            with self.subTest(text=text):
                self.assertTrue(platforms.is_model_unavailable(text))
        for text in ("429 rate limit exceeded", "Add credits to continue",
                     "Daily free limit reached. Try again in 2h",
                     "Model foo loaded but file not found",
                     "Model foo is supported",
                     "Service temporarily not available", "", None):
            with self.subTest(text=text):
                self.assertFalse(platforms.is_model_unavailable(text))

    def _log(self, d, *lines):
        path = os.path.join(d, "agent.log")
        with open(path, "w") as fh:
            for line in lines:
                fh.write((json.dumps(line) if isinstance(line, dict) else line) + "\n")
        return path

    def test_claude_result_is_error_with_model_text(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._log(d, {"type": "result", "subtype": "error",
                                 "is_error": True, "result": "model not found: bogus"})
            res = platforms.read_log(path, "claude")
            self.assertTrue(res["model_unavailable"])
            self.assertFalse(res["quota_hit"])

    def test_codex_turn_failed(self):
        for message in ("unsupported model gpt-1", "Model 'foo' not found",
                        "Model 'foo' is not supported",
                        'Model "org/foo-1" is not allowed'):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as d:
                path = self._log(d, {"type": "turn.failed",
                                     "error": {"message": message}})
                res = platforms.read_log(path, "codex")
                self.assertTrue(res["model_unavailable"])
                self.assertFalse(res["quota_hit"])

    def test_copilot_error_event(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._log(d, {"type": "error", "message": "invalid model"})
            res = platforms.read_log(path, "copilot")
            self.assertTrue(res["model_unavailable"])

    def test_cline_run_result_not_ok(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._log(d, {"type": "run_result", "finishReason": "error",
                                 "text": "model not found"})
            res = platforms.read_log(path, "cline")
            self.assertTrue(res["model_unavailable"])

    def test_kilo_error_event(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._log(d, {"type": "error", "error": {"message": "model not allowed"}})
            res = platforms.read_log(path, "kilo")
            self.assertTrue(res["model_unavailable"])

    def test_agy_result_not_success(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._log(d, {"event": "result",
                                 "result": {"status": "FAILED", "response": "unknown model"}})
            res = platforms.read_log(path, "agy")
            self.assertTrue(res["model_unavailable"])

    def test_plain_text_requires_an_error_prefix(self):
        for text, expected in (
            ("STATUS: DONE Fixed invalid model handling", False),
            ("Tests cover model not found errors", False),
            ("Error: invalid model bogus", True),
        ):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as d:
                res = platforms.read_log(self._log(d, text), "cline")
                self.assertEqual(res["model_unavailable"], expected)

    def test_quota_error_is_not_flagged_as_model_unavailable(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._log(d, {"type": "error", "error": {"message": "429 rate limit exceeded"}})
            res = platforms.read_log(path, "cline")
            self.assertFalse(res["model_unavailable"])
            self.assertTrue(res["quota_hit"])


class ResumeArgvTests(unittest.TestCase):
    def test_cline_resume_argv_omits_id_and_uses_fresh_run(self):
        # Verified with Cline 3.0.64 (mahler#426):
        # cline --id in --json mode always fails; fresh run in worktree is the working form.
        pconf = {"kind": "cline", "model": "my-model"}
        prompt = "Resume instructions"
        argv = platforms.cline_resume_argv(pconf, prompt, "/path/to/wt", "build", timeout_minutes=30)
        self.assertNotIn("--id", argv)
        self.assertIn("--cwd", argv)
        self.assertEqual(argv[argv.index("--cwd") + 1], "/path/to/wt")
        self.assertIn("--json", argv)
        self.assertIn("--auto-approve", argv)
        self.assertIn("-t", argv)
        self.assertEqual(argv[argv.index("-t") + 1], "1800")
        self.assertIn("-m", argv)
        self.assertEqual(argv[argv.index("-m") + 1], "my-model")
        self.assertEqual(argv[-1], prompt)

    def test_kilo_resume_argv_with_session(self):
        # Verified with Kilo 7.6.2 (mahler#426):
        # kilo run [prompt] --session <id> --dir <wt> --auto --format json
        pconf = {"kind": "kilo", "model": "kilo/free"}
        prompt = "Resume instructions"
        argv = platforms.kilo_resume_argv(pconf, prompt, "/path/to/wt", "build",
                                          timeout_minutes=60, session_id="ses_abc123")
        self.assertEqual(argv[:2], [platforms.kilo_exe(), "run"])
        self.assertIn(prompt, argv)
        self.assertIn("--session", argv)
        self.assertEqual(argv[argv.index("--session") + 1], "ses_abc123")
        self.assertIn("--dir", argv)
        self.assertEqual(argv[argv.index("--dir") + 1], "/path/to/wt")
        self.assertIn("--auto", argv)
        self.assertIn("--format", argv)
        self.assertEqual(argv[argv.index("--format") + 1], "json")
        self.assertIn("-m", argv)
        self.assertEqual(argv[argv.index("-m") + 1], "kilo/free")

    def test_kilo_resume_argv_without_session_is_fresh_run_fallback(self):
        # When session_id is None (or "session not found" occurred), kilo falls back
        # to a fresh run without --session in the same worktree.
        pconf = {"kind": "kilo"}
        prompt = "Resume instructions"
        argv = platforms.kilo_resume_argv(pconf, prompt, "/path/to/wt", "build",
                                          timeout_minutes=60, session_id=None)
        self.assertEqual(argv[:2], [platforms.kilo_exe(), "run"])
        self.assertIn(prompt, argv)
        self.assertNotIn("--session", argv)
        self.assertIn("--dir", argv)
        self.assertEqual(argv[argv.index("--dir") + 1], "/path/to/wt")
        self.assertIn("--auto", argv)
        self.assertIn("--format", argv)
        self.assertEqual(argv[argv.index("--format") + 1], "json")

    def test_resume_argv_for_supported_platforms(self):
        cline_conf = {"kind": "cline"}
        kilo_conf = {"kind": "kilo"}
        self.assertEqual(platforms.resume_argv_for(cline_conf, "p", "/wt", "build", 60),
                         platforms.cline_resume_argv(cline_conf, "p", "/wt", "build", 60))
        self.assertEqual(platforms.resume_argv_for(kilo_conf, "p", "/wt", "build", 60, session_id="s1"),
                         platforms.kilo_resume_argv(kilo_conf, "p", "/wt", "build", 60, session_id="s1"))
        with self.assertRaises(ValueError):
            platforms.resume_argv_for({"kind": "claude"}, "p", "/wt", "build", 60)


class ClineModelPinTests(unittest.TestCase):
    def test_true_resume_capability_and_explicit_ids(self):
        for kind, flag in (("claude", "--resume"), ("codex", "resume"),
                           ("kilo", "--session"), ("vibe", "--resume")):
            with self.subTest(kind=kind), mock.patch.object(platforms, kind + "_exe",
                                                          return_value=kind):
                conf = {"kind": kind, "model": "chosen", "build_model": "chosen",
                        "effort": "high"}
                self.assertTrue(platforms.supports_resume(conf))
                argv = platforms.resume_argv_for(conf, "full fix prompt", "/new/wt",
                                                 "fix", 60, "session-123")
                self.assertIn(flag, argv)
                self.assertIn("session-123", argv)
                self.assertIn("full fix prompt", argv)
                self.assertNotIn("--last", argv)
                self.assertNotIn("--continue", argv)
                if kind == "codex":
                    self.assertLess(argv.index("-C"), argv.index("resume"))
                    self.assertIn('--json', argv)
                    self.assertIn('model_reasoning_effort="high"', argv)
                    self.assertIn('--dangerously-bypass-approvals-and-sandbox', argv)
                if kind == "claude":
                    self.assertIn("stream-json", argv)
                    self.assertIn("bypassPermissions", argv)
                    self.assertIn("chosen", argv)
                    self.assertIn("high", argv)
                    for deny in platforms.CLAUDE_DENY:
                        self.assertIn(deny, argv)
                for missing in (None, "", "   "):
                    if kind in ("claude", "codex"):
                        with self.assertRaises(ValueError):
                            platforms.resume_argv_for(conf, "p", "/wt", "fix", 60, missing)
                    else:
                        fresh = platforms.resume_argv_for(conf, "p", "/wt", "fix", 60, missing)
                        self.assertNotIn(flag, fresh)
        for kind in ("cline", "unknown", "agy", "kiro", "copilot"):
            self.assertFalse(platforms.supports_resume({"kind": kind}))
        with self.assertRaises(ValueError):
            platforms.resume_argv_for({"kind": "unknown"}, "p", "/wt", "fix", 60, "id")

    def test_default_argv_pins_the_free_model(self):
        argv = platforms.cline_argv(config.DEFAULTS["platforms"]["cline-free"],
                                    "prompt", "/wt", "build")
        self.assertEqual(argv[argv.index("-m") + 1], "cline-free/solar-mini4")

    def test_config_override_wins(self):
        pconf = config._merge(config.DEFAULTS["platforms"]["cline-free"],
                              {"model": "configured/model"})
        argv = platforms.cline_argv(pconf, "prompt", "/wt", "build")
        self.assertEqual(argv[argv.index("-m") + 1], "configured/model")


class KiroArgvTests(unittest.TestCase):
    def test_argv_basic(self):
        with mock.patch.object(platforms, "kiro_exe", return_value="/app/kiro-cli"):
            argv = platforms.kiro_argv(
                {"kind": "kiro", "model": ""}, "do it", "/tmp/wt", "build")
        self.assertEqual(argv[:2], ["/app/kiro-cli", "chat"])
        self.assertIn("do it", argv)
        self.assertIn("--output-format", argv)
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertIn("--no-interactive", argv)
        self.assertIn("--trust-tools", argv)
        self.assertEqual(argv[argv.index("--trust-tools") + 1],
                         platforms.KIRO_TRUST_TOOLS)

    def test_argv_no_trust_tools_no_shell(self):
        # The allow-list must not include 'shell' (mahler#77 guardrail).
        self.assertNotIn("shell", platforms.KIRO_TRUST_TOOLS)

    def test_argv_with_model(self):
        with mock.patch.object(platforms, "kiro_exe", return_value="/app/kiro-cli"):
            argv = platforms.kiro_argv(
                {"kind": "kiro", "model": "claude-sonnet-4.5"}, "prompt", "/wt", "build")
        self.assertEqual(argv[argv.index("--model") + 1], "claude-sonnet-4.5")

    def test_argv_with_effort(self):
        with mock.patch.object(platforms, "kiro_exe", return_value="/app/kiro-cli"):
            argv = platforms.kiro_argv(
                {"kind": "kiro", "effort": "high"}, "prompt", "/wt", "build")
        idx = argv.index("--effort")
        self.assertEqual(argv[idx + 1], "high")

    def test_argv_no_effort_flag_when_unset(self):
        with mock.patch.object(platforms, "kiro_exe", return_value="/app/kiro-cli"):
            argv = platforms.kiro_argv({"kind": "kiro"}, "prompt", "/wt", "build")
        self.assertNotIn("--effort", argv)

    def test_argv_disables_unwanted_tools(self):
        pconf = {"kind": "kiro", "model": "auto"}
        argv = platforms.kiro_argv(pconf, "prompt", "/wt", "build")
        # Should not allow all tools.
        self.assertNotIn("--trust-all-tools", argv)
        self.assertNotIn("-a", argv)


class ClineProviderTests(unittest.TestCase):
    def test_cline_free_disabled_and_unrouted_by_default(self):
        cfg = config.resolve_platforms(copy.deepcopy(config.DEFAULTS))
        self.assertFalse(cfg["platforms"]["cline-free"]["enabled"])
        for role in ("plan-check", "build"):
            self.assertNotIn("cline-free", cfg["routing"][role])
            self.assertNotIn("cline-free", router.candidates(cfg, role))

    def test_provider_is_passed_to_cline(self):
        pconf = config.DEFAULTS["platforms"]["jetstream"]
        for build in (platforms.cline_argv, platforms.cline_resume_argv):
            argv = build(pconf, "prompt", "/wt", "build")
            self.assertEqual(argv[argv.index("-P") + 1], "openai-compatible")
            self.assertEqual(argv[argv.index("-m") + 1], "muse-glimmer")

    def test_no_provider_flag_without_provider(self):
        argv = platforms.cline_argv(config.DEFAULTS["platforms"]["cline-free"],
                                    "prompt", "/wt", "build")
        self.assertNotIn("-P", argv)

    def test_jetstream_disabled_and_unrouted_by_default(self):
        cfg = config.resolve_platforms(copy.deepcopy(config.DEFAULTS))
        self.assertFalse(cfg["platforms"]["jetstream"]["enabled"])
        for role in ("sort", "build", "plan"):
            self.assertNotIn("jetstream", router.candidates(cfg, role))
        self.assertNotIn("jetstream", str(config.DEFAULTS["routing"]))

    def test_work_jetstream_never_routes_to_a_personal_project(self):
        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["accounts"] = {"work": {"env": {}, "routing": {"build": ["work-jetstream"]}}}
        cfg["platforms"]["work-jetstream"] = {"from": "jetstream", "enabled": True,
                                              "account": "work"}
        cfg["routing"] = {"build": ["work-jetstream", "cline-free"]}
        cfg = config.resolve_platforms(cfg)
        config.validate_accounts(cfg)
        self.assertNotIn("work-jetstream", router.candidates(cfg, "build"))
        self.assertEqual(router.candidates(cfg, "build", account="work"), ["work-jetstream"])
        self.assertEqual(router.candidates(cfg, "build", pin="work-jetstream"), [])

if __name__ == "__main__":
    unittest.main()


class ReadLogContractTests(unittest.TestCase):
    kinds = ('claude', 'cline', 'copilot', 'codex', 'kilo', 'agy', 'kiro', 'vibe')

    def read(self, kind, lines):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'agent.log')
            with open(path, 'w') as stream:
                for line in lines:
                    stream.write((line if isinstance(line, str) else json.dumps(line)) + '\n')
            return platforms.read_log(path, kind, model='configured')

    def test_claude_result_turn_count_is_integer_only(self):
        result = {'type': 'result', 'subtype': 'success'}
        self.assertEqual(self.read('claude', [dict(result, num_turns=0)])['num_turns'], 0)
        self.assertEqual(self.read('claude', [dict(result, num_turns=3)])['num_turns'], 3)
        for value in (True, False, None, '0', 0.0):
            with self.subTest(value=value):
                self.assertIsNone(self.read('claude', [dict(result, num_turns=value)])['num_turns'])
        self.assertIsNone(self.read('copilot', [dict(result, num_turns=0)])['num_turns'])

    def test_structured_session_identities(self):
        cases = (
            ('claude', {'type': 'system', 'subtype': 'init'}, 'session_id'),
            ('claude', {'type': 'assistant'}, 'session_id'),
            ('claude', {'type': 'result', 'subtype': 'success'}, 'session_id'),
            ('codex', {'type': 'thread.started'}, 'thread_id'),
            ('kilo', {'type': 'step_start'}, 'sessionID'),
            ('vibe', {'type': 'message', 'role': 'assistant'}, 'sessionId'),
        )
        for kind, event, field in cases:
            with self.subTest(kind=kind, event=event):
                self.assertIsNone(self.read(kind, [event])['session_id'])
                valid = dict(event, **{field: 'session-123'})
                self.assertEqual(self.read(kind, [valid])['session_id'], 'session-123')
                for value in (None, '', '   ', 42, True, [], {'id': 'wrong'}):
                    invalid = dict(event, **{field: value})
                    self.assertIsNone(self.read(kind, [invalid])['session_id'])
                    self.assertEqual(self.read(kind, [valid, invalid])['session_id'], 'session-123')
                unrelated = {'type': 'tool_result', 'data': {field: 'wrong'}}
                self.assertIsNone(self.read(kind, [unrelated])['session_id'])
        for kind, event in (
                ('claude', {'type': 'tool_result', 'session_id': 'wrong'}),
                ('claude', {'type': 'system', 'subtype': 'other', 'session_id': 'wrong'}),
                ('codex', {'type': 'item.completed', 'thread_id': 'wrong'})):
            self.assertIsNone(self.read(kind, [event])['session_id'])

    def empty_result(self):
        return dict(final=None, results=[], ok=None, usage=[], quota_hit=False,
                    credit_exhausted=False, overage=False, retry_after=None,
                    last_text='', terminal_report='', model='configured', session_id=None,
                    last_error=None, model_unavailable=False, auth_denied=False,
                    tokens=dict.fromkeys(('in', 'cached', 'out', 'reasoning')),
                    cost_usd=None, credits=None, quota_used={}, num_turns=None, requests=None, request_buckets=None,
                    request_coverage=None, rate_limited=None)

    def test_empty_missing_and_non_object_logs_have_identical_schema(self):
        for kind in self.kinds:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                self.assertEqual(platforms.read_log(os.path.join(directory, 'missing'),
                                                   kind, 'configured'), self.empty_result())
                self.assertEqual(self.read(kind, []), self.empty_result())
                self.assertEqual(self.read(kind, [None, [], 42, '"ignored"', {}]),
                                 self.empty_result())

    def test_final_and_status_across_protocols(self):
        final = 'STATUS: DONE complete'
        cases = (
            ('claude', [{'type': 'assistant', 'message': {'content': [
                {'type': 'text', 'text': 'earlier'}]}},
                {'type': 'result', 'subtype': 'success', 'result': final}], True, None),
            ('cline', [{'type': 'run_result', 'finishReason': 'completed', 'text': final}], True, None),
            ('copilot', [{'type': 'assistant.message', 'data': {'content': 'earlier'}},
                {'type': 'assistant.message', 'data': {'content': final}},
                {'type': 'result', 'exitCode': 0}], True, None),
            ('codex', [{'type': 'item.completed', 'item': {'type': 'agent_message', 'text': final}},
                {'type': 'turn.completed'}], True, None),
            ('kilo', [{'type': 'text', 'part': {'text': final}}], None, None),
            ('agy', [{'event': 'step_update', 'step_update': {'text_delta': 'earlier'}},
                 {'event': 'result', 'result': {'status': 'SUCCESS', 'response': final}}], True, None),
            ('vibe', [{'type': 'message', 'role': 'assistant', 'sessionId': 'v1',
                'content': [{'type': 'text', 'text': final}]}], None, 'v1'),
            ('kiro', [{'type': 'metadata', 'data': {'sessionId': 'sess-abc'}},
                {'type': 'sessionUpdate', 'data': {'sessionId': 'sess-abc',
                 'update': {'sessionUpdate': 'agent_message_chunk',
                  'content': {'type': 'text', 'text': 'earlier'}}}},
                {'type': 'runFinished', 'data': {'sessionId': 'sess-abc',
                 'status': 'success', 'finalText': final}}], True, 'sess-abc'),
        )
        for kind, events, ok, session_id in cases:
            with self.subTest(kind=kind):
                expected = self.empty_result()
                expected.update(final=None if kind in ('kilo', 'vibe') else final, ok=ok,
                               last_text=final, terminal_report=final, session_id=session_id)
                if kind == 'claude':
                    expected['results'] = [final]
                if kind == 'cline':     # no request event seen: unknown, flags observed
                    expected.update(rate_limited=False)
                elif kind == 'kilo':    # real events, no step_start: known zero
                    expected.update(requests=0, request_buckets={},
                                    request_coverage='complete', rate_limited=False,
                                    terminal_report='')
                result = self.read(kind, events)
                self.assertEqual(result, expected)
                self.assertEqual(platforms.status_line(result['last_text']), ('DONE', 'complete'))

    def test_plaintext_malformed_json_redaction_and_tail(self):
        secret = 'ghp_' + 'a' * 36
        for kind in self.kinds:
            with self.subTest(kind=kind):
                result = self.read(kind, ['  first  ', '{broken json', None, '(' + secret + ')', 'last'])
                separator = '' if kind == 'agy' else '\n'
                self.assertEqual(result['last_text'], separator.join(
                    ['first', '{broken json', '(<redacted>)', 'last']))
                self.assertEqual(self.read(kind, ['x' * 1600])['last_text'], 'x' * 1500)
                error = 'Error: invalid model bogus'
                result = self.read(kind, [error])
                self.assertEqual(result['last_error'], error)
                self.assertTrue(result['model_unavailable'])
                result = self.read(kind, ['Add credits to continue. Try again in 2h'])
                self.assertTrue(result['credit_exhausted'])
                self.assertTrue(result['quota_hit'])
                self.assertEqual(result['retry_after'], 120)

    def test_plaintext_rate_limit_errors(self):
        for kind in self.kinds:
            for message in ('Error: Rate limit exceeded (HTTP 429)',
                            'error: rate_limited (HTTP 429). Try again in 2h'):
                with self.subTest(kind=kind, message=message):
                    result = self.read(kind, [message])
                    self.assertTrue(result['quota_hit'])
                    self.assertFalse(result['credit_exhausted'])
                    self.assertEqual(result['last_error'], message)
                    self.assertEqual(result['retry_after'],
                                     120 if '2h' in message else None)
            for message in ('Error: Invalid API key (from env var MISTRAL_API_KEY)',
                            'Document HTTP 429 rate limit handling'):
                with self.subTest(kind=kind, message=message):
                    self.assertFalse(self.read(kind, [message])['quota_hit'])

    def test_provider_capacity_errors_across_adapters(self):
        for message in ('Selected model is at capacity', 'Model at capacity',
                        'HTTP 429: Too Many Requests', 'HTTP 529',
                        'overloaded_error', 'Provider is overloaded. Try again in 2h'):
            for kind, event in provider_error_events(message):
                with self.subTest(kind=kind, event=event):
                    result = self.read(kind, [event])
                    self.assertTrue(result['quota_hit'])
                    self.assertFalse(result['model_unavailable'])
                    self.assertFalse(result['credit_exhausted'])
                    self.assertEqual(result['retry_after'], 120 if '2h' in message else None)
            for kind in self.kinds:
                with self.subTest(kind=kind, plaintext=message):
                    self.assertTrue(self.read(kind, ['Error: ' + message])['quota_hit'])

    def test_capacity_classification_excludes_permanent_errors_and_prose(self):
        for message in ('Invalid API key', 'model not found: bogus',
                        'AssertionError: expected 5290, got 1'):
            for kind, event in provider_error_events(message):
                with self.subTest(kind=kind, message=message):
                    self.assertFalse(self.read(kind, [event])['quota_hit'])
        for kind in self.kinds:
            with self.subTest(kind=kind):
                self.assertFalse(self.read(kind, [
                    'Document Selected model is at capacity and HTTP 529 handling'
                ])['quota_hit'])
        self.assertFalse(self.read('claude', [{'type': 'result', 'subtype': 'success',
            'result': 'Implemented overloaded_error handling'}])['quota_hit'])

    def test_structured_error_classification_preserves_protocol_differences(self):
        message = '429 rate limit exceeded. Try again in 2h'
        cases = (
            ('claude', {'type': 'rate_limit_event', 'rate_limit_info': {
                'status': 'rejected'}, 'message': message}, None, None),
            ('cline', {'type': 'error', 'message': message}, None, message),
            ('copilot', {'type': 'session.error', 'message': message}, None, None),
            ('codex', {'type': 'turn.failed', 'error': {'message': message}}, False, None),
            ('kilo', {'type': 'error', 'error': {'data': {'message': message}}}, None, message),
            ('agy', {'event': 'result', 'result': {'status': 'FAILED',
                 'response': message}}, False, None),
            ('vibe', {'type': 'error', 'sessionId': 'v1', 'message': message}, None, message),
            ('kiro', {'type': 'runError', 'data': {'sessionId': 's1',
                 'stage': 'prompt', 'message': message}}, False, message),
        )
        for kind, event, ok, last_error in cases:
            with self.subTest(kind=kind):
                result = self.read(kind, [event])
                self.assertTrue(result['quota_hit'])
                self.assertFalse(result['credit_exhausted'])
                self.assertEqual(result['retry_after'], 120)
                self.assertEqual(result['ok'], ok)
                self.assertEqual(result['last_error'], last_error)


class VibeTests(unittest.TestCase):
    def test_real_stream_write_file_effect_then_assistant_message(self):
        # Vibe 2.25.8 / codestral-latest, captured 2026-10-04 (mahler#710).
        records = (
            '{"type":"effect","title":"write_file",'
            '"sessionId":"4e158a39-0e81-8b61-5843-4110359e2b48",'
            '"detail":{"toolName":"write_file","kind":"file_write",'
            '"input":{"filePath":"/tmp/wt/hello.txt","content":"hi"}},'
            '"state":{"status":"completed","decision":"execute",'
            '"approvalSource":"bypass"}}\n'
            '{"type":"message","role":"assistant",'
            '"sessionId":"4e158a39-0e81-8b61-5843-4110359e2b48",'
            '"content":[{"type":"text","text":"DONE"}]}\n'
        )
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "stream.ndjson")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(records)
            summary = platforms.read_log(path, "vibe")
        self.assertEqual(summary["session_id"], "4e158a39-0e81-8b61-5843-4110359e2b48")
        self.assertEqual(summary["last_text"], "DONE")
        self.assertIsNone(summary["last_error"])

    def test_argv(self):
        with mock.patch.object(platforms, "vibe_exe", return_value="/app/vibe"):
            argv = platforms.vibe_argv({"kind": "vibe"}, "do it", "/wt", "build", 60)
            resumed = platforms.vibe_resume_argv({"kind": "vibe"}, "go", "/wt", "build", 60,
                                                 session_id="s9")
            fresh = platforms.vibe_resume_argv({"kind": "vibe"}, "go", "/wt", "build", 60)
        self.assertEqual(argv[:5], ["/app/vibe", "--prompt", "do it", "--workdir", "/wt"])
        for flag in ("--trust", "--auto-approve"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--max-price") + 1], "0")
        self.assertEqual(argv[argv.index("--output") + 1], "streaming")
        self.assertEqual(resumed[-2:], ["--resume", "s9"])
        self.assertNotIn("--resume", fresh)

    def test_env_isolates_home_and_pins_model(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(platforms, "HOME", d):
            os.makedirs(os.path.join(d, ".vibe"))
            with open(os.path.join(d, ".vibe", ".env"), "w") as fh:
                fh.write("MISTRAL_API_KEY=secret-key\n")
            run = os.path.join(d, "run")
            env = platforms.vibe_env({"kind": "vibe", "model": "codestral-latest"}, run, {})
            self.assertEqual(env["VIBE_HOME"], os.path.join(run, "vibe_home"))
            self.assertEqual(env["MISTRAL_API_KEY"], "secret-key")
            with open(os.path.join(env["VIBE_HOME"], "config.toml"), encoding="utf-8") as fh:
                cfg = fh.read()
            self.assertIn('active_model = "codestral-latest"', cfg)
            self.assertNotIn("secret-key", cfg)
            env = platforms.vibe_env({"kind": "vibe"}, run, {"MISTRAL_API_KEY": "x"})
            self.assertNotIn("MISTRAL_API_KEY", env)

    def test_429_is_quota_hit(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "l")
            with open(path, "w") as fh:
                fh.write(json.dumps({"type": "error", "message": "HTTP 429 Rate limit exceeded"}) + "\n")
            self.assertTrue(platforms.read_log(path, "vibe")["quota_hit"])


class KiroUsageProbeTests(unittest.TestCase):
    # Every Kiro reply below is synthetic (or of unknown origin), not a recorded
    # capture, so it cannot show that kiro-cli still answers this way. The
    # scheduled read's drift check does that (mahler#2347).

    def test_parse_kiro_usage_real_output(self):
        text = ("Estimated Usage | resets on 2026-11-01 | KIRO FREE\n"
                "Credits (0.23 of 50 covered in plan), 0.5%\n"
                "Manage your plan at https://app.kiro.dev/account/usage\n")
        samples = platforms.parse_kiro_usage(text)
        self.assertEqual(len(samples), 1)
        window, pct, resets = samples[0]
        self.assertEqual(window, "monthly")
        self.assertAlmostEqual(pct, 0.5, places=1)
        self.assertTrue(resets.startswith("2026-11-01"))

    def test_parse_kiro_usage_half_credit(self):
        text = "Credits (1.50 of 50 covered in plan), 3.0%"
        samples = platforms.parse_kiro_usage(text)
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0][0], "monthly")
        self.assertAlmostEqual(samples[0][1], 3.0, places=1)

    def test_parse_kiro_usage_no_credit_line(self):
        samples = platforms.parse_kiro_usage("No credit info here")
        self.assertEqual(samples, [])

    def test_parse_kiro_usage_empty(self):
        self.assertEqual(platforms.parse_kiro_usage(""), [])
        self.assertEqual(platforms.parse_kiro_usage(None), [])

    def test_parse_kiro_usage_uses_reset_date(self):
        text = "Estimated Usage | resets on 2026-12-15 | KIRO FREE\nCredits (25 of 50 covered in plan), 50.0%"
        samples = platforms.parse_kiro_usage(text)
        self.assertTrue(samples[0][2].startswith("2026-12-15"))

    def test_probe_kiro_not_installed(self):
        with mock.patch.object(platforms, "kiro_exe", return_value=None):
            self.assertEqual(platforms.probe_kiro(), [])

    def test_probe_kiro_parses_acp_jsonl(self):
        stdout = "\n".join([
            json.dumps({"type": "runStarted", "data": {"payloadSchema": "acp",
                "acpProtocolVersion": 1, "engine": "v2"}}),
            json.dumps({"type": "metadata", "data": {"sessionId": "s1",
                "contextUsagePercentage": 5.9}}),
            json.dumps({"type": "sessionUpdate", "data": {"sessionId": "s1",
                "update": {"sessionUpdate": "agent_message_chunk",
                 "content": {"type": "text",
                  "text": "Estimated Usage | resets on 2026-11-01 | KIRO FREE\n"}}}}),
            json.dumps({"type": "sessionUpdate", "data": {"sessionId": "s1",
                "update": {"sessionUpdate": "agent_message_chunk",
                 "content": {"type": "text",
                  "text": "Credits (0.23 of 50 covered in plan), 0.5%\n"}}}}),
            json.dumps({"type": "runFinished", "data": {"sessionId": "s1",
                "status": "success", "finalText": "Credits (0.23 of 50 covered in plan), 0.5%"}}),
        ])
        result = mock.Mock(returncode=0, stdout=stdout, stderr="")
        with mock.patch.object(platforms, "kiro_exe", return_value="/app/kiro-cli"), \
             mock.patch.object(platforms.subprocess, "run", return_value=result):
            samples = platforms.probe_kiro()
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0][0], "monthly")
        self.assertAlmostEqual(samples[0][1], 0.5, places=1)

    def test_probe_kiro_failed_run(self):
        result = mock.Mock(returncode=1, stdout="", stderr="error: keychain failure")
        with mock.patch.object(platforms, "kiro_exe", return_value="/app/kiro-cli"), \
             mock.patch.object(platforms.subprocess, "run", return_value=result):
            self.assertEqual(platforms.probe_kiro(), [])


class KiroReplyStatusTests(unittest.TestCase):
    """mahler#2347: ok, drift or unavailable. All replies are synthetic."""

    def probe(self, text="", returncode=0, error=None, stdout=None):
        if stdout is None:
            stdout = json.dumps({"type": "runFinished", "data": {"finalText": text}})
        result = mock.Mock(returncode=returncode, stdout=stdout, stderr="")
        with mock.patch.object(platforms, "kiro_exe", return_value="/app/kiro-cli"), \
                mock.patch.object(platforms.subprocess, "run", return_value=result,
                                  side_effect=error):
            return platforms.probe_kiro()

    def test_valid_replies_are_ok(self):
        head = "Estimated Usage | resets on 2026-11-01 | KIRO FREE\n"
        for text, pct in ((head + "Credits (0 of 50 covered in plan)", 0.0),
                          (head + "Credits (50 of 50 covered in plan)", 100.0),
                          ("Credits (1.5 of 50 covered in plan)", 3.0),
                          (head + "Credits (5 of 50 covered in plan)\nSign in to "
                           "https://app.kiro.dev to manage your plan", 10.0)):
            with self.subTest(text=text):
                u = self.probe(text)
                self.assertEqual((u.status, [s[1] for s in u]), ("ok", [pct]))

    def test_changed_replies_are_drift_and_carry_no_samples(self):
        line = "Credits (5 of 50 covered in plan)"
        for text in ("Usage: 5/50",
                     "Credits (0 of 0 covered in plan)",
                     "Credits (99 of 50 covered in plan)",
                     "Credits (1.2.3 of 50 covered in plan)",
                     f"resets on 2026-13-45\n{line}",
                     f"resets on Nov 1\n{line}",
                     "resets on 2026-02-30"):
            with self.subTest(text=text):
                u = self.probe(text)
                self.assertEqual((u.status, list(u)), ("drift", []))

    def test_command_and_login_failures_are_unavailable(self):
        cases = [{"error": platforms.subprocess.TimeoutExpired("kiro-cli", 30)},
                 {"error": OSError()},
                 {"text": "Credits (5 of 50 covered in plan)", "returncode": 1},
                 {"stdout": ""},
                 {"text": "   \n"}]
        cases += [{"text": t} for t in (
            "You are not logged in. Run kiro-cli login.", "Please sign in to continue.",
            "error: authentication required", "Signed out")]
        for case in cases:
            with self.subTest(case=case):
                u = self.probe(**case)
                self.assertEqual((u.status, list(u)), ("unavailable", []))
        with mock.patch.object(platforms, "kiro_exe", return_value=None):
            self.assertEqual(platforms.probe_kiro().status, "unavailable")


class KiroReadLogTests(unittest.TestCase):
    def test_kiro_run_finished_extracts_final_and_session(self):
        text = "STATUS: DONE finished"
        events = [
            {"type": "metadata", "data": {"sessionId": "sess-123"}},
            {"type": "sessionUpdate", "data": {"sessionId": "sess-123",
             "update": {"sessionUpdate": "agent_message_chunk",
              "content": {"type": "text", "text": "Starting work"}}}},
            {"type": "sessionUpdate", "data": {"sessionId": "sess-123",
             "update": {"sessionUpdate": "agent_message_chunk",
              "content": {"type": "text", "text": text}}}},
            {"type": "runFinished", "data": {"sessionId": "sess-123",
             "status": "success", "finalText": text, "stopReason": "end_turn"}},
        ]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "agent.log")
            with open(path, "w") as fh:
                for ev in events:
                    fh.write(json.dumps(ev) + "\n")
            res = platforms.read_log(path, "kiro")
        self.assertTrue(res["ok"])
        self.assertEqual(res["final"], text)
        self.assertEqual(res["session_id"], "sess-123")
        self.assertEqual(platforms.status_line(res["last_text"]), ("DONE", "finished"))

    def test_kiro_run_error_extracts_model_unavailable(self):
        events = [
            {"type": "runError", "data": {"sessionId": "s1", "stage": "prompt",
             "message": "Internal error (code -32603): Encountered an error in the response stream: The model 'nonexistent' is not available. Please use '/model' to select a different model and try again."}},
        ]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "agent.log")
            with open(path, "w") as fh:
                for ev in events:
                    fh.write(json.dumps(ev) + "\n")
            res = platforms.read_log(path, "kiro")
        self.assertFalse(res["ok"])
        self.assertTrue(res["model_unavailable"])

    def test_kiro_plaintext_error_captured(self):
        # Auth failures print "error: ..." to stderr (captured by 2>&1 in the log).
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "agent.log")
            with open(path, "w") as fh:
                fh.write("error: Security error: SecKeychainItemCreateFromContent\n")
            res = platforms.read_log(path, "kiro")
        self.assertEqual(res["last_error"],
                         "error: Security error: SecKeychainItemCreateFromContent")
        self.assertFalse(res["model_unavailable"])


class KiroFixtureTests(unittest.TestCase):
    """Fixture-based tests for kiro stream parsing against real kiro-cli output.

    The fixture at tests/fixtures/kiro.log contains a representative ACP v2
    stream-json log from kiro-cli 2.26.1+ (mahler#695). It exercises the full
    happy path: runStarted → metadata → sessionUpdate chunks → runFinished.
    """

    FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "kiro.log")

    def test_fixture_parses_successfully(self):
        """The fixture file parses without errors and returns a complete result."""
        res = platforms.read_log(self.FIXTURE, "kiro")
        self.assertIsNotNone(res)
        # All required keys must be present (contract from read_log).
        for key in ("final", "ok", "usage", "quota_hit", "credit_exhausted",
                    "overage", "retry_after", "last_text", "model", "session_id",
                    "last_error", "model_unavailable", "tokens", "cost_usd",
                    "credits", "quota_used"):
            self.assertIn(key, res, f"missing key: {key}")

    def test_fixture_extracts_session_id(self):
        """The session ID is read from the metadata event."""
        res = platforms.read_log(self.FIXTURE, "kiro")
        self.assertEqual(res["session_id"], "sess-695abc12")

    def test_fixture_run_succeeded(self):
        """runFinished with status=success sets ok=True."""
        res = platforms.read_log(self.FIXTURE, "kiro")
        self.assertTrue(res["ok"])

    def test_fixture_final_text_and_status_line(self):
        """finalText carries a STATUS: DONE line; status_line parses it correctly."""
        res = platforms.read_log(self.FIXTURE, "kiro")
        self.assertEqual(res["final"], "STATUS: DONE added kiro stream fixture and tests")
        verb, rest = platforms.status_line(res["last_text"])
        self.assertEqual(verb, "DONE")
        self.assertIn("kiro", rest)

    def test_fixture_no_errors(self):
        """A successful run has no quota hits, credit exhaustion, or last_error."""
        res = platforms.read_log(self.FIXTURE, "kiro")
        self.assertFalse(res["quota_hit"])
        self.assertFalse(res["credit_exhausted"])
        self.assertFalse(res["overage"])
        self.assertFalse(res["model_unavailable"])
        self.assertIsNone(res["last_error"])
        self.assertIsNone(res["retry_after"])

    def test_fixture_last_text_is_final_text(self):
        """last_text is sourced from runFinished.finalText when it is set.

        read_log uses res["final"] (from runFinished) over the accumulated chunk
        text when building last_text, so STATUS lines always appear there.
        """
        res = platforms.read_log(self.FIXTURE, "kiro")
        # finalText overrides the accumulated chunk text in last_text.
        self.assertIn("STATUS: DONE", res["last_text"])
        self.assertEqual(res["last_text"], res["final"])

    def test_fixture_no_quota_usage(self):
        """A normal run with no rate_limit events produces empty quota usage."""
        res = platforms.read_log(self.FIXTURE, "kiro")
        self.assertEqual(res["usage"], [])
        self.assertEqual(res["quota_used"], {})


class AgentSdkTests(unittest.TestCase):
    CONF = {"kind": "agent-sdk", "model": "claude-sonnet-5-6",
            "credit_pool": {"max_output_tokens": 4096}}

    def _log(self, lines):
        fd, path = tempfile.mkstemp()
        self.addCleanup(os.unlink, path)
        with os.fdopen(fd, "w") as fh:
            fh.write("\n".join(json.dumps(x) if not isinstance(x, str) else x for x in lines))
        return platforms.read_log(path, "agent-sdk")

    def test_argv(self):
        with mock.patch.object(platforms, "sdk_run_exe", return_value="/bin/mahler-sdk-run"):
            argv = platforms.argv_for(self.CONF, "p", "/wt", "build", 60, run_dir="/runs/1")
        self.assertEqual(argv[:9], ["/bin/mahler-sdk-run", "--prompt-file", "/runs/1/prompt.md",
                                    "--cwd", "/wt", "--model", "claude-sonnet-5-6",
                                    "--project-settings", "--max-output-tokens"])
        self.assertEqual(argv[9], "4096")
        denied = [argv[i + 1] for i, a in enumerate(argv) if a == "--disallowed-tool"]
        # Command stems first, then Read/Edit path rules (mahler#2071).
        self.assertEqual(denied, platforms.CLAUDE_DENY + platforms.claude_path_rules(
            platforms.blocked_paths("/wt", keep=["/runs/1"])))

    def test_credit_model_fallback(self):
        for role in (None, "build", "plan"):
            self.assertEqual(platforms.credit_model({}, role), "claude-sonnet-5-6")

    RETENTION = ('API Error: 400 {"type":"error","error":{"type":"invalid_request_error",'
                 '"message":"In order to access this model, your organization or workspace '
                 'must have data retention enabled"},"request_id":"req_011429credit429"}')

    def test_data_retention_400_is_model_unavailable_not_quota(self):
        self.assertTrue(platforms.is_model_unavailable(self.RETENTION))
        log = self._log([{"type": "result", "usage": None, "total_cost_usd": None,
                          "is_error": True, "errors": [self.RETENTION]}])
        self.assertTrue(log["model_unavailable"])
        self.assertIn("must have data retention enabled", log["model_diagnostic"])
        self.assertFalse(log["ok"])
        self.assertFalse(log["quota_hit"])
        self.assertFalse(log["credit_exhausted"])

    def test_no_max_tokens_and_not_resumable(self):
        conf = {"kind": "agent-sdk", "model": "m"}
        with mock.patch.object(platforms, "sdk_run_exe", return_value="x"):
            self.assertNotIn("--max-output-tokens", platforms.argv_for(conf, "p", "/wt", "build", 60))
        self.assertFalse(platforms.supports_resume(conf)) if hasattr(platforms, "supports_resume") else None
        with self.assertRaises(ValueError):
            platforms.resume_argv_for(conf, "p", "/wt", "build", 60)

    def test_read_log_text_status_and_cost(self):
        log = self._log([
            {"type": "AssistantMessage", "content": [{"text": "working"}]},
            {"type": "AssistantMessage", "content": [{"text": "STATUS: DONE"}, {"id": "tool"}]},
            {"type": "result", "usage": {"input_tokens": 10, "output_tokens": 5},
             "total_cost_usd": 0.12, "is_error": False}])
        self.assertTrue(log["ok"])
        self.assertEqual(log["final"], "STATUS: DONE")
        self.assertEqual(log["cost_usd"], 0.12)
        self.assertEqual(log["tokens"]["out"], 5)
        self.assertFalse(log["credit_exhausted"])

    def test_read_log_keeps_assistant_results(self):
        texts = ["PARENT-EVIDENCE:\n- met | Docs | verified\nEND-PARENT-EVIDENCE\nSTATUS: DONE",
                 "STATUS: DONE"]
        log = self._log([{"type": "AssistantMessage", "content": [{"text": text}]}
                         for text in texts])
        self.assertEqual(log["results"], texts)
        self.assertEqual(log["final"], texts[-1])

    def test_read_log_credit_error(self):
        log = self._log([{"type": "result", "usage": None, "total_cost_usd": None,
                          "is_error": True,
                          "credit_error": "Your credit balance is too low to access the API"}])
        self.assertFalse(log["ok"])
        self.assertTrue(log["credit_exhausted"])

    def test_config_default(self):
        conf = config.load("/nonexistent/config.toml")["platforms"]["claude-api"]
        self.assertEqual(conf["kind"], "agent-sdk")
        self.assertFalse(conf["enabled"])
        self.assertNotIn("provider", conf)


class CodexOfferedModelsTests(unittest.TestCase):
    def test_codex_offered_models_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = os.path.join(tmp, "models_cache.json")
            with open(cache_file, "w") as f:
                json.dump({"models": [
                    {"slug": "gpt-5.6-luna", "display_name": "Luna"},
                    {"slug": "gpt-5.6-terra"},
                    {"id": "gpt-reserve"},
                ]}, f)
            models = platforms.codex_offered_models(home=tmp)
            self.assertEqual(models, {"gpt-5.6-luna", "gpt-5.6-terra", "gpt-reserve"})

    def test_codex_offered_models_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(platforms.codex_offered_models(home=tmp))

    def test_codex_offered_models_malformed_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = os.path.join(tmp, "models_cache.json")
            with open(cache_file, "w") as f:
                f.write("not json")
            self.assertIsNone(platforms.codex_offered_models(home=tmp))

    def test_codex_offered_models_account_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = os.path.join(tmp, "models_cache.json")
            with open(cache_file, "w") as f:
                json.dump({"models": [{"slug": "gpt-6-astra"}]}, f)
            cfg = {"accounts": {"work": {"env": {"CODEX_HOME": tmp}}}}
            models = platforms.codex_offered_models(account="work", cfg=cfg)
            self.assertEqual(models, {"gpt-6-astra"})

    def test_codex_offered_models_work_account_defaults_to_codex_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            codex_dir = os.path.join(tmp, ".codex")
            os.mkdir(codex_dir)
            with open(os.path.join(codex_dir, "models_cache.json"), "w") as f:
                json.dump({"models": [{"slug": "gpt-6-default"}]}, f)
            cfg = {"accounts": {"work": {"env": {}}}}
            with mock.patch.dict(os.environ, {"HOME": tmp}, clear=False):
                os.environ.pop("CODEX_HOME", None)
                self.assertEqual(
                    platforms.codex_home(account="work", cfg=cfg),
                    codex_dir,
                )
                self.assertEqual(
                    platforms.codex_offered_models(account="work", cfg=cfg),
                    {"gpt-6-default"},
                )

    def test_variant_routing_with_fixture_models_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = os.path.join(tmp, "models_cache.json")
            with open(cache_file, "w") as f:
                json.dump({"models": [{"slug": "gpt-5.6-luna"}]}, f)

            cfg = copy.deepcopy(config.DEFAULTS)
            cfg["accounts"] = {"personal": {"env": {"CODEX_HOME": tmp}}}
            cfg["platforms"]["codex-low"] = {
                "enabled": True, "kind": "codex", "model": "gpt-5.6-luna",
                "tier": 1, "quota_group": "codex", "metered": False,
                "variants": ["gpt-5.6-luna", "gpt-6-luna@low"],
            }
            cfg["routing"] = {"build": ["codex-low/gpt-5.6-luna/default", "codex-low/gpt-6-luna/low"]}
            cfg = config.resolve_platforms(cfg)

            # Available variant routes normally
            self.assertIn("codex-low/gpt-5.6-luna/default", router.candidates(cfg, "build"))
            # Unavailable variant is skipped during routing
            self.assertNotIn("codex-low/gpt-6-luna/low", router.candidates(cfg, "build"))

            led = Ledger(":memory:")
            self.addCleanup(led.close)

            # Picking available variant succeeds
            picked, _ = router.pick(cfg, led, "build", candidate_order=["codex-low/gpt-5.6-luna/default"])
            self.assertEqual(picked, "codex-low/gpt-5.6-luna/default")

            # Picking unavailable variant is skipped with visible reason
            picked, reasons = router.pick(cfg, led, "build", candidate_order=["codex-low/gpt-6-luna/low"])
            self.assertIsNone(picked)
            self.assertTrue(any("not in login's models_cache.json" in r for r in reasons))

            # Pinned unavailable variant is skipped with visible reason
            picked, reasons = router.pick(cfg, led, "build", pin="codex-low/gpt-6-luna/low")
            self.assertIsNone(picked)
            self.assertTrue(any("not in login's models_cache.json" in r for r in reasons))

class CodexDefaultModelTests(unittest.TestCase):
    """Tests for platforms.codex_default_model (mahler#1972)."""

    def codex_default_model(self, account=None, cfg=None, env=None, home=None):
        from mahler import platforms
        return platforms.codex_default_model(account=account, cfg=cfg, env=env, home=home)

    def test_top_level_model_when_no_profile(self):
        # config.toml with top-level model set
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {}
            cfg_path = os.path.join(tmp, "config.toml")
            with open(cfg_path, "w") as f:
                f.write('model = "gpt-5.6-sol"\n')
            result = self.codex_default_model(home=tmp, cfg=cfg)
            self.assertEqual(result, "gpt-5.6-sol")

    def test_profile_model_takes_precedence(self):
        # config.toml with profile.model set
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {}
            cfg_path = os.path.join(tmp, "config.toml")
            with open(cfg_path, "w") as f:
                f.write('profile = "personal"\n[profiles.personal]\nmodel = "gpt-5.6-luna"\n')
            result = self.codex_default_model(home=tmp, cfg=cfg)
            self.assertEqual(result, "gpt-5.6-luna")

    def test_missing_config_toml_returns_none(self):
        # No config.toml exists - use temp dir as home (no .codex subdir)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {}
            result = self.codex_default_model(home=tmp, cfg=cfg)
            self.assertIsNone(result)

    def test_invalid_toml_returns_none(self):
        # config.toml with invalid TOML
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {}
            cfg_path = os.path.join(tmp, "config.toml")
            with open(cfg_path, "w") as f:
                f.write("this is not valid toml {{{" + "\n")
            result = self.codex_default_model(home=tmp, cfg=cfg)
            self.assertIsNone(result)

    def test_no_model_returns_none(self):
        # config.toml with no model field - use home param so codex_home uses this dir
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {}
            cfg_path = os.path.join(tmp, "config.toml")
            with open(cfg_path, "w") as f:
                f.write("active = true" + "\n")
            result = self.codex_default_model(home=tmp, cfg=cfg)
            self.assertIsNone(result)

    def test_empty_model_returns_none(self):
        # config.toml with empty model - use home param
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {}
            cfg_path = os.path.join(tmp, "config.toml")
            with open(cfg_path, "w") as f:
                f.write('model = ""' + "\n")
            result = self.codex_default_model(home=tmp, cfg=cfg)
            self.assertIsNone(result)

    def test_per_account_codex_home(self):
        # Per-account CODEX_HOME via cfg accounts env
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"accounts": {"myacct": {"env": {"CODEX_HOME": tmp}}}}
            cfg_path = os.path.join(tmp, "config.toml")
            with open(cfg_path, "w") as f:
                f.write('model = "gpt-4o"' + "\n")
            result = self.codex_default_model(cfg=cfg, account="myacct")
            self.assertEqual(result, "gpt-4o")

    def test_env_codex_home(self):
        # CODEX_HOME from env
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {}
            cfg_path = os.path.join(tmp, "config.toml")
            with open(cfg_path, "w") as f:
                f.write('model = "gpt-5.6-mini"\n')
            env = {"CODEX_HOME": tmp}
            result = self.codex_default_model(env=env, cfg=cfg)
            self.assertEqual(result, "gpt-5.6-mini")

    def test_home_parameter(self):
        # home parameter directly
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {}
            cfg_path = os.path.join(tmp, "config.toml")
            with open(cfg_path, "w") as f:
                f.write('model = "gpt-5.6-sonnet"\n')
            result = self.codex_default_model(home=tmp, cfg=cfg)
            self.assertEqual(result, "gpt-5.6-sonnet")

