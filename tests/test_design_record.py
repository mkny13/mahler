"""Mechanical checks for the decision-record amendment convention."""

import datetime
from pathlib import Path
import posixpath
import re
import subprocess
import unittest
from urllib.parse import unquote, urlsplit

import tests
from mahler.console import state


ROOT = Path(__file__).resolve().parents[1]
HEADING = re.compile(r"^### (D[0-9]+)\b")
HEADING_GAPS = {"D32", "D37", "D38", "D42", "D48", "D49"}
# Code, tests and docs cite these IDs. A decision whose rule moves elsewhere
# keeps its heading as a stub, so none of them may disappear.
DECISION_IDS = [f"D{number}" for number in range(1, 53)
                if f"D{number}" not in HEADING_GAPS]
DECISION_IDS += ["D54", "D56", "D57", "D58", "D59", "D61", "D63", "Decision 2132"]
DESIGN_URL_PATH = "/mkny13/mahler/blob/main/DESIGN.md"
FENCED = re.compile(r"^[ \t]*(```|~~~).*?^[ \t]*\1[ \t]*$", re.MULTILINE | re.DOTALL)
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)(?:(?!\n[ \t]*\n).)+?(?<!`)\1(?!`)", re.DOTALL)
LINK_TARGET = re.compile(
    r"\]\(\s*(<[^>\n]+>|[^\s)]+)"
    r"|^[ \t]*\[[^\]\n]+\]:[ \t]*(<[^>\n]+>|\S+)",
    re.MULTILINE,
)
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


def missing_decisions(text):
    found = set(re.findall(r"^### (D\d+|Decision \d+)\b", FENCED.sub("", text), re.MULTILINE))
    return [decision for decision in DECISION_IDS if decision not in found]


def heading_anchors(markdown):
    """The anchors GitHub gives a document's headings."""
    anchors = set()
    for title in re.findall(r"^#{1,6}[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$",
                            FENCED.sub("", markdown), re.MULTILINE):
        title = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", title)
        slug = re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")
        anchor, repeat = slug, 0
        while anchor in anchors:
            repeat += 1
            anchor = f"{slug}-{repeat}"
        anchors.add(anchor)
    return anchors


def design_links(markdown, document):
    """Yield (target, path, anchor) for each link to a DESIGN.md heading.

    `document` is the repository-relative path that relative links start from.
    """
    for match in LINK_TARGET.finditer(CODE_SPAN.sub("", FENCED.sub("", markdown))):
        target = (match.group(1) or match.group(2)).strip("<>")
        url = urlsplit(target)
        if not url.fragment:
            continue
        if url.netloc:
            if url.netloc != "github.com" or url.path != DESIGN_URL_PATH:
                continue
            path = "DESIGN.md"
        elif url.path:
            path = posixpath.normpath(
                posixpath.join(posixpath.dirname(document), unquote(url.path)))
        else:
            path = document
        if posixpath.basename(path) == "DESIGN.md":
            yield target, path, unquote(url.fragment)


def broken_design_links(markdown, document, anchors):
    return [target for target, path, anchor in design_links(markdown, document)
            if path != "DESIGN.md" or anchor not in anchors]


