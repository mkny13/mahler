"""Static guards against tests that accidentally pass without checking anything,
and against test runs that write into the state folder they start with, start the
real CLIs or scan the owner's folders."""
import ast
import os
from pathlib import Path
import shutil
import subprocess
import textwrap
import unittest

import tests
from mahler import atlas, config, presence


# Keys are file::test_name; exceptions must explain what successful execution proves.
ALLOWED = {
    'test_accounts.py::test_launch_accepts_a_platform_on_any_declared_account':
        'Account validation succeeds by returning without raising for both declared accounts.',
    'test_backup.py::test_optimize_and_checkpoint_does_not_raise':
        'Smoke test: SQLite optimization and checkpoint must complete without raising.',
    'test_console_state.py::test_refresh_skips_identical_fragments_but_clears_submitted_drafts':
        'Node executes deepStrictEqual assertions; subprocess check=True propagates failures.',
}
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
HELPER_PREFIXES = ('assert', 'check', '_assert', '_check')
TESTS = Path(__file__).parent
PACKAGE = TESTS.parent / 'mahler'
# Every path isolate_state() in tests/__init__.py moves.
STATE_PATHS = {'STATE', 'RUNS_DIR', 'DEFAULT_RUNS_DIR', 'WORKTREES', 'DB_PATH', 'CONFIG_PATH',
               'LOCK_PATH', 'ATTACHMENTS_DIR', 'TRELLO_POLL_LOCK_PATH'}
# Signed-in CLIs and the keychain: no test may start the real ones (mahler#2344).
LIVE_COMMANDS = ('agy', 'claude', 'cline', 'codex', 'copilot', 'gh', 'kilo', 'kiro-cli',
                 'security', 'vibe')


def body_nodes(function):
    """Inspect the executed body, not assertions hidden in nested definitions."""
    pending = list(function.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (*FUNCTIONS, ast.ClassDef, ast.Lambda)):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def import_positions(nodes, package):
    """Where import statements in `nodes` load `package` or one of its submodules."""
    positions = []
    for node in nodes:
        if isinstance(node, ast.Import):
            positions.extend((alias.lineno, alias.col_offset) for alias in node.names
                             if alias.name.split('.')[0] == package)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module.split('.')[0] == package:
            positions.append((node.lineno, node.col_offset))
    return positions


def import_order_problems(tree, filename):
    """Importing `tests` moves Mahler's state to a throwaway folder, so it must run
    before anything loads Mahler (mahler#2343). Only an unconditional module-level
    import counts; a Mahler import or helper that loads it counts wherever it is."""
    loads = import_positions(ast.walk(tree), 'mahler')
    loads += import_positions(ast.walk(tree), 'console_snapshot')
    isolates = import_positions(tree.body, 'tests')
    if not loads or isolates and min(isolates) < min(loads):
        return []
    return [f'{filename}:{min(loads)[0]} imports mahler before `import tests`']


def duplicate_definitions(tree, nodes):
    """Definitions that a later one in the same scope silently replaces: the
    tests in the first never run (mahler#2345). Only direct children of a scope
    count, so an if/else or try/except choosing one of two is fine."""
    scopes = [('class', [node for node in tree.body if isinstance(node, ast.ClassDef)])]
    scopes += [('test method', [node for node in owner.body
                                if isinstance(node, FUNCTIONS) and node.name.startswith('test_')])
               for owner in nodes if isinstance(owner, ast.ClassDef)]
    for kind, definitions in scopes:
        seen = {}
        for node in definitions:
            if node.name in seen:
                yield (node.lineno, node.name,
                       f'duplicate {kind} hides the one on line {seen[node.name]}')
            seen[node.name] = node.lineno


