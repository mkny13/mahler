"""Repository-only guards for the current architecture map and its references."""

import argparse
import json
from io import StringIO
from unittest.mock import patch
from pathlib import Path
import re
import unittest
from urllib.parse import unquote, urlsplit

import tests

ROOT = Path(__file__).resolve().parents[1]
DOCUMENTS = ('ARCHITECTURE.md', 'ROADMAP.md', 'README.md', 'DESIGN.md')
# Documents below the root that DESIGN.md points to for evidence and detail.
REFERENCE_DOCS = ('docs/platforms/investigations.md', 'docs/post-merge-validation.md',
                  'docs/audits/maintenance-pass-decisions.md',
                  'docs/audits/desktop-gate-options-1172.md',
                  'docs/practices-audit.md', 'docs/release-feed.md',
                  'docs/console/design.md', 'docs/design-history.md')
# Operator guides and their accuracy audit; a guide need not link anywhere.
GUIDE_DOCS = ('docs/commands.md', 'docs/burst-safely.md', 'docs/post-merge-validation.md',
              'docs/build-caches.md', 'docs/trello-handoff.md', 'docs/team-api-credits.md',
              'docs/audits/2544-docs-accuracy.md')


def decision_claim_matches(architecture, design):
    numbers = decision_numbers(design)
    claim = re.search(r'decision record \(D1[–-]D(\d+)\)', architecture)
    return bool(numbers and claim and int(claim[1]) == max(numbers))


def decision_numbers(design):
    return list(map(int, re.findall(r'^### (?:D|Decision )(\d+)\b',
                                    design, re.MULTILINE)))


def missing_module_paths(architecture, module_dir):
    documented = set(re.findall(r'(?<![\w/])mahler/[a-zA-Z0-9_]+\.py\b', architecture))
    modules = {f'mahler/{path.name}' for path in module_dir.glob('*.py')
               if path.name != '__init__.py'}
    return modules - documented


def local_links(markdown):
    # Inline links/images and reference definitions; ignore fenced examples.
    markdown = re.sub(r'```.*?```', '', markdown, flags=re.DOTALL)
    targets = re.findall(r'\[[^\]\n]*\]\(\s*(<[^>]+>|[^\s)]+)', markdown)
    targets += re.findall(r'^\s*\[[^\]]+\]:\s*(<[^>]+>|\S+)', markdown, re.MULTILINE)
    for target in targets:
        url = urlsplit(target.strip('<>'))
        if not url.scheme and not url.netloc and url.path:
            yield unquote(url.path)


def broken_reference_links(document):
    """Links that don't resolve from the document's own directory."""
    return [path for path in local_links(document.read_text())
            if not (document.parent / path).exists()]


def component_paths(architecture):
    section = architecture.split('## Components\n', 1)[1].split('\n## ', 1)[0]
    for row in section.splitlines():
        if row.startswith('|'):
            cells = row.split('|')
            if len(cells) > 3:
                yield from re.findall(r'`([^`]+)`', cells[2])


