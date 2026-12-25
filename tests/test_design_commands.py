"""Hermetic guard for commands documented in DESIGN.md and its platform evidence."""

from pathlib import Path
import re
import shlex
import subprocess
import unittest

from tests.verify_hermes_contract import EXPECTED_OUTPUT, PINNED_COMMIT

REPO_ROOT = Path(__file__).resolve().parent.parent
DESIGN_PATH = REPO_ROOT / "DESIGN.md"
INVESTIGATIONS_PATH = REPO_ROOT / "docs" / "platforms" / "investigations.md"
SHELL_LANGS = {"", "bash", "sh", "shell", "console"}


def extract_python_script_paths(markdown_text: str) -> list[str]:
    """Extract script paths executed via `python3 <path>` in shell code blocks."""
    blocks = re.findall(r"```([a-zA-Z0-9_-]*)\n(.*?)```", markdown_text, re.DOTALL)
    paths = []
    for lang, code in blocks:
        if lang.strip().lower() not in SHELL_LANGS:
            continue
        for line in code.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                tokens = shlex.split(line)
            except ValueError:
                tokens = line.split()
            for i, token in enumerate(tokens):
                if token in ("python3", "python"):
                    for arg in tokens[i + 1 :]:
                        if arg.startswith("-"):
                            continue
                        if "/" in arg or arg.endswith(".py"):
                            paths.append(arg)
                        break
    return paths


def extract_hermes_verification_block(markdown_text: str) -> tuple[str, list[str]]:
    """Extract the pinned commit SHA and sanitized output lines from the investigations."""
    match_section = re.search(
        r"\*\*Executable pinned-source verification:\*\*.*?(?=\n\n\*\*|\n\n#|\Z)",
        markdown_text,
        re.DOTALL,
    )
    if not match_section:
        raise ValueError("Executable pinned-source verification section not found in investigations.md")
    section_text = match_section.group(0)

    commit_match = re.search(r"commit\s+`?([0-9a-f]{40})`?", section_text)
    commit_sha = commit_match.group(1) if commit_match else ""

    output_match = re.search(
        r"Sanitized output:\s*```(?:text)?\n(.*?)```", section_text, re.DOTALL
    )
    if not output_match:
        raise ValueError("Sanitized output block not found in investigations.md")
    output_lines = output_match.group(1).splitlines()
    return commit_sha, output_lines


class DesignCommandsTests(unittest.TestCase):
    def test_hermes_contract_constants_import_without_runtime_side_effects(self):
        probe = subprocess.run(
            [
                "python3",
                "-c",
                (
                    "import sys\n"
                    "before = list(sys.path)\n"
                    "from tests.verify_hermes_contract import EXPECTED_OUTPUT, PINNED_COMMIT\n"
                    "assert EXPECTED_OUTPUT and PINNED_COMMIT\n"
                    "assert sys.path == before, (before, sys.path)\n"
                    "assert 'mahler.platforms' not in sys.modules\n"
                ),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr or probe.stdout)

    def test_documented_python_commands_exist_and_not_ignored(self):
        paths = extract_python_script_paths(INVESTIGATIONS_PATH.read_text(encoding="utf-8"))
        self.assertTrue(len(paths) > 0, "Expected at least one python3 command in investigations.md")
        paths += extract_python_script_paths(DESIGN_PATH.read_text(encoding="utf-8"))
        for rel_path_str in paths:
            path = REPO_ROOT / rel_path_str
            self.assertTrue(
                path.is_file(),
                f"Documented command path does not exist in repo: {rel_path_str}",
            )
            res = subprocess.run(
                ["git", "check-ignore", "-q", rel_path_str],
                cwd=REPO_ROOT,
            )
            self.assertNotEqual(
                res.returncode,
                0,
                f"Documented command path is gitignored: {rel_path_str}",
            )

    def test_sanitized_output_matches_hermes_contract(self):
        content = INVESTIGATIONS_PATH.read_text(encoding="utf-8")
        _, output_lines = extract_hermes_verification_block(content)
        self.assertEqual(output_lines, list(EXPECTED_OUTPUT))

    def test_sanitized_output_guard_detects_trailing_spaces(self):
        content = INVESTIGATIONS_PATH.read_text(encoding="utf-8")
        mutated = content.replace(EXPECTED_OUTPUT[0], EXPECTED_OUTPUT[0] + " ", 1)
        _, output_lines = extract_hermes_verification_block(mutated)
        self.assertNotEqual(output_lines, list(EXPECTED_OUTPUT))

    def test_sanitized_output_guard_detects_inserted_blank_line(self):
        content = INVESTIGATIONS_PATH.read_text(encoding="utf-8")
        mutated = content.replace(EXPECTED_OUTPUT[0], EXPECTED_OUTPUT[0] + "\n", 1)
        _, output_lines = extract_hermes_verification_block(mutated)
        self.assertNotEqual(output_lines, list(EXPECTED_OUTPUT))

    def test_pinned_commit_matches_hermes_contract(self):
        content = INVESTIGATIONS_PATH.read_text(encoding="utf-8")
        commit_sha, _ = extract_hermes_verification_block(content)
        self.assertEqual(commit_sha, PINNED_COMMIT)
