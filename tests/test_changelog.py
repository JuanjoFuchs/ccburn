"""Every released version has its notes in CHANGELOG.md.

0.9.0 shipped with release notes on GitHub but no CHANGELOG.md entry, and nothing noticed.
This test fails CI on any push where pyproject.toml's version has no `## [x.y.z]` heading,
so a version bump can't land without its changelog entry.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def project_version(pyproject_text: str) -> str:
    """The [project] version from pyproject.toml text (regex, so it runs on Python 3.10)."""
    section = re.search(r"^\[project\]\s*$(.*?)(?=^\[|\Z)", pyproject_text, re.M | re.S)
    assert section, "pyproject.toml has no [project] table"
    m = re.search(r'^version\s*=\s*"([^"]+)"', section.group(1), re.M)
    assert m, "pyproject.toml [project] has no version"
    return m.group(1)


def changelog_versions(changelog_text: str) -> set[str]:
    """Versions that have a `## [x.y.z]` heading."""
    return set(re.findall(r"^## \[([^\]]+)\]", changelog_text, re.M))


def test_project_version_reads_the_project_table_only():
    text = '[tool.x]\nversion = "9.9.9"\n\n[project]\nname = "ccburn"\nversion = "1.2.3"\n'
    assert project_version(text) == "1.2.3"


def test_changelog_versions_reads_level_two_headings_only():
    text = "# Changelog\n\n## [1.2.3] - 2026-01-01\n\n### [not-a-version]\n\n## [1.2.2] - 2025-12-01\n"
    assert changelog_versions(text) == {"1.2.3", "1.2.2"}


def test_current_version_has_a_changelog_entry():
    version = project_version((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    versions = changelog_versions((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"))
    assert version in versions, (
        f"CHANGELOG.md has no '## [{version}]' heading for the version in pyproject.toml. "
        "Add the release's notes before bumping or tagging."
    )
