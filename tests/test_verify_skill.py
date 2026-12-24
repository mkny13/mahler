"""The verify skill must run exactly the commands in CLAUDE.md's Verify block (mahler#2396)."""

from pathlib import Path
import re
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent


def documented_commands(text):
    """Commands, in order, from the first fenced block under `## Verify`."""
    section = re.search(r"^## Verify[ \t]*\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    block = section and re.search(r"^```\w*[ \t]*\n(.*?)^```", section.group(1),
                                  re.MULTILINE | re.DOTALL)
    lines = block.group(1).splitlines() if block else []
    return [line.strip() for line in lines if line.strip()]


def skill_commands(text):
    """Commands, in order, from the skill's numbered list.

    An item that is not just one `command` is returned as written, so it cannot match
    a documented command or drop out of the comparison unnoticed."""
    items = re.findall(r"^[ \t]*\d+[.)][ \t]+(.*?)[ \t]*$", text, re.MULTILINE)
    return [re.sub(r"\A`([^`]+)`\Z", r"\1", item) for item in items]


class VerifySkillContractTests(unittest.TestCase):
    def setUp(self):
        self.documented = documented_commands(
            (REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8"))
        self.skill_text = (REPO_ROOT / ".claude/skills/verify/SKILL.md").read_text(
            encoding="utf-8")

    def test_skill_lists_the_documented_commands_in_order(self):
        self.assertTrue(self.documented, "no commands found under CLAUDE.md's ## Verify")
        self.assertEqual(skill_commands(self.skill_text), self.documented)

    def test_missing_added_reordered_or_reworded_entries_do_not_match(self):
        lines = self.skill_text.splitlines()
        first, *_, last = [i for i, line in enumerate(lines) if re.match(r"\d+\. ", line)]
        swapped = list(lines)
        swapped[first], swapped[last] = lines[last], lines[first]
        variants = {
            "missing": lines[:last] + lines[last + 1:],
            "added": lines[:last + 1] + ["8. `python3 -m mahler.extra`"] + lines[last + 1:],
            "added without backticks": lines[:last + 1] + ["8. Run the linter"] + lines[last + 1:],
            "reordered": swapped,
            "reworded": lines[:last] + [lines[last] + " if it is quick"] + lines[last + 1:],
        }
        for name, variant in variants.items():
            with self.subTest(name):
                self.assertNotEqual(skill_commands("\n".join(variant)), self.documented)

    def test_only_the_verify_block_is_read_from_the_documentation(self):
        block = "```bash\nmake a\n\nmake b\n```\n"
        self.assertEqual(
            documented_commands(f"## Setup\n```\nno\n```\n## Verify\n\n{block}Text\n## Next\n"),
            ["make a", "make b"])
        for name, text in {
            "no section": f"## Checks\n{block}",
            "no block in section": f"## Verify\nText\n## Next\n{block}",
        }.items():
            with self.subTest(name):
                self.assertEqual(documented_commands(text), [])


if __name__ == "__main__":
    unittest.main()
