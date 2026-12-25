import tempfile
import unittest
from pathlib import Path

import tests
from mahler import config


class PlanCheckTests(unittest.TestCase):
    def setUp(self):
        from mahler import plan_check
        self.plan_check = plan_check

    def test_size_and_goal_gate(self):
        for labels, minimum, goal, expected in (
            (["size:s"], "m", False, False),
            (["size:m"], "m", False, True),
            (["size:l"], "m", False, True),
            (["size:s"], "m", True, True),
            (["size:s"], "s", False, True),
            (["size:m"], "l", False, False),
            (["size:l"], "l", False, True),
            (["other"], "m", False, False),
        ):
            with self.subTest(labels=labels, minimum=minimum, goal=goal):
                self.assertEqual(self.plan_check.should_check(labels, minimum, goal), expected)

    def test_parse_status(self):
        cases = (
            ("STATUS: PASS", ("PASS", [])),
            ("1. Missing path\n2. Wrong dependency\nSTATUS: REVISE",
             ("REVISE", ["Missing path", "Wrong dependency"])),
            ("No status", (None, [])),
            ("STATUS: REVISE extra", (None, [])),
            ("STATUS: UNKNOWN", (None, [])),
            ("STATUS: REVISE\nSTATUS: REVISE extra", (None, [])),
            ("1. Old finding\nSTATUS: REVISE\nSTATUS: PASS", ("PASS", [])),
            ("STATUS: PASS\n1. New finding\nSTATUS: REVISE",
             ("REVISE", ["New finding"])),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(self.plan_check.parse_status(text), expected)

    def test_one_round_limit(self):
        for rounds, status, expected in (
            (0, "REVISE", "revise"),
            (1, "REVISE", "build"),
            (2, "REVISE", "build"),
            (0, "PASS", "build"),
            (0, None, "build"),
        ):
            with self.subTest(rounds=rounds, status=status):
                self.assertEqual(self.plan_check.next_action(rounds, status), expected)


class PlanCheckConfigTests(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(text)
            return config.load(path)

    def test_default_and_valid_thresholds(self):
        self.assertEqual(self.load("")["plan_check"]["min_size"], "m")
        for size in ("s", "m", "l"):
            with self.subTest(size=size):
                self.assertEqual(self.load(f'[plan_check]\nmin_size = "{size}"\n')
                                 ["plan_check"]["min_size"], size)

    def test_invalid_threshold_and_table(self):
        for text in ('[plan_check]\nmin_size = "xl"\n',
                     '[plan_check]\nmin_size = 1\n', 'plan_check = "m"\n'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "plan_check"):
                self.load(text)
