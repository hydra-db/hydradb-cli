"""The CLI's command tree, read from ``hydradb --help`` the way a user would discover it."""

from __future__ import annotations

import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from functools import cache
from pathlib import Path

from tests.e2e.harness import run_cli

_PANEL_ROW = re.compile(r"^│ (\S+)\s{2,}")


def _subcommands(help_text: str) -> list[str]:
    names, inside = [], False
    for line in help_text.splitlines():
        if line.startswith("╭─ Commands"):
            inside = True
        elif line.startswith("╰"):
            inside = False
        elif inside and (match := _PANEL_ROW.match(line)):
            names.append(match.group(1))
    return names


@cache
def leaf_commands() -> frozenset[str]:
    """Every runnable command path, for example ``connectors resource add``."""
    home = Path(tempfile.mkdtemp(prefix="hydradb-e2e-help-"))
    leaves: set[str] = set()
    frontier: list[tuple[str, ...]] = [()]
    with ThreadPoolExecutor(max_workers=16) as pool:
        while frontier:
            runs = list(pool.map(lambda path: (path, run_cli([*path, "--help"], home=home)), frontier))
            frontier = []
            for path, run in runs:
                if run.code != 0:
                    raise RuntimeError(run.describe())
                children = _subcommands(run.stdout)
                if path and not children:
                    leaves.add(" ".join(path))
                frontier.extend((*path, child) for child in children)
    return frozenset(leaves)