class ArchitectureDocsTests(unittest.TestCase):
    def test_highest_decision_is_current(self):
        self.assertTrue(decision_claim_matches(
            (ROOT / 'ARCHITECTURE.md').read_text(), (ROOT / 'DESIGN.md').read_text()),
            'ARCHITECTURE decision record range must end at DESIGN’s highest decision')

    def test_repository_relative_links_resolve(self):
        for name in DOCUMENTS:
            paths = list(local_links((ROOT / name).read_text()))
            self.assertTrue(paths, f'{name}: expected repository-relative links')
            for path in paths:
                with self.subTest(document=name, path=path):
                    self.assertTrue((ROOT / path).exists(), f'{name}: broken link {path}')

    def test_reference_doc_links_resolve(self):
        for name in REFERENCE_DOCS:
            with self.subTest(document=name):
                document = ROOT / name
                self.assertTrue(list(local_links(document.read_text())),
                                f'{name}: expected repository-relative links')
                self.assertEqual(broken_reference_links(document), [])

    def test_operator_guide_links_resolve(self):
        for name in GUIDE_DOCS:
            with self.subTest(document=name):
                self.assertEqual(broken_reference_links(ROOT / name), [])

    def test_reference_link_guard_resolves_from_the_document(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as directory:
            document = Path(directory) / 'docs' / 'platforms' / 'evidence.md'
            document.parent.mkdir(parents=True)
            (Path(directory) / 'DESIGN.md').touch()
            document.write_text('[a](../../DESIGN.md#d8) [b](DESIGN.md#d8) [c](missing.md)\n')
            self.assertEqual(broken_reference_links(document), ['DESIGN.md', 'missing.md'])

    def test_shipped_component_paths_exist(self):
        paths = list(component_paths((ROOT / 'ARCHITECTURE.md').read_text()))
        self.assertTrue(paths)
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue((ROOT / path).exists(), f'Missing component: {path}')

    def test_all_top_level_modules_are_documented(self):
        architecture = (ROOT / 'ARCHITECTURE.md').read_text()
        self.assertEqual(missing_module_paths(architecture, ROOT / 'mahler'), set())

    def test_module_guard_detects_undocumented_module(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as directory:
            modules = Path(directory)
            for name in ('__init__.py', 'documented.py', 'missing.py'):
                (modules / name).touch()
            self.assertEqual(missing_module_paths('`mahler/documented.py`', modules),
                             {'mahler/missing.py'})

    def test_stale_claim_is_rejected_even_with_later_decision_out_of_order(self):
        design = '### D52 — latest\n### D15 — historical\n'
        self.assertFalse(decision_claim_matches('decision record (D1–D36)', design))
        self.assertTrue(decision_claim_matches('decision record (D1–D52)', design))

    def test_long_form_decision_rejects_stale_inventory(self):
        design = '### D61 — prior\n### Decision 2132 — later\n'
        self.assertFalse(decision_claim_matches('decision record (D1–D61)', design))
        self.assertTrue(decision_claim_matches('decision record (D1–D2132)', design))

    def test_link_guard_retains_broken_targets_and_ignores_external_links(self):
        links = list(local_links('[a](missing.md#anchor) [b](https://example.com/x) '
                                 '[c](#section)\n[d]: <docs/missing%20file.md>\n'))
        self.assertEqual(links, ['missing.md', 'docs/missing file.md'])
        self.assertTrue(all(not (ROOT / path).exists() for path in links))

    def test_component_guard_retains_missing_paths(self):
        paths = list(component_paths('## Components\n| Test | `mahler/missing.py` | role |\n'
                                     '## Next\n'))
        self.assertEqual(paths, ['mahler/missing.py'])
        self.assertFalse((ROOT / paths[0]).exists())

    def test_cli_inventory_matches_parser(self):
        from mahler.cli import build_parser
        parser = build_parser()
        commands = next(a.choices for a in parser._actions
                        if isinstance(a, argparse._SubParsersAction))
        architecture = (ROOT / 'ARCHITECTURE.md').read_text()
        section = architecture.split('### CLI command inventory\n', 1)[1].split('\n## ', 1)[0]
        documented = re.findall(r'`([a-z][a-z-]+)`', section)
        self.assertEqual(set(documented), set(commands))
        self.assertEqual(len(documented), len(set(documented)))

    def test_mcp_inventory_matches_protocol(self):
        from mahler.ledger import Ledger
        from mahler.mcp import serve
        request = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        output = StringIO()
        led = Ledger(':memory:')
        self.addCleanup(led.close)
        with patch('sys.stdin', StringIO(request + '\n')), patch('sys.stdout', output):
            serve({}, led)
        names = {tool['name'] for tool in json.loads(output.getvalue())['result']['tools']}
        architecture = (ROOT / 'ARCHITECTURE.md').read_text()
        row = next(line for line in architecture.splitlines() if line.startswith('| MCP server |'))
        documented = re.findall(r'`([^`]+)`', row.split('|')[3])
        self.assertEqual(set(documented), names)
        self.assertEqual(len(documented), len(names))

    def test_design_inventory_is_preserved(self):
        # Existing historical IDs, including allocation gaps, must survive reconciliation.
        numbers = decision_numbers((ROOT / 'DESIGN.md').read_text())
        expected = set(range(1, 53)) - {32, 37, 38, 42, 48, 49}
        self.assertTrue(expected <= set(numbers))
        self.assertEqual(len(numbers), len(set(numbers)))
