"""Mechanical checks for the decision-record amendment convention."""

import datetime
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
HEADING = re.compile(r"^### (D[0-9]+)\b")
HEADING_GAPS = {"D32", "D37", "D38", "D42", "D48", "D49"}
STATUS = re.compile(
    r"^\*\*Status:\*\* (?:"
    r"(?:Amended|Superseded) by (?P<decision>D[0-9]+) \((?P<decision_date>\d{4}-\d{2}-\d{2})\)"
    r"|Retired \((?P<retired_date>\d{4}-\d{2}-\d{2})\)"
    r"|Amended \((?P<issue_date>\d{4}-\d{2}-\d{2}), mahler#[1-9]\d*\)"
    r"): (?P<summary>\S.*\.)$"
)
REFERENCES = re.compile(
    r"\b(?:supersedes|amends|replaces)\s+(D\d+)\b"
    r"|\b(D\d+)(?:['’]s [^.]*?)?\s+is\s+(?:superseded|amended|replaced)\b",
    re.IGNORECASE,
)
DATA_HISTORY = re.compile(
    r"\bhistorical(?:ly)?\s+(?:"
    r"IDs|#930 skip|done rows|storage|prices|unmetered|"
    r"on the first quota or rate-limit error|"
    r"`uat` table|rows|`timeout`/`awaiting_self_update` failures|"
    r"legacy notes|machine\s+observations|CI|names|"
    r"base-slot(?: observations)?|passes|verdict storage|UAT passes|board activity"
    r")\b|\bhistorical(?:-table \(`uat`\)|/base-slot observations)",
    re.IGNORECASE,
)
OLD_WORDING = re.compile(r"\b(?:superseded|historical(?:ly)?)\b", re.IGNORECASE)


def design_errors(text):
    lines = text.splitlines()
    headings = {match.group(1) for line in lines if (match := HEADING.match(line))}
    sections = {}
    errors = []
    current = None
    in_lead = False
    in_history = False
    seen_history = False
    dates = []
    for number, line in enumerate(lines, 1):
        heading = HEADING.match(line)
        if heading:
            current = heading.group(1)
            sections[current] = {"status": set(), "body": []}
            in_lead, in_history, seen_history, dates = True, False, False, []
            continue
        if line.startswith("### ") or line.startswith("## "):
            current, in_lead, in_history = None, False, False
        if line.lstrip().startswith("**Status:**"):
            match = STATUS.fullmatch(line)
            if not current or not in_lead:
                errors.append(f"line {number}: misplaced status")
            if not match:
                errors.append(f"line {number}: malformed status")
                continue
            if re.search(r"[.!?]\s+\S", match.group("summary")):
                errors.append(f"line {number}: status must be one sentence")
            date = match.group("decision_date", "retired_date", "issue_date")
            date = next(value for value in date if value)
            try:
                datetime.date.fromisoformat(date)
            except ValueError:
                errors.append(f"line {number}: invalid date")
            if dates and date > dates[-1]:
                errors.append(f"line {number}: status order")
            dates.append(date)
            target = match.group("decision")
            for cited in re.findall(r"\bD\d+\b", line):
                if cited not in headings or cited in HEADING_GAPS:
                    errors.append(f"line {number}: unknown decision {cited}")
            if current and in_lead and target:
                sections[current]["status"].add(target)
            continue
        if in_lead:
            in_lead = False
        if not current:
            continue
        if line.startswith("#### "):
            if seen_history:
                errors.append(f"line {number}: History must be last and unique")
            in_history = line == "#### History"
            seen_history |= in_history
        sections[current]["body"].append((number, line, in_history))

    for source, section in sections.items():
        body = "\n".join(line for _, line, _ in section["body"])
        for match in REFERENCES.finditer(body):
            target = match.group(1) or match.group(2)
            if target not in sections or source not in sections[target]["status"]:
                errors.append(f"{source}: {target} lacks status naming {source}")
        current_text = "\n".join(
            line if not history else "" for _, line, history in section["body"]
        )
        for match in OLD_WORDING.finditer(DATA_HISTORY.sub("", current_text)):
            errors.append(f"{source}: old wording outside History: {match.group()}")
    return errors


class DesignRecordTests(unittest.TestCase):
    def test_checked_in_record(self):
        self.assertEqual([], design_errors((ROOT / "DESIGN.md").read_text()))

    def test_amendment_requires_status_on_target(self):
        missing = "### D23 — New\n\nThis supersedes D41's allowance.\n### D41 — Old\n\nRule.\n"
        self.assertTrue(design_errors(missing))
        fixed = missing.replace(
            "### D41 — Old\n", "### D41 — Old\n"
            "**Status:** Amended by D23 (2026-12-04): The allowance changed.\n"
        )
        self.assertEqual([], design_errors(fixed))
        passive = "### D23 — New\n\nD41's allowance is replaced.\n### D41 — Old\n\nRule.\n"
        self.assertTrue(design_errors(passive))
        superseded = passive.replace("is replaced", "is superseded")
        self.assertTrue(design_errors(superseded))

    def test_status_placement_grammar_and_reference(self):
        for status in (
            "\n**Status:** Amended by D23 (2026-12-04): Changed.",
            "**Status:** Amended by D23 (2026-12): Changed.",
            "**Status:** Amended by D32 (2026-12-04): Changed.",
            "**Status:** Amended by D23 (2026-99-04): Changed.",
        ):
            with self.subTest(status=status):
                text = f"### D41 — Old\n{status}\n### D23 — New\n"
                self.assertTrue(design_errors(text))

    def test_old_wording_requires_history(self):
        text = "### D1 — Rule\n\nThe historical rule is superseded.\n"
        self.assertTrue(design_errors(text))
        self.assertEqual([], design_errors(text.replace("\n\n", "\n#### History\n")))

    def test_status_variants_order_and_history_boundary(self):
        text = (
            "### D1 — Old\n"
            "**Status:** Amended (2026-12-05, mahler#12): The rule changed.\n"
            "**Status:** Superseded by D2 (2026-12-04): The rule was replaced.\n"
            "#### History\nThe historical rule is superseded.\n"
            "### D2 — New\n\nThis replaces D1.\n"
            "### D3 — Retired\n"
            "**Status:** Retired (2026-10-06): The rule ended.\n"
        )
        self.assertEqual([], design_errors(text))
        self.assertTrue(design_errors(text.replace("2026-12-05", "2026-12-03")))
        self.assertTrue(design_errors(text.replace("### D2", "#### More\nText.\n### D2")))
        self.assertTrue(design_errors(text.replace("The rule changed.", "The rule changed. Another change.")))
        self.assertTrue(design_errors(text.replace("The rule changed.", "See D49.")))
        self.assertTrue(design_errors(
            text.replace("The rule changed.", "See D49.") + "### D49 — Reserved\n"
        ))


if __name__ == "__main__":
    unittest.main()
