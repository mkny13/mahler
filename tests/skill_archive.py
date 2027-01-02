"""Build local skill archives and exercise the README installation commands."""

import re
import subprocess
import tarfile
from pathlib import Path


README = Path(__file__).resolve().parent.parent / "README.md"
SKILLS = Path(__file__).resolve().parent.parent / ".claude" / "skills"
ARCHIVE_URL = "https://codeload.github.com/mkny13/mahler/tar.gz/main"


def _keep_skill_member(member):
    if "__pycache__" in Path(member.name).parts:
        return None
    return member


def install_skill(name, temporary_directory):
    temporary_directory = Path(temporary_directory)
    archive = temporary_directory / "skills.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for skill in sorted(SKILLS.iterdir()):
            if skill.name != "__pycache__":
                tar.add(
                    skill,
                    arcname=f"mahler-main/.claude/skills/{skill.name}",
                    filter=_keep_skill_member,
                )

    matches = [
        line.strip()
        for line in README.read_text().splitlines()
        if "| tar " in line and line.rstrip().endswith(f"/{name}")
    ]
    if len(matches) != 1:
        raise AssertionError(
            f"expected one README install command for {name}, found {len(matches)}"
        )
    line = matches[0]

    urls = re.findall(r"https?://[^\s|]+", line)
    if urls != [ARCHIVE_URL]:
        raise AssertionError(f"unexpected archive URL for {name}: {urls}")

    command, removed = re.subn(r"curl\b[^|]*\|\s*", "", line, count=1)
    if removed != 1:
        raise AssertionError(f"README install command for {name} has no curl pipeline")

    home = temporary_directory
    result = subprocess.run(
        ["/bin/sh", "-c", command],
        cwd=home,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        input=archive.read_bytes(),
        capture_output=True,
        timeout=30,
    )
    if result.returncode:
        raise AssertionError(
            f"README install command for {name} failed "
            f"({result.returncode}): {result.stderr.decode(errors='replace')}"
        )
    return home / ".claude" / "skills" / name
