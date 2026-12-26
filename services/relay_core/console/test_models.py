"""Unit tests for the web console API contract: the exported JSON Schema."""

import unittest
from typing import Any

from pydantic import BaseModel

from relay_core.console.models import WebhookNotifierPatch, WebhookSecretsPatch


def _allows_null(prop: dict[str, Any]) -> bool:
    return prop.get("type") == "null" or any(
        variant.get("type") == "null" for variant in prop.get("anyOf", [])
    )


def _properties(model: type[BaseModel]) -> dict[str, dict[str, Any]]:
    properties: dict[str, dict[str, Any]] = model.model_json_schema()["properties"]
    return properties


class TestPatchSchemaNullability(unittest.TestCase):
    """The generated TypeScript must offer null only where the server takes it."""

    def test_fields_that_reject_null_are_exported_without_null(self) -> None:
        cases: list[tuple[type[BaseModel], str]] = [
            (WebhookNotifierPatch, "name"),
            (WebhookNotifierPatch, "enabled"),
            (WebhookNotifierPatch, "settings"),
            (WebhookNotifierPatch, "secrets"),
            (WebhookSecretsPatch, "secret"),
        ]
        for model, field in cases:
            with self.subTest(model=model.__name__, field=field):
                prop = _properties(model)[field]
                self.assertFalse(_allows_null(prop), prop)
                self.assertNotIn("default", prop)
                self.assertNotIn(field, model.model_json_schema().get("required", []))

    def test_type_is_the_only_field_a_patch_must_have(self) -> None:
        self.assertEqual(WebhookNotifierPatch.model_json_schema()["required"], ["type"])

    def test_fields_where_null_means_something_keep_it(self) -> None:
        # relays: null = every relay. headerValue: null = clear it.
        cases: list[tuple[type[BaseModel], str]] = [
            (WebhookNotifierPatch, "relays"),
            (WebhookSecretsPatch, "headerValue"),
        ]
        for model, field in cases:
            with self.subTest(model=model.__name__, field=field):
                self.assertTrue(_allows_null(_properties(model)[field]))

    def test_ref_fields_stay_plain_refs(self) -> None:
        """A ``default`` next to ``$ref`` makes json-schema-to-typescript emit a
        duplicate interface (``WebhookSettings1``). ``schema_gen.py`` strips
        the per-property ``title``, so it is left out here too."""
        properties = _properties(WebhookNotifierPatch)
        for field, ref in (
            ("settings", "#/$defs/WebhookSettings"),
            ("secrets", "#/$defs/WebhookSecretsPatch"),
        ):
            with self.subTest(field=field):
                prop = {k: v for k, v in properties[field].items() if k != "title"}
                self.assertEqual(prop, {"$ref": ref})


if __name__ == "__main__":
    unittest.main()
