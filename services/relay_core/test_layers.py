"""Which way the packages of this service may import each other."""

import ast
import unittest
from pathlib import Path

_CORE_DIR = Path(__file__).parent


def find_modules_importing(directory: Path, name: str) -> list[str]:
    """Return the modules under *directory* that import a module or a symbol
    whose dotted path contains *name*. Tests are left out."""
    found = []
    for path in sorted(directory.rglob("*.py")):
        if path.name.startswith("test_") or path.name == "conftest.py" or "tests" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                imported = [node.module or "", *(alias.name for alias in node.names)]
            elif isinstance(node, ast.Import):
                imported = [alias.name for alias in node.names]
            else:
                continue
            if any(name in dotted_path for dotted_path in imported):
                found.append(str(path.relative_to(directory)))
                break
    return found


class TestCoreDoesNotKnowTheIntegrations(unittest.TestCase):
    def test_main_is_the_only_core_module_that_imports_one(self) -> None:
        self.assertEqual(find_modules_importing(_CORE_DIR, "integrations"), ["main.py"])


if __name__ == "__main__":
    unittest.main()
