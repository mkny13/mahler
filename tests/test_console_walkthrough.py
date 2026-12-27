"""Smoke test for the manual console walkthrough (mahler#596).

The walkthrough is manually triggered and never shipped, so it gets a
contract test rather than full coverage: an unknown platform fails fast
before any server or agent starts, and a known one launches with the JSON
output flags stripped and the fixture data in place (which also pins the
raw INSERTs to the ledger schema).
"""

import re
import json
import unittest
import urllib.request
from html.parser import HTMLParser
from unittest import mock

import tests
from mahler import console_walkthrough

from test_serve import make_cfg


class WalkthroughTests(unittest.TestCase):
    def test_walkthrough_does_not_import_the_test_suite(self):
        # Product code must not depend on tests/ (mahler#2379).
        import ast, inspect
        tree = ast.parse(inspect.getsource(console_walkthrough))
        imported = [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module]
        imported += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
        self.assertFalse([m for m in imported if m == "tests" or m.startswith("tests.")])

    def test_fixture_needs_you_renders_answer_controls(self):
        cfg = make_cfg()
        cfg.setdefault("platforms", {})["claude"] = {"kind": "claude"}

        def visit(_argv, **_kwargs):
            prompt = argv_for.call_args.args[1]
            url = re.search(r"http://127\.0\.0\.1:\d+", prompt).group()
            with urllib.request.urlopen(url + "/fragment?layout=desktop&view=needs") as response:
                html = response.read().decode()
            self.assertIn("Needs you item", html)
            self.assertRegex(html, r'data-act="answer"[^>]*data-number="302"')

        with mock.patch("mahler.console_walkthrough.platforms.argv_for",
                        return_value=["fake-agent"]) as argv_for, \
             mock.patch("mahler.console_walkthrough.subprocess.run", side_effect=visit):
            self.assertEqual(console_walkthrough.run(cfg, "claude"), 0)

    def test_fixture_phone_needs_you_shows_only_needs_you_items(self):
        cfg = make_cfg()
        cfg.setdefault("platforms", {})["claude"] = {"kind": "claude"}

        def visit(_argv, **_kwargs):
            prompt = argv_for.call_args.args[1]
            url = re.search(r"http://127\.0\.0\.1:\d+", prompt).group()
            with urllib.request.urlopen(url + "/?layout=phone&tab=needs") as response:
                html = response.read().decode()
            self.assertRegex(html, r'data-act="answer"[^>]*data-number="302"')
            self.assertNotIn(">Fail</button>", html)
            self.assertNotIn("What changed</span>", html)

        with mock.patch("mahler.console_walkthrough.platforms.argv_for",
                        return_value=["fake-agent"]) as argv_for, \
             mock.patch("mahler.console_walkthrough.subprocess.run", side_effect=visit):
            self.assertEqual(console_walkthrough.run(cfg, "claude"), 0)

    def test_fixture_backlog_renders(self):
        cfg = make_cfg()
        cfg.setdefault("platforms", {})["claude"] = {"kind": "claude"}

        def visit(_argv, **_kwargs):
            prompt = argv_for.call_args.args[1]
            url = re.search(r"http://127\.0\.0\.1:\d+", prompt).group()
            with urllib.request.urlopen(url + "/fragment?layout=desktop&view=backlog") as response:
                html = response.read().decode()
            self.assertIn("Walkthrough item", html)

            class Elements(HTMLParser):
                def __init__(self):
                    super().__init__()
                    self.lanes = []
                    self.buttons = []

                def handle_starttag(self, tag, attrs):
                    attrs = dict(attrs)
                    if "data-backlog-lane" in attrs:
                        self.lanes.append(json.loads(attrs["data-order"]))
                    if tag == "button" and attrs.get("data-act") == "queue_move":
                        self.buttons.append(attrs)

            elements = Elements()
            elements.feed(html)
            lane = next(lane for lane in elements.lanes if ["mahler", 301] in lane)
            self.assertGreaterEqual(len(lane), 2)
            enabled = {(b["data-number"], b["data-direction"]) for b in elements.buttons
                       if b["data-project"] == "mahler" and "disabled" not in b}
            self.assertIn((str(lane[0][1]), "down"), enabled)
            self.assertIn((str(lane[1][1]), "up"), enabled)
            self.assertIn((str(lane[1][1]), "top"), enabled)

        with mock.patch("mahler.console_walkthrough.platforms.argv_for",
                        return_value=["fake-agent"]) as argv_for, \
             mock.patch("mahler.console_walkthrough.subprocess.run", side_effect=visit):
            self.assertEqual(console_walkthrough.run(cfg, "claude"), 0)

    def test_unknown_platform_fails_fast(self):
        with mock.patch("mahler.console_walkthrough.subprocess.run",
                        side_effect=AssertionError("no agent should launch")):
            self.assertEqual(console_walkthrough.run({"platforms": {}}, "nope"), 1)

    def test_known_platform_launches_without_json_flags(self):
        cfg = make_cfg()
        cfg.setdefault("platforms", {})["claude"] = {"kind": "claude"}
        argv = ["fake-agent", "--output-format", "stream-json", "--verbose", "--json"]
        with mock.patch("mahler.console_walkthrough.platforms.argv_for",
                        return_value=argv) as argv_for, \
             mock.patch("mahler.console_walkthrough.subprocess.run") as run:
            rc = console_walkthrough.run(cfg, "claude")
        self.assertEqual(rc, 0)
        self.assertEqual(argv_for.call_args.args[0], {"kind": "claude"})
        launched = run.call_args.args[0]
        self.assertEqual(launched, ["fake-agent", "--verbose"])
        # The prompt must carry the fixture console's URL.
        self.assertIn("--verbose", launched)
        prompt = argv_for.call_args.args[1]
        self.assertIn("http://127.0.0.1:", prompt)
        for text in ("Running, Needs you, Capacity, Bottlenecks, Backlog, Built, More",
                     "Details", "Undo", "screenshot", "small fixes from code review",
                     "Something's wrong"):
            self.assertIn(text, prompt)

    def test_launch_uses_platform_account_environment(self):
        cfg = make_cfg()
        cfg.setdefault("accounts", {})["work"] = {
            "env": {"CODEX_HOME": "/isolated/work-codex"},
        }
        cfg.setdefault("platforms", {})["work-codex"] = {
            "kind": "codex", "account": "work",
        }
        with mock.patch.dict(console_walkthrough.config.os.environ, {
                "CODEX_HOME": "/personal/codex",
                "CLAUDE_CONFIG_DIR": "/personal/claude",
        }), mock.patch("mahler.console_walkthrough.platforms.argv_for",
                       return_value=["fake-agent"]), \
             mock.patch("mahler.console_walkthrough.subprocess.run") as run:
            rc = console_walkthrough.run(cfg, "work-codex")

        self.assertEqual(rc, 0)
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["CODEX_HOME"], "/isolated/work-codex")
        self.assertNotIn("CLAUDE_CONFIG_DIR", env)
