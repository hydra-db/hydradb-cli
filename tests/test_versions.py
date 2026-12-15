"""Every version the repository shows a user is the version it builds.

A release bumps ``pyproject.toml`` and ``__version__``. The README install
examples, the installer's examples and the bug-report placeholder must move
with them, or a user copies a command for an older release.
"""

import re
from pathlib import Path

import pytest

from hydradb_cli import __version__

ROOT = Path(__file__).resolve().parent.parent
_VERSION = r"\d+\.\d+\.\d+"

# (file, pattern): each match's group 1 is a version that must equal __version__.
_REFERENCES = [
    ("README.md", rf"releases/download/v({_VERSION})/"),
    ("README.md", rf"hydradb_cli-({_VERSION})-py3-none-any\.whl"),
    ("README.md", rf"HYDRADB_CLI_VERSION=({_VERSION})"),
    ("README.md", rf"# /// hydradb-cli ({_VERSION})"),
    ("README.md", rf"This is the latest release, ({_VERSION})\."),
    ("install.sh", rf"HYDRADB_CLI_VERSION=({_VERSION})"),
    ("install.sh", rf"Use a version like ({_VERSION})"),
    (".github/ISSUE_TEMPLATE/bug_report.yml", rf'placeholder: "hydradb-cli ({_VERSION})"'),
]


def test_pyproject_and_package_agree():
    # A regex, not tomllib: the CLI still supports Python 3.10.
    found = re.findall(rf'^version = "({_VERSION})"$', (ROOT / "pyproject.toml").read_text(), re.MULTILINE)
    assert found == [__version__]


@pytest.mark.parametrize(("path", "pattern"), _REFERENCES, ids=[f"{p}:{r}" for p, r in _REFERENCES])
def test_user_facing_version_references_match_the_package(path, pattern):
    found = re.findall(pattern, (ROOT / path).read_text())

    assert found, f"{path} no longer contains {pattern!r}; update this test with it"
    assert set(found) == {__version__}, f"{path} names {sorted(set(found))}, the package is {__version__}"
