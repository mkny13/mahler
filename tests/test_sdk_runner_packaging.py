"""Exercise the real wheel/install gate, including broken distribution fixtures."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class SDKRunnerPackagingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._venv_directory = tempfile.TemporaryDirectory()
        cls.venv_template = Path(cls._venv_directory.name) / 'venv'
        subprocess.run([sys.executable, '-m', 'venv', str(cls.venv_template)],
                       check=True, timeout=60)

    @classmethod
    def tearDownClass(cls):
        cls._venv_directory.cleanup()

    def run_gate(self, replacement=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / 'checkout'
            (checkout / 'scripts').mkdir(parents=True)
            script = ROOT / 'scripts/verify_sdk_runner.sh'
            self.assertTrue(script.is_file(), 'packaging verification gate is missing')
            self.assertTrue(os.access(script, os.X_OK))
            shutil.copy2(script, checkout / 'scripts' / script.name)
            shutil.copytree(ROOT / 'sdk_runner', checkout / 'sdk_runner',
                            ignore=shutil.ignore_patterns('build', '*.egg-info', '__pycache__'))
            original_files = sorted(p.relative_to(checkout) for p in checkout.rglob('*'))
            manifest = checkout / 'sdk_runner/pyproject.toml'
            if replacement:
                before, after = replacement
                original = manifest.read_text()
                self.assertIn(before, original)
                manifest.write_text(original.replace(before, after))
            scratch = root / 'scratch'
            scratch.mkdir()
            unrelated = root / 'unrelated'
            unrelated.mkdir()
            # The opt-in test template must be reused, not silently ignored.
            wrapper_dir = root / 'bin'
            wrapper_dir.mkdir()
            python = wrapper_dir / 'python3'
            python.write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "-I" ] && [ "$2" = "-m" ] && [ "$3" = "venv" ]; then\n'
                '  echo "venv recreation is forbidden when a template is supplied" >&2\n'
                '  exit 97\n'
                'fi\n'
                f'exec {shlex.quote(sys.executable)} "$@"\n')
            python.chmod(0o755)
            result = subprocess.run(
                ['/bin/sh', str(checkout / 'scripts' / script.name)],
                cwd=unrelated,
                env={'PATH': f'{wrapper_dir}{os.pathsep}{os.environ["PATH"]}',
                     'TMPDIR': str(scratch),
                     'MAHLER_SDK_VENV_TEMPLATE': str(self.venv_template)},
                capture_output=True, text=True, timeout=180)
            self.assertEqual(list(scratch.iterdir()), [], 'gate leaked temporary files')
            self.assertEqual(sorted(p.relative_to(checkout) for p in checkout.rglob('*')),
                             original_files, 'build polluted the checkout')
            return result

    def test_installed_package_metadata_and_cli(self):
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('SDK runner packaging verified', result.stdout)

    def test_invalid_entry_point_fails(self):
        result = self.run_gate(('mahler_sdk_run:main', 'mahler_sdk_run:missing_main'))
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('entry point', result.stdout + result.stderr)

    def test_missing_readme_fails(self):
        result = self.run_gate(('readme = "README.md"\n', ''))
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('packaged README', result.stdout + result.stderr)

    def test_missing_packaged_module_fails(self):
        result = self.run_gate(('py-modules = ["mahler_sdk_run"]',
                                'py-modules = ["missing_runner"]'))
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('mahler_sdk_run', result.stdout + result.stderr)