def linking_documents():
    tracked = subprocess.run(["git", "ls-files", "-z", "--", "docs"], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
    return ["DESIGN.md", "README.md", "ARCHITECTURE.md", "ROADMAP.md",
            *(name for name in tracked.split("\0") if name.endswith(".md"))]


class DesignRecordTests(unittest.TestCase):
    def test_checked_in_record(self):
        self.assertEqual([], design_errors((ROOT / "DESIGN.md").read_text()))

    def test_consolidated_rules_have_no_stale_wording(self):
        text = (ROOT / "DESIGN.md").read_text()
        normalized = " ".join(text.casefold().split())
        for phrase in ("(Rule 6)", "Schema/design only", "schema and storage only",
                       "future runner"):
            with self.subTest(phrase=phrase):
                self.assertFalse(phrase.casefold() in normalized, f"stale phrase: {phrase}")

    def test_autonomy_links_to_owner_stop_rule(self):
        text = (ROOT / "DESIGN.md").read_text()
        section = text.split("### D13 — Autonomy", 1)[1].split("\n### ", 1)[0]
        self.assertIn("#d52--waiting-on-the-world-is-not-waiting-on-you-mahler1259", section)

    def test_dispatch_authority_and_state_destination(self):
        text = (ROOT / "DESIGN.md").read_text()
        d2 = text.split("### D2 — ", 1)[1].split("\n### ", 1)[0]
        d5 = text.split("### D5 — ", 1)[1].split("\n### ", 1)[0]
        self.assertIn("sole autonomous dispatch authority", d2)
        self.assertIn("ARCHITECTURE.md#persistent-state", d5)

    def test_every_decision_keeps_its_heading(self):
        self.assertEqual([], missing_decisions((ROOT / "DESIGN.md").read_text()))

    def test_consolidated_decisions_are_linked_stubs(self):
        text = (ROOT / "DESIGN.md").read_text()
        sections = {
            match.group(1): match.group(0)
            for match in re.finditer(r"^### (D\d+)\b[^\n]*\n.*?(?=^### |^## |\Z)",
                                     text, re.MULTILINE | re.DOTALL)
        }
        for decision, targets in {"D26": ("D25", "D47"), "D34": ("D23",),
                                  "D35": ("D23",), "D50": ("D40",)}.items():
            with self.subTest(decision=decision):
                section = sections[decision]
                self.assertLess(len(section.encode("utf-8")), 1200)
                self.assertRegex(section, r"(?m)^\*\*Status:\*\* ")
                anchors = {anchor for _, _, anchor in design_links(section, "DESIGN.md")}
                for target in targets:
                    self.assertTrue(heading_anchors(sections[target].splitlines()[0]) & anchors,
                                    f"{decision} must link to {target}")
                if decision == "D50":
                    self.assertIn("docs/audits/desktop-gate-options-1172.md",
                                  [unquote(urlsplit((m.group(1) or m.group(2)).strip("<>")).path)
                                   for m in LINK_TARGET.finditer(section)])

    def test_missing_decision_heading_is_reported(self):
        text = "\n".join(f"### {decision} — Rule\n" for decision in DECISION_IDS)
        self.assertEqual([], missing_decisions(text))
        self.assertEqual(["D8"], missing_decisions(text.replace("### D8 ", "#### D8 ")))
        self.assertEqual(["D5"], missing_decisions(text.replace("### D5 ", "### D500 ")))
        self.assertEqual(["Decision 2132"], missing_decisions(
            text.replace("### Decision 2132 — Rule", "```\n### Decision 2132 — Rule\n```")))

    def test_design_anchor_links_resolve(self):
        anchors = heading_anchors((ROOT / "DESIGN.md").read_text())
        checked = 0
        for name in linking_documents():
            text = (ROOT / name).read_text()
            checked += len(list(design_links(text, name)))
            with self.subTest(document=name):
                self.assertEqual([], broken_design_links(text, name, anchors))
        self.assertTrue(checked, "expected links to DESIGN.md headings")

    def test_console_design_link_resolves(self):
        anchors = heading_anchors((ROOT / "DESIGN.md").read_text())
        link = f"[D8]({state.DESIGN_D8})"
        self.assertEqual(1, len(list(design_links(link, "mahler/console/state.py"))))
        self.assertEqual([], broken_design_links(link, "mahler/console/state.py", anchors))
        self.assertEqual([state.DESIGN_D8], broken_design_links(
            link, "mahler/console/state.py", heading_anchors("### D8 — Renamed\n")))

    def test_broken_design_anchor_is_reported(self):
        anchors = heading_anchors("### D8 — Platforms, quota (mahler#1)\n")
        good = "d8--platforms-quota-mahler1"
        cases = (
            ("DESIGN.md", "#{}"),
            ("README.md", "DESIGN.md#{}"),
            ("docs/audits/a.md", "../../DESIGN.md#{}"),
            ("docs/audits/a.md", "https://github.com/mkny13/mahler/blob/main/DESIGN.md#{}"),
        )
        for document, target in cases:
            for link in ("[a\nb]({})", "[a](<{}>)", "[a]: {}", '[a]({} "title")'):
                with self.subTest(document=document, target=target, link=link):
                    self.assertEqual([], broken_design_links(
                        link.format(target.format(good)), document, anchors))
                    broken = target.format("d8--renamed")
                    self.assertEqual([broken], broken_design_links(
                        link.format(broken), document, anchors))
        # The heading exists, but the path doesn't lead to DESIGN.md.
        self.assertEqual([f"../DESIGN.md#{good}"], broken_design_links(
            f"[a](../DESIGN.md#{good})", "docs/audits/a.md", anchors))
        # Code in the link text doesn't hide the link.
        self.assertEqual(["../../DESIGN.md#x"], broken_design_links(
            "[`DESIGN.md` D8](../../DESIGN.md#x)", "docs/audits/a.md", anchors))
        # Other documents, other repositories and quoted code aren't checked.
        for text in ("[a](#x)", "[a](design.md#x)", "[a](../../DESIGN.md)",
                     "[a](https://github.com/x/y/blob/main/DESIGN.md#x)",
                     "`[a](../../DESIGN.md#x) [b](//[c)`",
                     "```\n[a](../../DESIGN.md#x)\n```"):
            with self.subTest(text=text):
                self.assertEqual([], broken_design_links(text, "docs/audits/a.md", anchors))

    def test_heading_anchors_follow_github(self):
        text = ("### D8 — Platforms, `quota` & [routing](x.md) (mahler#1)\n#### History\n"
                "```sh\n# not a heading\n```\n#### History\n## snake_case ##\n")
        self.assertEqual({"d8--platforms-quota--routing-mahler1", "history", "history-1",
                          "snake_case"}, heading_anchors(text))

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
