"""Guard the owner-approved high-priority notification sites."""
import ast
from collections import Counter
from pathlib import Path
import unittest

import tests


ALLOWLIST = Counter([
    ("launch_health", "Mahler can't launch any runs: {}"),
    ("watchdog", "Mahler: {} run drawing paid extra usage"),
    ("backup", "Backup failed — {} {}"),
    ("backup", "Backup failed — mahler ledger"),
    ("finalize", "Mahler needs you — {} #{}"),
    ("finalize", "Mahler: {} is out of credits"),
    ("finalize", "Mahler: {} login expired"),
    ("review_fix", "Needs you — {} #{}"),
    ("api_credits", "Mahler: Anthropic API key rejected ({})"),
    ("usage", "{} login signed out ({})"),
    ("failures", "Post-merge deployment access denied: {}"),
    ("scheduler", "{}: project paths unreadable"),
    ("tick_health", "Mahler ticks are stale"),
])


def has_high(node):
    return any(isinstance(n, ast.Constant) and n.value == "high" for n in ast.walk(node))


def title_prefix(node):
    if isinstance(node, ast.IfExp):
        return title_prefix(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(part.value if isinstance(part, ast.Constant) else "{}"
                       for part in node.values)
    return ast.unparse(node)


class NotificationPriorityTests(unittest.TestCase):
    def test_only_approved_sites_request_high(self):
        found = Counter()
        for path in sorted((Path(__file__).resolve().parent.parent / "mahler").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    if any(kw.arg == "priority" and has_high(kw.value) for kw in node.keywords):
                        is_send = isinstance(node.func, ast.Attribute) and node.func.attr == "send"
                        index = 1 if is_send else 0
                        title = title_prefix(node.args[index]) if len(node.args) > index else "<no title>"
                        found[(path.stem, title)] += 1
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    args = node.args
                    positional = args.posonlyargs + args.args
                    defaults = list(zip(positional[-len(args.defaults):], args.defaults)) if args.defaults else []
                    defaults += list(zip(args.kwonlyargs, args.kw_defaults))
                    for arg, default in defaults:
                        if arg.arg == "priority" and default is not None and has_high(default):
                            found[(path.stem, f"<default:{node.name}>")] += 1
        self.assertEqual(found, ALLOWLIST)
