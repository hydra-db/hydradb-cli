"""How a live test declares its scenario id and the commands it exercises."""

from __future__ import annotations

import pytest


def scenario(scenario_id: str, *covers: str, finding: str | None = None) -> pytest.MarkDecorator:
    """Mark a live test.

    ``covers`` names the command paths the test drives (``"connectors resource add"``);
    the completeness test reads them. ``finding`` turns the test into a strict expected
    failure for a known product bug, reported as ``known_issue``.
    """
    return pytest.mark.scenario(scenario_id, covers=covers, finding=finding)


# Commands with no live scenario. Each needs a reason; an empty table is the goal.
EXCLUDED: dict[str, str] = {}