def problems(source, filename):
    tree = ast.parse(source, filename=filename)
    tree_nodes = list(ast.walk(tree))
    helpers = {node.name for node in tree_nodes
               if isinstance(node, FUNCTIONS)
               and node.name.startswith(HELPER_PREFIXES)}
    findings = list(duplicate_definitions(tree, tree_nodes))
    for function in tree_nodes:
        if not isinstance(function, FUNCTIONS) or not function.name.startswith('test_'):
            continue
        nodes = list(body_nodes(function))
        called = {id(node.func) for node in nodes if isinstance(node, ast.Call)}
        has_assertion = any(isinstance(node, ast.Assert) for node in nodes)
        for node in nodes:
            if isinstance(node, ast.Call):
                target = node.func
                if isinstance(target, ast.Name) and target.id in helpers:
                    has_assertion = True
                if not isinstance(target, ast.Attribute):
                    continue
                name = target.attr
                is_self = isinstance(target.value, ast.Name) and target.value.id == 'self'
                if (is_self and (name.startswith('assert') or name == 'fail')
                        or name.startswith('assert_')
                        or is_self and name in helpers):
                    has_assertion = True
                if name.startswith(('called_', 'not_called', 'has_calls', 'any_call')):
                    findings.append((node.lineno, function.name, 'mock assertion missing assert_ prefix'))
                if is_self and name == 'assertTrue' and len(node.args) >= 2:
                    message = node.args[1]
                    if not (isinstance(message, ast.JoinedStr)
                            or isinstance(message, ast.Constant) and isinstance(message.value, str)):
                        findings.append((node.lineno, function.name, 'assertTrue second argument is not a message literal'))
            elif isinstance(node, ast.Attribute) and id(node) not in called:
                if node.attr.startswith('assert_'):
                    findings.append((node.lineno, function.name, 'mock assertion referenced without calling it'))
                elif node.attr.startswith(('called_', 'not_called', 'has_calls', 'any_call')):
                    findings.append((node.lineno, function.name, 'mock assertion missing assert_ prefix'))
        if not has_assertion and f'{filename}::{function.name}' not in ALLOWED:
            findings.append((function.lineno, function.name, 'no assertion'))
    return ([f'{filename}:{line} {name}: {reason}' for line, name, reason in findings]
            + import_order_problems(tree, filename))


