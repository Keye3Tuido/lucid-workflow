"""Check imports using Lucid's actual scripts root, including imports inside functions."""

import ast
import graphlib
import unittest
from importlib.util import resolve_name
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "lucid-workflow" / "scripts"


def local_imports(source, package, modules):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in modules:
                    yield alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level == 1 and not package:
                # The wheel wraps top-level scripts in lucid_workflow_cli.
                base = node.module or ""
            else:
                base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                child = f"{base}.{alias.name}" if base else alias.name
                if child in modules:
                    yield child
                elif base in modules:
                    yield base


class PythonArchitectureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        files = {}
        for path in SCRIPTS.rglob("*.py"):
            parts = path.relative_to(SCRIPTS).with_suffix("").parts
            name = ".".join(parts[:-1] if path.stem == "__init__" else parts)
            files[name] = path
        cls.graph = {}
        for name, path in files.items():
            package = name if path.stem == "__init__" else name.rpartition(".")[0]
            cls.graph[name] = set(local_imports(path.read_text(encoding="utf-8"), package, files))

    def test_resolves_scripts_root_and_package_imports(self):
        source = "import update_skill as updates\nfrom . import core\nfrom .service_control import stop"
        modules = {"coordination.core", "coordination.service_control", "update_skill"}
        self.assertEqual(set(local_imports(source, "coordination", modules)), modules)
        wheel = "from .workflow_schema import require_keys"
        self.assertEqual(set(local_imports(wheel, "", {"workflow_schema"})), {"workflow_schema"})

    def test_no_reverse_imports_or_cycles(self):
        for name, imports in self.graph.items():
            if name.split(".")[0] != "coordination":
                for target in imports:
                    self.assertNotEqual(target.split(".")[0], "coordination", f"{name} -> {target}")
        list(graphlib.TopologicalSorter(self.graph).static_order())

    def test_server_uses_forest_access_instead_of_the_structural_checker(self):
        server = self.graph["coordination.mcp_server"]
        self.assertFalse(server & {"check_doc_forest", "forest_knowledge", "forest_context", "knowledge_review"})
        self.assertIn("coordination.forest_access", server)
        self.assertIn("check_doc_forest", self.graph["coordination.forest_access"])
        self.assertIn("knowledge_review", self.graph["coordination.forest_access"])
        self.assertNotIn("coordination.mcp_server", self.graph["coordination.forest_access"])

    def test_schema_is_independent_of_storage_and_transport(self):
        self.assertEqual(self.graph["workflow_schema"], set())
        for module in ("module_model", "forest_knowledge", "state_files", "session_questions"):
            self.assertIn("workflow_schema", self.graph[module])
