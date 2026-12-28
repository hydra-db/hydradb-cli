"""Unit tests for shared helpers in ``hydradb_cli.utils.common``."""

import pytest

from hydradb_cli.output import CommandFailed
from hydradb_cli.utils.common import validate_range


class TestValidateRange:
    @pytest.mark.parametrize("value", [0.0, 0.5, 1.0])
    def test_accepts_boundaries_and_midpoint(self, value):
        validate_range(value, "alpha", 0.0, 1.0)

    @pytest.mark.parametrize("value", [-0.1, 1.5, float("nan"), float("inf"), float("-inf")])
    def test_rejects_out_of_range_and_non_finite(self, value):
        with pytest.raises(CommandFailed):
            validate_range(value, "alpha", 0.0, 1.0)
