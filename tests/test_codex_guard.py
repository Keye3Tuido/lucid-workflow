"""A delivery reminder is scoped to a single edit turn in a configured project."""

import tempfile
import unittest
from pathlib import Path

if __package__:
    from ._project import SCRIPTS
else:
    from _project import SCRIPTS

from codex_guard import handle


class GuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "state"
        (self.root / ".doc-forest.yml").touch()
        self.base = dict(cwd=str(self.root), session_id="session", turn_id="turn")

    def send(self, event="PostToolUse", **fields):
        return handle({**self.base, "hook_event_name": event, **fields}, self.state)

    def checkpoint(self, **data):
        return self.send(tool_name="mcp__lucid-workflow__workflow.checkpoint",
                         tool_input=dict(project_root=str(self.root), requirement_results=[]),
                         tool_response={"structuredContent": data})

    def test_reminds_once_without_logging_input(self):
        self.assertEqual(self.send("Stop"), {})
        answer = self.send(tool_name="apply_patch", tool_input={"command": "private content"})
        self.assertIn("tasks.complete", answer["hookSpecificOutput"]["additionalContext"])
        self.assertEqual([p.read_bytes() for p in self.state.iterdir()], [b""])
        self.assertEqual(self.send("Stop", turn_id="other"), {})
        self.assertEqual(self.send("Stop", session_id="other"), {})
        self.assertEqual(self.send("Stop")["decision"], "block")
        self.assertEqual(self.send("Stop"), {})

    def test_only_successful_delivery_clears_pending(self):
        self.send(tool_name="apply_patch")
        self.checkpoint(requirements_passed=None)
        self.checkpoint(requirements_passed=True, knowledge_review={"TASK-001": {}})
        self.checkpoint(requirements_passed=False)
        self.send(tool_name="mcp__lucid_workflow__workflow_checkpoint",
                  tool_input={"project_root": "/elsewhere", "requirement_results": []},
                  tool_response={"structured_content": {"requirements_passed": True}})
        self.assertEqual(self.send("Stop")["decision"], "block")
        self.send(tool_name="apply_patch")
        self.checkpoint(requirements_passed=True)
        self.assertEqual(self.send("Stop"), {})

    def test_no_loop_or_unconfigured_project(self):
        self.send(tool_name="apply_patch")
        self.assertEqual(self.send("Stop", stop_hook_active=True), {})
        self.assertEqual(self.send("Stop"), {})
        self.send(tool_name="apply_patch")
        self.assertEqual(self.send("Interrupt"), {})
        self.assertEqual(self.send("Stop"), {})
        (self.root / ".doc-forest.yml").unlink()
        self.assertEqual(self.send(tool_name="apply_patch"), {})
