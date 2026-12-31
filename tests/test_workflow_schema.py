"""Run the schema checks with plain Python, without the MCP or YAML dependencies."""

import importlib
import sys
import unittest
from pathlib import Path

# Use the checkout namespace directly, without bootstrapping the CLI scripts.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    workflow_schema = importlib.import_module("lucid-workflow.scripts.workflow_schema")
finally:
    sys.path.pop(0)


class WorkflowSchemaTests(unittest.TestCase):
    def test_paths_are_project_relative_and_root_is_opt_in(self):
        normalize = workflow_schema.normalize_project_path
        self.assertEqual(normalize("src/订单"), "src/订单")
        self.assertEqual(normalize(".", allow_root=True), ".")
        for path in [".", "a//b", "src/../x", "/root", ""]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                normalize(path)

    def test_session_fields_are_validated_without_a_yaml_document(self):
        self.assertTrue(workflow_schema.is_timestamp("2026-01-01T12:00:00Z"))
        self.assertFalse(workflow_schema.is_timestamp("2026-01-01T12:00:00"))
        self.assertFalse(workflow_schema.nonempty_string("  "))
        self.assertEqual(workflow_schema.require_keys({"id": 1}, {"id"}), [])
        self.assertEqual(len(workflow_schema.require_keys({"extra": 1}, {"id"})), 2)


if __name__ == "__main__":
    unittest.main()
