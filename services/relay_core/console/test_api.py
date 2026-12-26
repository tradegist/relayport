"""Unit tests for the handler tools: how validation errors are reported."""

import unittest
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from relay_core.console.api import ApiError, validation_error


class _Settings(BaseModel):
    size: int


class _Circle(BaseModel):
    kind: Literal["circle"]
    radius: int
    settings: _Settings | None = None


class _Square(BaseModel):
    kind: Literal["square"]
    side: int


_Shape = Annotated[_Circle | _Square, Field(discriminator="kind")]
_ADAPTER: TypeAdapter[_Shape] = TypeAdapter(_Shape)


def _error(data: object) -> ApiError:
    try:
        _ADAPTER.validate_python(data)
    except ValidationError as exc:
        return validation_error(exc, union_key="kind")
    raise AssertionError(f"{data!r} is valid")


class TestValidationErrorOfAUnion(unittest.TestCase):
    """The caller sent a body, not a union: no member name may show."""

    def test_each_member_is_validated_with_its_own_fields(self) -> None:
        self.assertIsInstance(_ADAPTER.validate_python({"kind": "circle", "radius": 1}), _Circle)
        self.assertIsInstance(_ADAPTER.validate_python({"kind": "square", "side": 1}), _Square)
        self.assertEqual(_error({"kind": "square", "radius": 1}).fields, {"side": "Field required"})

    def test_paths_do_not_name_the_member(self) -> None:
        error = _error({"kind": "circle", "radius": "x", "settings": {"size": "y"}})
        self.assertEqual(sorted(error.fields or {}), ["radius", "settings.size"])

    def test_missing_or_unknown_member_is_an_error_on_the_key(self) -> None:
        cases: list[tuple[dict[str, Any], str]] = [
            ({"radius": 1}, "Field required"),
            ({"kind": "line"}, "Input should be 'circle' or 'square'"),
            ({"kind": None}, "Input should be 'circle' or 'square'"),
        ]
        for data, message in cases:
            with self.subTest(data=data):
                error = _error(data)
                self.assertEqual((error.status, error.message), (400, "Invalid request"))
                self.assertEqual(error.fields, {"kind": message})

    def test_body_that_is_no_object(self) -> None:
        cases: list[object] = [[], "circle", None]
        for data in cases:
            with self.subTest(data=data):
                error = _error(data)
                self.assertIsNone(error.fields)
                self.assertEqual(error.message, "Input should be a valid dictionary")


if __name__ == "__main__":
    unittest.main()
