"""The limits are written twice, once per side of the socket. They must agree."""

import re
from pathlib import Path

import pytest

from relay_core.user_code_sandbox import limits

_SANDBOX_LIMITS = (
    Path(__file__).resolve().parents[2] / "user_code_sandbox" / "src" / "limits.ts"
).read_text()


def _sandbox_limit(name: str) -> int:
    match = re.search(rf"export const {name} = ([\d_* ]+);", _SANDBOX_LIMITS)
    assert match, f"{name} is not in limits.ts"
    result = 1
    for factor in match.group(1).split("*"):
        result *= int(factor)
    return result


@pytest.mark.parametrize("name", [name for name in vars(limits) if name.startswith("MAX_")])
def test_both_sides_have_the_same_limit(name: str) -> None:
    assert getattr(limits, name) == _sandbox_limit(name)


def test_a_delivery_can_wait_for_one_preview_and_then_run() -> None:
    run_time_limit_s = _sandbox_limit("RUN_TIME_LIMIT_MS") / 1000
    assert 2 * run_time_limit_s < limits.DELIVERY_DEADLINE_S
    assert run_time_limit_s < limits.PREVIEW_DEADLINE_S