def import_time_nodes(tree):
    """Everything that runs when the module loads: not function or lambda bodies."""
    pending = [tree]
    while pending:
        node = pending.pop()
        if isinstance(node, (*FUNCTIONS, ast.Lambda)):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def state_path_problems(source, filename):
    """A module-level copy of a state path keeps the starting folder after a test
    moves it (mahler#2343). Look it up when it is needed instead."""
    tree = ast.parse(source, filename=filename)
    modules = {'config'} | {
        alias.asname for node in import_time_nodes(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names if alias.asname and alias.name.split('.')[-1] == 'config'}
    findings = set()
    for node in import_time_nodes(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or '').split('.')[-1] == 'config':
            findings.update((node.lineno, alias.name) for alias in node.names
                            if alias.name in STATE_PATHS)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and node.value:
            for read in import_time_nodes(node.value):
                if isinstance(read, ast.Attribute) and read.attr in STATE_PATHS:
                    owner = read.value
                    name = owner.attr if isinstance(owner, ast.Attribute) else getattr(owner, 'id', None)
                    if name in modules:
                        findings.add((read.lineno, read.attr))
    return [f'{filename}:{line} copies config.{name} at import time' for line, name in sorted(findings)]


class LiveAccessTests(unittest.TestCase):
    """What tests/__init__.py sets up, seen from inside a test run (mahler#2344)."""

    def test_live_commands_resolve_to_stand_ins(self):
        for name in LIVE_COMMANDS:
            with self.subTest(name=name):
                stand_in = os.path.join(tests.STAND_INS, name)
                self.assertEqual(stand_in, shutil.which(name))
                # By full path: a lookup that went wrong must not start the real one.
                result = subprocess.run([stand_in], capture_output=True, text=True, timeout=30)
                self.assertEqual((97, ''), (result.returncode, result.stdout))
                self.assertIn('blocked in tests', result.stderr)

    def test_default_scans_reach_no_owner_folder(self):
        self.assertEqual([], config.DEFAULTS['atlas']['scan_roots'])
        home = Path(config.HOME).resolve()
        for name, folder in (('atlas', atlas._history_dir()), ('presence', presence.CLAUDE_PROJECTS)):
            with self.subTest(name=name):
                self.assertEqual([], os.listdir(folder))
                self.assertFalse(Path(folder).resolve().is_relative_to(home), folder)


class SuiteHygieneTests(unittest.TestCase):
    def test_modules_have_assertions_and_isolate_state(self):
        findings = []
        for path in sorted(TESTS.glob('test_*.py')):
            findings.extend(problems(path.read_text(), path.name))
        self.assertEqual([], findings, '\n'.join(findings))

    def test_package_has_no_import_time_state_paths(self):
        findings = []
        for path in sorted(PACKAGE.rglob('*.py')):
            if path != PACKAGE / 'config.py':
                findings.extend(state_path_problems(path.read_text(), str(path.relative_to(PACKAGE.parent))))
        self.assertEqual([], findings, '\n'.join(findings))

    def test_exceptions_have_reasons(self):
        for name, reason in ALLOWED.items():
            with self.subTest(name=name):
                self.assertIsInstance(reason, str)
                self.assertTrue(reason.strip())

    def test_detector_rejects_false_greens(self):
        samples = [
            ('pass', 'no assertion'),
            ('def hidden():\n        assert False', 'no assertion'),
            ('async def hidden():\n        assert False', 'no assertion'),
            ('mock.called_once_with(1)', 'mock assertion missing assert_ prefix'),
            ('mock.called_once_with', 'mock assertion missing assert_ prefix'),
            ('mock.not_called()', 'mock assertion missing assert_ prefix'),
            ('mock.assert_called_once_with', 'mock assertion referenced without calling it'),
            ('mock.assert_not_called', 'mock assertion referenced without calling it'),
            ('self.assertTrue(actual, expected)', 'assertTrue second argument is not a message literal'),
            ('self.assertTrue(actual, 1)', 'assertTrue second argument is not a message literal'),
        ]
        for body, expected_problem in samples:
            with self.subTest(body=body):
                findings = problems('def test_example(self):\n    ' + body, 'sample.py')
                self.assertTrue(any(expected_problem in finding for finding in findings),
                                f'Expected {expected_problem!r} in {findings!r}')

    def test_detector_rejects_duplicate_definitions(self):
        test = '    def test_a(self):\n        self.fail()\n'
        samples = [
            ('class', f'class A:\n{test}class B:\n    pass\nclass A:\n{test}',
             ['sample.py:6 A: duplicate class hides the one on line 1']),
            ('class defined three times', 'class A: pass\n' * 3,
             ['sample.py:2 A: duplicate class hides the one on line 1',
              'sample.py:3 A: duplicate class hides the one on line 2']),
            ('test method', f'class A:\n{test}{test}',
             ['sample.py:4 test_a: duplicate test method hides the one on line 2']),
            ('async over sync test method', f'class A:\n{test}{test.replace("def", "async def")}',
             ['sample.py:4 test_a: duplicate test method hides the one on line 2']),
            ('test method of a nested class',
             'def make():\n' + textwrap.indent(f'class A:\n{test}{test}', '    '),
             ['sample.py:5 test_a: duplicate test method hides the one on line 3']),
        ]
        for name, source, expected in samples:
            with self.subTest(name=name):
                self.assertEqual(expected, problems(source, 'sample.py'))

    def test_detector_accepts_repeated_names_that_hide_no_test(self):
        test = '    def test_a(self):\n        self.fail()\n'
        samples = [
            ('same test in two classes', f'class A:\n{test}class B:\n{test}'),
            ('same class name in two functions',
             'def a():\n    class A: pass\ndef b():\n    class A: pass\n'),
            ('one of two classes chosen',
             'if FLAG:\n    class A: pass\nelse:\n    class A: pass\n'),
            ('property setter',
             'class A:\n    @property\n    def value(self): pass\n'
             '    @value.setter\n    def value(self, new): pass\n'),
        ]
        for name, source in samples:
            with self.subTest(name=name):
                self.assertEqual([], problems(source, 'sample.py'))

    def test_detector_accepts_assertions(self):
        samples = [
            'assert value', 'self.assertEqual(1, 1)', 'self.fail("bad")',
            'mock.assert_called_once_with(1)',
            'with self.assertRaises(ValueError):\n        action()',
            'with self.assertLogs():\n        action()',
            'with self.assertWarns(UserWarning):\n        action()',
            'self.assertTrue(value, "message")',
            'self.assertTrue(value, f"message {value}")',
            'check_result()', 'self._assert_result()',
        ]
        for body in samples:
            with self.subTest(body=body):
                source = ('def check_result(): pass\ndef _assert_result(): pass\n'
                          'def test_example(self):\n    ' + body)
                self.assertEqual([], problems(source, 'sample.py'))

    def test_import_order_detector_rejects_late_or_missing_isolation(self):
        samples = {
            'missing': 'from mahler import config',
            'missing, submodule': 'import mahler.config',
            'missing, nested': 'def helper():\n    from mahler.cli import build_parser',
            'late': 'from mahler import config\nimport tests',
            'late, same statement': 'import mahler, tests',
            'late, by submodule': 'from mahler import config\nfrom tests.test_trello import settings',
            'nested isolation': 'def helper():\n    import tests\nfrom mahler import config',
            'conditional isolation': 'try:\n    import tests\nexcept ImportError:\n    pass\nimport mahler',
            'relative isolation': 'from . import test_ship\nfrom mahler import config',
            'similar name': 'import tests_support\nimport mahler',
            'missing, console helper': 'import console_snapshot',
            'missing, from console helper': 'from console_snapshot import snapshot',
            'late, console helper': 'import console_snapshot\nimport tests',
            'late, from console helper': 'from console_snapshot import snapshot\nimport tests',
            'late, same statement with console helper': 'import console_snapshot, tests',
        }
        for name, source in samples.items():
            with self.subTest(name=name):
                findings = problems(source, 'sample.py')
                self.assertEqual(1, len(findings), findings)
                self.assertIn('imports mahler before `import tests`', findings[0])

    def test_import_order_detector_accepts_isolated_modules(self):
        samples = {
            'first': 'import json\nimport tests\nfrom mahler import config',
            'same statement': 'import tests, mahler',
            'by submodule': 'from tests.test_trello import settings\nfrom mahler import config',
            'nested Mahler import': 'import tests\ndef helper():\n    from mahler import cli',
            'no Mahler import': 'import json\nimport mahler_tools',
            'console helper': 'import tests\nimport console_snapshot',
            'from console helper': 'import tests\nfrom console_snapshot import snapshot',
            'same statement with console helper': 'import tests, console_snapshot',
        }
        for name, source in samples.items():
            with self.subTest(name=name):
                self.assertEqual([], problems(source, 'sample.py'))

    def test_state_path_detector_rejects_import_time_copies(self):
        samples = {
            'joined': 'from . import config\nROOT = os.path.join(config.STATE, "backups", "mahler")',
            'annotated': 'from . import config\nROOT: str = config.STATE',
            'extended': 'from . import config\nPATHS = []\nPATHS += [config.DB_PATH]',
            'inside a block': 'from . import config\ntry:\n    ROOT = config.WORKTREES\nexcept OSError:\n    pass',
            'class attribute': 'from . import config\nclass Store:\n    path = config.DB_PATH',
            'renamed module': 'from . import config as settings\nROOT = settings.STATE',
            'full module path': 'import mahler.config\nROOT = mahler.config.STATE',
            'imported by name': 'from .config import STATE',
        }
        samples.update({name: f'from . import config\nCOPY = config.{name}' for name in STATE_PATHS})
        for name, source in samples.items():
            with self.subTest(name=name):
                self.assertEqual(1, len(state_path_problems(source, 'sample.py')))

    def test_state_path_detector_accepts_call_time_lookups(self):
        samples = {
            'function': 'from . import config\ndef root():\n    path = config.STATE\n    return path',
            'method': 'from . import config\nclass Store:\n    def root(self):\n        path = config.STATE',
            'lambda': 'from . import config\nroot = lambda: config.STATE',
            'import in a function': 'def root():\n    from .config import STATE\n    return STATE',
            'another config value': 'from . import config\nLIMIT = config.HOST_MAX_CONCURRENT_CEILING',
            'another object': 'from . import machine\nSTATE = machine.STATE',
        }
        for name, source in samples.items():
            with self.subTest(name=name):
                self.assertEqual([], state_path_problems(source, 'sample.py'))
