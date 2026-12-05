"""Packaging: every workspace member ships the Apache-2.0 licence text, the members that hold
code adapted from session-browser also ship the NOTICE, every member is one version, and the
YAML parser is a dev dependency only."""

from __future__ import annotations

import hashlib
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
MEMBERS = (
    "core",
    "adapters/sqlite",
    "adapters/postgres",
    "adapters/git",
    "connectors",
    "harvester",
    "evals",
    "server",
)
WITH_NOTICE = ("core", "connectors")  # they hold the code adapted from session-browser
APACHE_2_0 = "c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4"
VERSION = "1.0.0rc1"


def _project(member: str) -> dict[str, Any]:
    project: dict[str, Any] = tomllib.loads((ROOT / member / "pyproject.toml").read_text())[
        "project"
    ]
    return project


def test_the_members_are_the_workspace() -> None:
    root = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert tuple(root["tool"]["uv"]["workspace"]["members"]) == MEMBERS


def test_the_root_licence_is_the_apache_text() -> None:
    assert hashlib.sha256((ROOT / "LICENSE").read_bytes()).hexdigest() == APACHE_2_0


@pytest.mark.parametrize("member", MEMBERS)
def test_each_package_ships_the_licence(member: str) -> None:
    assert (ROOT / member / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()
    assert not (ROOT / member / "LICENSE").is_symlink()
    project = _project(member)
    assert project["license"] == "Apache-2.0"
    expected = ["LICENSE", "NOTICE"] if member in WITH_NOTICE else ["LICENSE"]
    assert project["license-files"] == expected


@pytest.mark.parametrize("member", WITH_NOTICE)
def test_the_notice_travels_with_the_adapted_code(member: str) -> None:
    assert (ROOT / member / "NOTICE").read_bytes() == (ROOT / "NOTICE").read_bytes()


def test_the_notice_names_every_adapted_file_that_exists() -> None:
    # every path the root NOTICE names (core/... and connectors/... ending .py) is a file
    paths = re.findall(r"\b(?:core|connectors)/[\w/]+\.py\b", (ROOT / "NOTICE").read_text())
    assert len(paths) >= 5
    assert [p for p in paths if not (ROOT / p).is_file()] == []


def test_every_package_is_one_version() -> None:
    assert {_project(member)["version"] for member in MEMBERS} == {VERSION}


def test_yaml_is_a_dev_dependency_only() -> None:
    root = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert any(d.startswith("pyyaml") for d in root["dependency-groups"]["dev"])
    for member in MEMBERS:
        project = _project(member)
        extras = [d for group in project.get("optional-dependencies", {}).values() for d in group]
        assert not any("yaml" in d.lower() for d in [*project["dependencies"], *extras])
