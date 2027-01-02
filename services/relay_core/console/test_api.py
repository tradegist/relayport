"""Unit tests for the handler tools: how validation errors are reported."""

import logging
import unittest
from typing import Annotated, Any, Literal

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from yarl import URL

from relay_core.console.api import ApiError, json_errors, validation_error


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



class TestLoggedPathOfAFailure(unittest.IsolatedAsyncioTestCase):
    async def test_path_is_logged_as_it_was_sent_and_cut(self) -> None:
        """A signed-in user chooses the path: it must not write lines of its own."""
        @json_errors
        async def fail(_: web.Request) -> web.StreamResponse:
            raise RuntimeError("boom")

        app = web.Application()
        # As the id in a real path: any character but a slash.
        app.router.add_get("/console/api/{name}", fail)
        async with TestClient(TestServer(app)) as client:
            with self.assertLogs("console.api", logging.ERROR) as logs:
                resp = await client.get(
                    URL("/console/api/x%0A2027-01-01%20[INFO]%20made%20up?token=SECRET", encoded=True),
                )
                long_one = await client.get("/console/api/" + "a" * 7987)
        self.assertEqual((resp.status, long_one.status), (500, 500))
        first, second = (record.getMessage() for record in logs.records)
        self.assertEqual(first, "Console API GET /console/api/x%0A2027-01-01%20[INFO]%20made%20up failed")
        self.assertEqual(
            second, "Console API GET /console/api/" + "a" * 187 + "… (8000 characters) failed",
        )
