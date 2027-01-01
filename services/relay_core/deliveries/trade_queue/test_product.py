"""Which notifiers of the product use the trade queue, and what its package may import."""

import ast
import inspect
import unittest
from pathlib import Path

import relay_core
from relay_core.console.api import ApiError
from relay_core.console.notifiers.parsing import parse_create, parse_patch
from relay_core.console_db.notifiers import NotifierRow, StoreCorruptError
from relay_core.deliveries.trade_queue.test_support import OWNER, RecordingQueuedNotifier
from relay_core.notifier import REGISTRY
from relay_core.notifier.queued_notifier import QueuedNotifier
from relay_core.notifier.records import record_from_row
from relay_core.test_layers import find_modules_importing

_SERVICES_DIR = Path(relay_core.__file__).parents[1]
_TRADE_QUEUE_DIR = Path(__file__).parent


def _is_test_file(path: Path) -> bool:
    return path.name.startswith("test_") or path.name == "conftest.py" or "tests" in path.parts


def _find_queued_notifier_classes() -> list[str]:
    """Every class outside the tests that has ``QueuedNotifier`` as a base."""
    found = []
    for path in sorted(_SERVICES_DIR.rglob("*.py")):
        if _is_test_file(path) or "node_modules" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ClassDef) and any(
                "QueuedNotifier" in ast.unparse(base) for base in node.bases
            ):
                found.append(f"{path.relative_to(_SERVICES_DIR)}:{node.name}")
    return found


class TestQueuedNotifiersOfTheProduct(unittest.TestCase):
    def test_only_the_google_sheet_notifier_is_one(self) -> None:
        self.assertEqual(
            _find_queued_notifier_classes(),
            ["relay_core/notifier/google_sheet/notifier.py:GoogleSheetNotifier"],
        )

    def test_the_one_of_the_tests_is_in_a_file_the_image_leaves_out(self) -> None:
        """`.dockerignore` keeps every ``test_*.py`` of the service out of the image."""
        defined_in = Path(inspect.getfile(RecordingQueuedNotifier))
        self.assertTrue(defined_in.name.startswith("test_"))
        dockerignore = (_SERVICES_DIR.parent / ".dockerignore").read_text()
        self.assertIn("services/relay_core/**/test_*.py", dockerignore)

    def test_env_cannot_name_one(self) -> None:
        self.assertEqual(sorted(REGISTRY), ["webhook"])
        for notifier_class in REGISTRY.values():
            self.assertFalse(issubclass(notifier_class, QueuedNotifier))

    def test_stored_notifier_of_an_unknown_type_is_refused(self) -> None:
        row = NotifierRow(
            id="q1", owner_id=OWNER, type=RecordingQueuedNotifier.name, name="Sheet",
            enabled=True, relays=None, settings_json="{}", secrets_json="{}",
            created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
            turned_on_at=None, relayport_pause=None,
        )
        with self.assertRaisesRegex(StoreCorruptError, "unknown type"):
            record_from_row(row)

    def test_api_refuses_an_unknown_type(self) -> None:
        for notifier_type in (RecordingQueuedNotifier.name, "queued"):
            with self.subTest(type=notifier_type):
                body = {"type": notifier_type, "name": "Sheet", "settings": {}, "secrets": {}}
                with self.assertRaises(ApiError) as created:
                    parse_create(body)
                self.assertEqual(created.exception.status, 400)
                with self.assertRaises(ApiError) as patched:
                    parse_patch({"type": notifier_type, "name": "Sheet"})
                self.assertEqual(patched.exception.status, 400)


class TestWhatImportsWhat(unittest.TestCase):
    def test_what_a_user_request_reaches_does_not_go_through_every_owners_rows(self) -> None:
        importing = find_modules_importing(_TRADE_QUEUE_DIR, "all_owners")
        self.assertEqual(importing, ["failing_notifiers/pause_job.py", "upkeep.py", "worker.py"])

    def test_what_notify_imports_does_not_import_the_notifier_package(self) -> None:
        """``relay_core.notifier`` imports these while it is being imported itself."""
        importing = find_modules_importing(_TRADE_QUEUE_DIR, "relay_core.notifier")
        for module in ("queueing.py", "store.py", "wake.py", "alerts.py", "schema.py",
                       "limits.py", "trade_ids.py", "failing_notifiers/rules.py"):
            self.assertNotIn(module, importing)

    def test_queue_names_no_destination(self) -> None:
        for path in sorted(_TRADE_QUEUE_DIR.rglob("*.py")):
            if _is_test_file(path):
                continue
            text = path.read_text().lower()
            for word in ("google", "integrations"):
                self.assertNotIn(word, text, f"{path.name} names {word!r}")
