"""Live rule 7: every command the CLI registers has a live scenario, or a stated reason why not.

Runs offline in the default test run, so adding a command without a scenario fails the
ordinary PR build, not only the nightly live job.
"""

from __future__ import annotations

import re

from tests.e2e.command_tree import leaf_commands
from tests.e2e.live import test_acl, test_live
from tests.e2e.live.scenario import EXCLUDED


def _scenario_marks():
    tests = [obj for module in (test_live, test_acl) for name, obj in vars(module).items() if name.startswith("test_")]
    for obj in tests:
        for mark in getattr(obj, "pytestmark", []):
            if mark.name == "scenario":
                yield mark
            elif mark.name == "parametrize":
                for value in mark.args[1]:
                    yield from (m for m in getattr(value, "marks", ()) if m.name == "scenario")


def _covered() -> set[str]:
    return {command for mark in _scenario_marks() for command in mark.kwargs["covers"]}


def test_every_command_has_a_live_scenario():
    missing = leaf_commands() - _covered() - EXCLUDED.keys()
    assert not missing, f"commands with no live scenario and no exclusion: {sorted(missing)}"


def test_scenarios_only_name_commands_that_exist():
    assert not _covered() - leaf_commands(), sorted(_covered() - leaf_commands())


def test_exclusions_name_real_commands_and_give_a_reason():
    for command, reason in EXCLUDED.items():
        assert command in leaf_commands() and reason.strip(), command


def test_scenario_ids_are_unique_and_well_formed():
    ids = [mark.args[0] for mark in _scenario_marks()]
    assert len(ids) == len(set(ids)), sorted(i for i in ids if ids.count(i) > 1)
    assert all(re.fullmatch(r"[a-z0-9_]+(\.[a-z0-9_]+)+|[a-z0-9_]+", i) for i in ids), ids
