"""Unit tests for what a save asks Google. The routes are tested with the integration."""

from typing import get_args

from relay_core.console.notifiers.google_sheet_checks import (
    _FIELD_BY_PROBLEM,
    _STATUS_BY_PROBLEM,
)
from relay_core.notifier.google_sheet.sheet_access import SheetProblem


def test_every_problem_has_a_status_and_a_field() -> None:
    # mypy accepts a dict that lacks one of the keys.
    problems = set(get_args(SheetProblem))
    assert problems
    assert set(_STATUS_BY_PROBLEM) == problems
    assert set(_FIELD_BY_PROBLEM) == problems
