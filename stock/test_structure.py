"""The layering modules depend on (docs/MODULES.md): services know no page, and
the shared view helpers know no view module."""
import ast
from pathlib import Path

from django.test import SimpleTestCase

APP = Path(__file__).parent


def imported(path):
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom):
            names.update((node.module or "").split("."))
            names.update(alias.name for alias in node.names)
    return {name for name in names if name == "views" or name.endswith("_views")}


class LayerTests(SimpleTestCase):
    def test_services_and_models_import_no_view_module(self):
        for folder in ("services", "models"):
            for path in (APP / folder).rglob("*.py"):
                self.assertEqual(imported(path), set(), path.name)

    def test_shared_view_helpers_import_no_view_module(self):
        self.assertEqual(imported(APP / "view_helpers.py"), set())
