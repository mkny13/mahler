"""Deterministic plan-check gating and result handling."""

import re

from .router import SIZES


def should_check(labels, min_size, has_parent_goal):
    """Check goal children and items at or above the configured size."""
    threshold = SIZES[min_size]
    return has_parent_goal or any(
        SIZES.get(label.removeprefix("size:"), 0) >= threshold
        for label in labels if label.startswith("size:")
    )


def parse_status(final_text):
    """Read the last status line and numbered findings since the prior status."""
    lines = final_text.splitlines()
    status_lines = [i for i, line in enumerate(lines) if line.strip().startswith("STATUS:")]
    if not status_lines:
        return None, []
    last = status_lines[-1]
    match = re.fullmatch(r"STATUS: (PASS|REVISE)", lines[last].strip())
    if not match:
        return None, []
    start = status_lines[-2] + 1 if len(status_lines) > 1 else 0
    findings = []
    for line in lines[start:last]:
        finding = re.fullmatch(r"\s*\d+\.\s+(\S.*)", line)
        if finding:
            findings.append(finding.group(1).strip())
    return match.group(1), findings


def next_action(rounds_done, status):
    """A revision is allowed only before the first round has been used."""
    return "revise" if status == "REVISE" and rounds_done == 0 else "build"
