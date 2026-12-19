"""The version lives in four places; a release that updates three of them is caught here."""

from __future__ import annotations

import re
from pathlib import Path

import aiogit
from aiogit.core.protocol.upload_pack import AGENT

ROOT = Path(__file__).resolve().parent.parent


def _pyproject_version() -> str:
    # tomllib needs 3.11 and the package supports 3.10, so read the one line.
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version = "([^"]+)"', text, flags=re.MULTILINE)
    assert match, "pyproject.toml has no version line"
    return match.group(1)


def test_pyproject_and_package_version_agree() -> None:
    assert _pyproject_version() == aiogit.__version__


def test_agent_string_carries_the_major_minor_version() -> None:
    # The wire agent and User-Agent are "aiogit/<major>.<minor>".
    major_minor = ".".join(aiogit.__version__.split(".")[:2])
    assert AGENT == f"aiogit/{major_minor}"


def test_every_hard_coded_user_agent_matches_the_agent_string() -> None:
    # http.py cannot import AGENT (upload_pack imports it), so it repeats the literal; this keeps them equal.
    found: dict[str, list[str]] = {}
    for path in (ROOT / "src").rglob("*.py"):
        for literal in re.findall(r'"(aiogit/\d[^"]*)"', path.read_text(encoding="utf-8")):
            found.setdefault(literal, []).append(path.name)
    assert set(found) <= {AGENT}, found


def test_changelog_top_release_is_the_current_version() -> None:
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    released = re.findall(r"^## \[(\d+\.\d+\.\d+)\]", text, flags=re.MULTILINE)
    assert released, "CHANGELOG.md has no released heading"
    assert released[0] == aiogit.__version__
