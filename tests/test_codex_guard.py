"""A delivery reminder is scoped to a single edit turn in a configured project."""

import os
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

    def test_prompt_supplies_stable_project_scoped_session_without_writing(self):
        def context(**args):
            return self.send("UserPromptSubmit", **args)["hookSpecificOutput"]["additionalContext"]

        first = context(prompt="private user message")
        self.assertNotIn("private user message", first)
        self.assertIn("workflow.bootstrap_readonly", first)
        self.assertIn(str(self.root), first)
        self.assertEqual(first, context(turn_id="next"))
        self.assertNotEqual(first, context(session_id="other"))
        child = self.root / "child"
        child.mkdir()
        self.assertEqual(first, context(cwd=str(child)))
        (child / ".doc-forest.yml").touch()
        nested = context(cwd=str(child))
        self.assertNotEqual(first.replace(str(self.root), str(child)), nested)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.send("Stop"), {})
        del self.base["turn_id"]
        self.assertEqual(first, context())

    def test_only_one_reminder_between_edit_and_checkpoint(self):
        self.send(tool_name="Edit")
        self.assertEqual(self.send(tool_name="Write"), {})
        self.checkpoint(requirements_passed=True)
        self.assertIn("hookSpecificOutput", self.send(tool_name="Edit"))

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

    def test_claude_edit_waits_for_bootstrap_or_timeout(self):
        del self.base["turn_id"]
        def edit():
            return self.send("PreToolUse", tool_name="Edit")

        def bootstrap(root):
            self.send(tool_name="mcp__lucid-workflow__workflow_bootstrap_readonly",
                      tool_input={"project_root": str(root)})

        bootstrap(self.root.parent)
        decision = edit()["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn("workflow.bootstrap_readonly", decision["permissionDecisionReason"])
        self.assertTrue(edit())
        os.utime(next(self.state.glob("*.waiting")), (1, 1))
        self.assertEqual(edit(), {})
        self.assertEqual(self.send("Stop"), {})
        self.assertTrue(edit())
        bootstrap(self.root)
        self.assertEqual(edit(), {})
        self.send(tool_name="Edit")
        self.assertEqual(self.send("Stop")["decision"], "block")
        self.assertEqual(edit(), {})
        self.send("SessionEnd")
        self.assertTrue(edit())

    def test_claude_without_turn_id(self):
        del self.base["turn_id"]
        self.send(tool_name="Edit")
        self.assertEqual(self.send("Stop")["decision"], "block")
        self.send(tool_name="MultiEdit")
        self.assertEqual(self.send("SessionEnd"), {})
        self.assertEqual(self.send("Stop"), {})

    def test_claude_checkpoint_response_shapes(self):
        del self.base["turn_id"]
        for response, success in [
            ({"requirements_passed": True}, True),
            ([{"type": "text", "text": '{"requirements_passed":true}'}], True),
            ('{"requirements_passed":true,"warning":"unresolved"}', False),
            ({"isError": True, "structuredContent": {"requirements_passed": True}}, False),
            ("not a checkpoint result", False),
        ]:
            self.send(tool_name="Edit")
            self.send(tool_name="mcp__lucid-workflow__workflow_checkpoint",
                      tool_input={"project_root": str(self.root), "requirement_results": []},
                      tool_response=response)
            self.assertEqual(self.send("Stop") == {}, success)

    def test_no_loop_or_unconfigured_project(self):
        self.send(tool_name="apply_patch")
        self.assertEqual(self.send("Stop", stop_hook_active=True), {})
        self.assertEqual(self.send("Stop"), {})
        self.send(tool_name="apply_patch")
        self.assertEqual(self.send("Interrupt"), {})
        self.assertEqual(self.send("Stop"), {})
        (self.root / ".doc-forest.yml").unlink()
        self.assertEqual(self.send(tool_name="apply_patch"), {})
