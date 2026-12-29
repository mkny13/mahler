"""Coverage of the settings documented by the example configuration."""

from pathlib import Path
import re
import unittest

import tests
from mahler import config


EXAMPLE = Path(__file__).resolve().parents[1] / 'config.example.toml'
# routing_mode is a scalar rather than a table; it is checked separately.
TOP_LEVEL_TABLE_EXCEPTIONS = {'routing_mode': 'scalar, not a table'}
# All project defaults are public settings.
DEFAULT_KEY_EXCEPTIONS = {}


def missing_settings(text, defaults):
    tables = set()
    project_keys = set()
    section = ()
    for line in text.splitlines():
        line = re.sub(r'^\s*#\s?', '', line).strip()
        table = re.fullmatch(r'\[([a-zA-Z0-9_-]+)(?:\.[^]]+)?\](?:\s*#.*)?', line)
        if table:
            section = tuple(line.split(']', 1)[0].lstrip('[').split('.'))
            tables.add(section[0])
            if len(section) > 1 and section[0] == 'defaults':
                project_keys.add(section[1])
            continue
        key = re.match(r'^([a-zA-Z0-9_-]+)\s*=', line)
        if key and section == ('defaults',):
            project_keys.add(key.group(1))
    expected_tables = {key for key, value in defaults.items() if isinstance(value, dict)}
    return (expected_tables - tables - TOP_LEVEL_TABLE_EXCEPTIONS.keys(),
            defaults['defaults'].keys() - project_keys - DEFAULT_KEY_EXCEPTIONS.keys())


class ConfigExampleTests(unittest.TestCase):
    def test_default_tables_and_project_keys_are_documented(self):
        tables, keys = missing_settings(EXAMPLE.read_text(), config.DEFAULTS)
        self.assertEqual(tables, set(), f'missing tables: {sorted(tables)}')
        self.assertEqual(keys, set(), f'missing project defaults: {sorted(keys)}')

    def test_missing_key_is_reported(self):
        defaults = {'defaults': {'existing': True, 'missing': False}}
        self.assertEqual(missing_settings('[defaults]\n# existing = true\n', defaults),
                         (set(), {'missing'}))


if __name__ == '__main__':
    unittest.main()
